"""Two-tier day-by-day event sequence ("How It Unfolded").

  * Tier 1 (Zero LLM, deterministic, $0): picks the most novel non-repetitive
    headline/lead line for each calendar day of an event relative to earlier
    days, so every multi-day event immediately has a readable day-by-day arc.
  * Tier 2 (Frozen append-only AI sequence, ~$0.05-$0.10/month): generates a
    single crisp 1-sentence progression line per (cluster_id, day_iso) in
    users.db (`event_day_summaries`) for high-signal multi-day events
    (briefed stories or size >= 5). Completed past days are frozen permanently
    (`frozen=1`) and passed as context when summarizing newer days so Day 4
    explains what shifted on Day 4 rather than repeating Day 1.

Usage:
    python pipeline/event_timeline.py --limit 30
    python pipeline/event_timeline.py --cluster-id ceb841c41ac36349
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import duckdb

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "dashboard") not in sys.path:
    sys.path.insert(0, str(REPO / "dashboard"))

log = logging.getLogger("gdelt.event_timeline")

VALID_KINDS = frozenset({"initial", "progression", "continued_coverage"})
STOPWORDS = frozenset({
    "about", "after", "against", "amid", "before", "being", "between", "could",
    "during", "first", "from", "have", "into", "more", "most", "news", "over",
    "report", "reports", "said", "says", "some", "that", "their", "them",
    "there", "these", "they", "this", "through", "today", "under", "what",
    "when", "where", "which", "while", "will", "with", "would",
})


def ensure_table(con: sqlite3.Connection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS event_day_summaries (
            cluster_id    TEXT NOT NULL,
            day_iso       TEXT NOT NULL,
            summary       TEXT NOT NULL,
            kind          TEXT NOT NULL DEFAULT 'progression',
            article_count INTEGER NOT NULL DEFAULT 0,
            frozen        INTEGER NOT NULL DEFAULT 0,
            model         TEXT,
            generated_at  TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (cluster_id, day_iso)
        )
        """
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_eds_cluster_day "
        "ON event_day_summaries (cluster_id, day_iso ASC)"
    )
    con.commit()


def _tokens(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-z0-9]{4,}", (text or "").lower())
        if w not in STOPWORDS
    }


def _clean_headline(raw: str) -> str:
    s = " ".join(str(raw or "").split())
    s = re.sub(r"\s+[|\-–—]\s+[^|\-–—]{2,45}$", "", s).strip() or s
    return s


def _first_sentence(text: str) -> str:
    s = " ".join(str(text or "").split())
    if not s:
        return ""
    m = re.match(r"^(.{30,200}?[.!?])(?:\s|$)", s)
    out = m.group(1) if m else s
    if len(out) > 190:
        out = out[:187].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    return out


def _non_roundup_articles(arts: list[dict]) -> list[dict]:
    """Skip multi-topic digest/roundup articles whenever single-topic coverage exists."""
    try:
        from event_context import is_roundup_article
    except Exception:
        return arts
    clean = [a for a in arts if not is_roundup_article(a.get("title"), a.get("url"))]
    return clean or arts


# ---------------------------------------------------------------------------
# Tier 1 — Zero-LLM deterministic extractive per-day arc ($0)
# ---------------------------------------------------------------------------
def build_extractive_sequence(days: list[dict]) -> dict[str, dict]:
    """Return {day_iso: {summary, kind, source, outlet, url}} using pure token novelty."""
    prior_tokens: set[str] = set()
    out: dict[str, dict] = {}
    for idx, d in enumerate(days):
        day_iso = d.get("date_iso")
        arts = _non_roundup_articles(d.get("articles") or [])
        if not day_iso or day_iso == "undated" or not arts:
            continue

        best = None
        best_score = -1.0
        for a in arts:
            hl = _clean_headline(a.get("title") or "")
            desc = _first_sentence(a.get("description") or "")
            # Prefer a rich description sentence when available, else clean headline
            cand_text = desc if (len(desc) >= 45 and desc.lower() != hl.lower()) else hl
            toks = _tokens(cand_text)
            if not toks:
                continue
            novelty = (len(toks - prior_tokens) / len(toks)) if idx > 0 else 1.0
            # Small bonus for lead story on Day 1 and non-domain outlet names
            outlet = (a.get("outlet") or "").strip()
            outlet_bonus = 0.08 if (outlet and "." not in outlet) else 0.0
            rep_bonus = 0.12 if (idx == 0 and a.get("is_rep")) else 0.0
            desc_bonus = 0.06 if cand_text == desc else 0.0
            score = novelty + outlet_bonus + rep_bonus + desc_bonus
            if score > best_score:
                best_score = score
                best = (cand_text, novelty, outlet, a.get("url") or "", toks)

        if best is None:
            continue
        cand_text, novelty, outlet, url, toks = best
        if idx == 0:
            kind = "initial"
        elif novelty >= 0.42:
            kind = "progression"
        else:
            kind = "continued_coverage"
        prior_tokens |= toks
        out[day_iso] = {
            "summary": cand_text,
            "kind": kind,
            "source": "extractive",
            "outlet": outlet,
            "url": url,
        }
    return out


# ---------------------------------------------------------------------------
# Tier 2 — Frozen append-only per-(cluster_id, day) AI summaries
# ---------------------------------------------------------------------------
def load_saved_day_summaries(user_db: sqlite3.Connection | None, cluster_id: str) -> dict[str, dict]:
    """Read cached AI per-day summaries for one cluster from users.db."""
    if user_db is None:
        return {}
    try:
        rows = user_db.execute(
            """
            SELECT day_iso, summary, kind, article_count, frozen, model, generated_at
            FROM event_day_summaries
            WHERE cluster_id = ?
            ORDER BY day_iso ASC
            """,
            (cluster_id,),
        ).fetchall()
    except Exception:
        return {}
    out: dict[str, dict] = {}
    for r in rows:
        d = dict(r) if isinstance(r, sqlite3.Row) else {
            "day_iso": r[0], "summary": r[1], "kind": r[2],
            "article_count": r[3], "frozen": r[4], "model": r[5], "generated_at": r[6],
        }
        d["source"] = "ai"
        out[d["day_iso"]] = d
    return out


def latest_ai_progression(
    user_db: sqlite3.Connection | None,
    cluster_id: str,
    *,
    max_day: str | None = None,
) -> dict | None:
    """Return the most recent AI day summary for a cluster (preferring a progression day).

    When ``max_day`` (YYYY-MM-DD) is supplied, ignores summaries for later days so
    archived Daily Recaps never leak future developments into earlier dates.
    """
    saved = load_saved_day_summaries(user_db, cluster_id)
    if not saved:
        return None
    keys = sorted(saved.keys(), reverse=True)
    if max_day:
        keys = [k for k in keys if k <= max_day]
    if not keys:
        return None
    ordered = [saved[k] for k in keys]
    for item in ordered:
        if item.get("kind") == "progression":
            return item
    return ordered[0]


def _needs_ai_summary(day_iso: str, article_count: int, existing: dict | None, today_iso: str) -> bool:
    if day_iso == "undated":
        return False
    if existing is None:
        return True
    # Past completed days are frozen forever once saved
    if existing.get("frozen") or day_iso < today_iso:
        return False
    # Today: only refresh if coverage grew meaningfully (+3 articles or +50%)
    prev_n = int(existing.get("article_count") or 0)
    if article_count >= prev_n + 3 or (prev_n > 0 and article_count >= int(prev_n * 1.5)):
        return True
    return False


def summarize_missing_days(
    cluster_id: str,
    title: str,
    days: list[dict],
    user_db: sqlite3.Connection,
    *,
    chat=None,
    now: datetime | None = None,
    model_name: str | None = None,
) -> dict[str, dict]:
    """Generate frozen per-day AI summaries ONLY for unsummarized/stale days of an event.

    Makes at most ONE batched LLM call per cluster, passing already-frozen prior
    days as read-only context so newer days describe what progressed rather than
    repeating Day 1.
    """
    ensure_table(user_db)
    now_dt = now or datetime.now(timezone.utc)
    today_iso = now_dt.strftime("%Y-%m-%d")
    saved = load_saved_day_summaries(user_db, cluster_id)

    valid_days = [d for d in days if d.get("date_iso") and d["date_iso"] != "undated" and d.get("articles")]
    if len(valid_days) < 2:
        return saved

    to_generate = [
        d for d in valid_days
        if _needs_ai_summary(d["date_iso"], int(d.get("count") or len(d["articles"])), saved.get(d["date_iso"]), today_iso)
    ]
    if not to_generate:
        # Mark any unfrozen past days as frozen without spending an LLM call
        for day_iso, row in saved.items():
            if day_iso < today_iso and not row.get("frozen"):
                user_db.execute(
                    "UPDATE event_day_summaries SET frozen = 1 WHERE cluster_id = ? AND day_iso = ?",
                    (cluster_id, day_iso),
                )
                row["frozen"] = 1
        user_db.commit()
        return saved

    if chat is None:
        from briefing import BRIEFING_MODEL, _chat, _trace_generation
        chat = _chat
        model_name = model_name or BRIEFING_MODEL
    else:
        _trace_generation = None
        model_name = model_name or "custom"

    from briefing_evidence import _json_payload

    # Build compact prompt: frozen context days + article samples for missing days
    prior_lines = []
    for d in valid_days:
        di = d["date_iso"]
        if di in saved and d not in to_generate:
            prior_lines.append(f"- {di} [{saved[di]['kind']}]: {saved[di]['summary']}")

    target_blocks = []
    for d in to_generate:
        di = d["date_iso"]
        all_arts = d["articles"]
        arts = _non_roundup_articles(all_arts)
        # Pick up to 6 diverse outlets for the day
        picked = []
        seen_outlets = set()
        for a in arts:
            outl = (a.get("outlet") or "").lower()
            if outl in seen_outlets and len(arts) > 6:
                continue
            seen_outlets.add(outl)
            picked.append(a)
            if len(picked) >= 6:
                break
        if len(picked) < min(6, len(arts)):
            for a in arts:
                if a not in picked:
                    picked.append(a)
                if len(picked) >= 6:
                    break
        lines = [f"DAY {di} ({len(all_arts)} article(s)):"]
        for a in picked:
            hl = _clean_headline(a.get("title") or "")
            desc = _first_sentence(a.get("description") or "")
            line = f"  * [{a.get('outlet') or 'source'}] {hl}"
            if desc and desc.lower() != hl.lower():
                line += f" — {desc[:180]}"
            lines.append(line)
        target_blocks.append("\n".join(lines))

    prior_section = (
        "EARLIER DAYS ALREADY SUMMARIZED (do NOT repeat these; explain only what changed or progressed):\n"
        + "\n".join(prior_lines)
        + "\n\n"
        if prior_lines else ""
    )

    first_day_iso = valid_days[0]["date_iso"]
    try:
        from event_context import pick_display_title
        all_day_arts = [a for d in valid_days for a in (d.get("articles") or [])]
        clean_story_title = pick_display_title(title, all_day_arts)
    except Exception:
        clean_story_title = title
    prompt = (
        f"You are writing a concise day-by-day timeline for a developing news story.\n"
        f"STORY: {clean_story_title}\n"
        f"FIRST DAY OF STORY: {first_day_iso}\n\n"
        + prior_section
        + "For EACH day below, write ONE plain-English sentence (<= 160 chars) grounded ONLY in the supplied headlines/excerpts.\n"
        "Rules:\n"
        f"- For {first_day_iso} (Day 1), use kind='initial' and state clearly what happened to start the story.\n"
        "- For any later day:\n"
        "  * Use kind='progression' if there is a concrete new development, official response, vote, arrest, figure, or turn — and state ONLY what is new on that day (do NOT repeat Day 1).\n"
        "  * Use kind='continued_coverage' if outlets are only recapping or commenting on earlier events with no major new development — say so honestly in plain English (e.g. 'Continued coverage and commentary on Monday's vote, with no major new official action.').\n"
        "- Never invent facts, dates, or actors not present in the supplied lines.\n"
        "- Write for a general reader (no jargon, no outlet lists).\n\n"
        "DAYS TO SUMMARIZE:\n"
        + "\n\n".join(target_blocks)
        + "\n\nReturn ONLY a JSON array: "
        '[{"day": "YYYY-MM-DD", "kind": "initial|progression|continued_coverage", "summary": "..."}]'
    )

    raw, usage = chat(prompt, max_tokens=1600, temperature=0.1, timeout=120, reasoning_effort="low")
    if _trace_generation is not None:
        _trace_generation(
            "gdelt-event-day-timeline", prompt, raw, usage,
            metadata={"cluster_id": cluster_id, "days": len(to_generate)},
        )

    parsed = _json_payload(raw)
    if isinstance(parsed, dict):
        parsed = [parsed]

    day_counts = {d["date_iso"]: int(d.get("count") or len(d["articles"])) for d in to_generate}
    wanted = set(day_counts.keys())
    now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    for item in (parsed or []):
        if not isinstance(item, dict):
            continue
        di = str(item.get("day") or "").strip()
        if di not in wanted:
            continue
        summary = " ".join(str(item.get("summary") or "").split())[:220]
        if not summary:
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if di == first_day_iso:
            kind = "initial"
        elif kind not in VALID_KINDS:
            kind = "progression"
        frozen = 1 if di < today_iso else 0
        user_db.execute(
            """
            INSERT OR REPLACE INTO event_day_summaries
                (cluster_id, day_iso, summary, kind, article_count, frozen, model, generated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cluster_id, di, summary, kind, day_counts[di], frozen, model_name, now_iso),
        )
    user_db.commit()
    return load_saved_day_summaries(user_db, cluster_id)


def _snapshot_candidate_clusters(
    data_dir: Path,
    user_db: sqlite3.Connection,
    *,
    limit: int = 30,
    min_size: int = 5,
    only_cluster_id: str | None = None,
) -> list[dict]:
    """Open DuckDB read-only, grab target multi-day clusters + descriptions, close DuckDB BEFORE LLM calls."""
    import event_context as ec

    # Prioritize clusters currently featured in Now briefings
    briefed_ids: set[str] = set()
    try:
        for (sraw,) in user_db.execute(
            "SELECT sources_json FROM briefing_cache WHERE cache_key LIKE 'now:%'"
        ).fetchall():
            for s in json.loads(sraw or "[]"):
                if isinstance(s, dict) and s.get("chosen") and s.get("cluster_id"):
                    briefed_ids.add(s["cluster_id"])
    except Exception:
        pass

    duck_path = data_dir / "gdelt.duckdb"
    if not duck_path.exists():
        return []

    con = duckdb.connect(str(duck_path), read_only=True)
    try:
        tmp_dir = data_dir / "duckdb_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        con.execute(f"SET temp_directory='{str(tmp_dir).replace(chr(92), '/')}'")

        if only_cluster_id:
            rows = con.execute(
                "SELECT cluster_id, rep_url, title, size, first_seen, latest_seen, members_json "
                "FROM clusters WHERE cluster_id = ?",
                [only_cluster_id],
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT cluster_id, rep_url, title, size, first_seen, latest_seen, members_json
                FROM clusters
                WHERE CAST(latest_seen / 1000000 AS BIGINT) > CAST(first_seen / 1000000 AS BIGINT)
                  AND (size >= ? OR cluster_id = ANY(?))
                ORDER BY (cluster_id = ANY(?)) DESC, latest_seen DESC, size DESC
                LIMIT ?
                """,
                [min_size, list(briefed_ids), list(briefed_ids), limit],
            ).fetchall()

        out = []
        for cid, rep_url, title, size, fseen, lseen, mjson in rows:
            members = json.loads(mjson) if mjson else []
            members, _topics = ec.enrich_members_and_topics(con, cid, members)
            analytics = ec.build_timeline_analytics(
                members, rep_url=rep_url, first_seen=fseen, latest_seen=lseen
            )
            if len([d for d in analytics["days"] if d["date_iso"] != "undated"]) >= 2:
                out.append({
                    "cluster_id": cid,
                    "title": title or "(untitled)",
                    "size": int(size or len(members)),
                    "days": analytics["days"],
                })
        return out
    finally:
        # Ironclad rule: close DuckDB before any LLM network calls.
        con.close()


def run_batch(
    data_dir: Path,
    *,
    limit: int = 25,
    min_size: int = 5,
    only_cluster_id: str | None = None,
) -> dict:
    user_db_path = data_dir / "users.db"
    ucon = sqlite3.connect(str(user_db_path), timeout=15.0)
    ucon.row_factory = sqlite3.Row
    try:
        ensure_table(ucon)
        candidates = _snapshot_candidate_clusters(
            data_dir, ucon, limit=limit, min_size=min_size, only_cluster_id=only_cluster_id
        )
        processed = 0
        generated_clusters = 0
        total_days_written = 0
        for item in candidates:
            before = load_saved_day_summaries(ucon, item["cluster_id"])
            after = summarize_missing_days(
                item["cluster_id"], item["title"], item["days"], ucon
            )
            processed += 1
            if after != before:
                generated_clusters += 1
                total_days_written += len(after) - len(before)
        return {
            "candidates": len(candidates),
            "processed": processed,
            "updated_clusters": generated_clusters,
            "new_days_written": max(0, total_days_written),
        }
    finally:
        ucon.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=20, help="Max multi-day clusters to check")
    parser.add_argument("--min-size", type=int, default=5, help="Minimum cluster article count")
    parser.add_argument("--cluster-id", type=str, default=None, help="Summarize one specific cluster_id")
    parser.add_argument("--data-dir", type=Path, default=None, help="Override data directory")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", force=True)
    data_dir = args.data_dir or Path(os.environ.get("GDELT_DATA_DIR") or (REPO / "data"))
    res = run_batch(data_dir, limit=args.limit, min_size=args.min_size, only_cluster_id=args.cluster_id)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
