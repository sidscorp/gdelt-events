"""Editorial stage and SQLite cache for the Under the Radar pilot.

Discovery (``radar_discovery``) produces up to 16 deterministic low-coverage
candidates. This module runs one bounded model call to select 0-3 genuinely
noteworthy niche developments and write a concrete one-sentence "why it belongs
here" explanation grounded strictly in the candidate text.

Public GET requests NEVER invoke the model; they read from ``radar_cache`` in
``users.db`` (or fall back to cached deterministic discovery). Only a
worker-authorized POST or CLI invocation calls ``generate_editorial``.

DuckDB locking rule: discovery runs on a read-only DuckDB connection that is
closed BEFORE the LLM call starts. Never hold DuckDB open across model I/O.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
from datetime import datetime, timezone

from briefing import BRIEFING_MODEL, EDITOR_MAX_TOKENS, _chat, _trace_generation, now_cache_key, read_briefing_cache
from briefing_evidence import _ABSENCE_META, _json_payload
from models import get_user_db
from radar_discovery import _same_story, _title_tokens, discover
from views import UNDER_THE_RADAR_VIEWS, find_view

log = logging.getLogger("dashboard.radar_editorial")

MAX_EDITORIAL_PICKS = 3
MAX_HEADLINE_CHARS = 120
MAX_WHY_CHARS = 240
RADAR_CACHE_MAX_AGE_S = 24 * 3600

_CREATE_RADAR_CACHE_SQL = """
CREATE TABLE IF NOT EXISTS radar_cache (
    view_id TEXT PRIMARY KEY,
    picks_json TEXT NOT NULL,
    meta_json TEXT,
    generated_at TEXT NOT NULL,
    main_generated_at TEXT,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    model TEXT
);
"""

_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\([^)]+\)")
_URL_RE = re.compile(r"https?://\S+", re.I)


def ensure_radar_cache_table(con=None) -> None:
    """Idempotently create ``radar_cache`` in users.db."""
    owned = con is None
    if owned:
        con = get_user_db()
    try:
        con.execute(_CREATE_RADAR_CACHE_SQL)
        con.commit()
    finally:
        if owned:
            con.close()


def _utc_now_str(instant: datetime | None = None) -> str:
    dt = (instant or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def read_radar_cache(view_id: str, *, max_age_s: int | None = RADAR_CACHE_MAX_AGE_S,
                     now: datetime | None = None) -> dict | None:
    """Read cached editorial radar picks for ``view_id``, or None if missing/stale."""
    key = view_id or ""
    try:
        con = get_user_db()
        try:
            row = con.execute(
                "SELECT picks_json, meta_json, generated_at, main_generated_at, "
                "candidate_count, model FROM radar_cache WHERE view_id = ?",
                (key,),
            ).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    if not row:
        return None
    generated_at = row["generated_at"]
    if max_age_s is not None and generated_at:
        try:
            gen_dt = datetime.strptime(generated_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            if (ref - gen_dt).total_seconds() > max_age_s:
                return None
        except ValueError:
            return None
    try:
        picks = json.loads(row["picks_json"] or "[]")
    except Exception:
        return None
    if not isinstance(picks, list):
        return None
    for p in picks:
        if isinstance(p, dict):
            p.pop("_social_excerpt", None)
    try:
        meta = json.loads(row["meta_json"] or "{}")
    except Exception:
        meta = {}
    return {
        "view": key,
        "mode": "editorial",
        "picks": picks,
        "count": len(picks),
        "generated_at": generated_at,
        "main_generated_at": row["main_generated_at"],
        "candidate_count": int(row["candidate_count"] or 0),
        "model": row["model"],
        "meta": meta,
    }


def write_radar_cache(view_id: str, picks: list[dict], *,
                      generated_at: str, main_generated_at: str | None = None,
                      candidate_count: int = 0, model: str | None = None,
                      meta: dict | None = None) -> None:
    """Persist validated editorial picks to ``radar_cache``."""
    key = view_id or ""
    con = get_user_db()
    try:
        ensure_radar_cache_table(con)
        con.execute(
            """
            INSERT INTO radar_cache (
                view_id, picks_json, meta_json, generated_at,
                main_generated_at, candidate_count, model
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(view_id) DO UPDATE SET
                picks_json = excluded.picks_json,
                meta_json = excluded.meta_json,
                generated_at = excluded.generated_at,
                main_generated_at = excluded.main_generated_at,
                candidate_count = excluded.candidate_count,
                model = excluded.model
            """,
            (
                key,
                json.dumps(picks, ensure_ascii=False),
                json.dumps(meta or {}, ensure_ascii=False),
                generated_at,
                main_generated_at,
                int(candidate_count),
                model,
            ),
        )
        con.commit()
    finally:
        con.close()


def main_story_exclusions(view_id: str) -> tuple[list[str], list[str], str | None]:
    """Return ``(chosen_links, chosen_titles, generated_at)`` from cached Now briefing."""
    cached = read_briefing_cache(now_cache_key(view_id or ""))
    if not cached:
        return [], [], None
    _briefing, _count, generated_at, sources, _meta = cached
    links = []
    titles = []
    for src in (sources or []):
        if not isinstance(src, dict) or not src.get("chosen"):
            continue
        link = src.get("link")
        title = src.get("title")
        if link:
            links.append(link)
        if title:
            titles.append(title)
    return links, titles, generated_at


def _clean_text(value: str, limit: int) -> str:
    text = str(value or "").translate({0x00A0: " ", 0x2009: " ", 0x202F: " ", 0x2011: "-"})
    text = " ".join(text.split()).strip()
    text = _MARKDOWN_LINK_RE.sub("", text)
    text = _URL_RE.sub("", text)
    text = " ".join(text.split()).strip()
    if len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    return text


def build_editorial_prompt(candidates: list[dict], view_name: str, view_desc: str,
                           main_titles: list[str], *, as_of: datetime | None = None) -> str:
    """Build the single-call editorial selection prompt for Under the Radar."""
    stamp = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    main_block = (
        "\n".join(f"- {t}" for t in main_titles[:15])
        if main_titles else "(none available)"
    )
    cand_lines = []
    for idx, c in enumerate(candidates, 1):
        outlet = c.get("outlet") or "source"
        reports = c.get("estimated_original_reports")
        count = reports if reports is not None else c.get("article_count", 1)
        desc = " ".join((c.get("description") or "").split())[:420]
        cand_lines.append(
            f"{idx}. [{outlet} · {count} report{'s' if count != 1 else ''}] "
            f"{c.get('title') or ''} — {desc}"
        )
    cand_block = "\n".join(cand_lines)
    return f"""You are the Under the Radar editor for GDELT Monitor.
CURRENT TIME: {stamp}
TOPIC: {view_name}{f' — {view_desc}' if view_desc else ''}

Your job: pick 0 to {MAX_EDITORIAL_PICKS} genuinely noteworthy, under-covered specialist or regional developments from the candidate list below that the Main Stories briefing missed.

MAIN STORIES ALREADY COVERED (reject ANY candidate about the same event, even if phrased differently):
{main_block}

SELECTION RULES:
- Return 0 picks if nothing clears the bar — NEVER pad with filler, routine PR, product promos, listicles, local crime/accidents, sports, celebrity/entertainment, evergreen tips, bare unnamed CVE stubs, or thin/vague stubs.
- Reject anything that is a different angle, reaction, or wire variant of an event already in MAIN STORIES.
- Do NOT pick two candidates covering the same event.
- Keep each pick strictly grounded in the candidate text: preserve uncertainty (plan, proposal, claim, probe) and NEVER invent countries, organizations, numbers, causes, or downstream impacts (such as "could affect supply chains/stability/regulations") that are not explicitly stated in the candidate text.
- For each pick, write:
  - "n": the integer candidate number from the list below.
  - "headline": a clean, neutral headline (<= 100 chars) grounded strictly in the candidate text (do not guess a country or entity not named in the candidate).
  - "why": ONE concise, concrete sentence (<= 150 chars) stating ONLY facts from the candidate that explain why it is worth watching. No speculative "could/may" impact padding and no meta-commentary ("not covered by mainstream media", "no verifiable details", etc.).

CANDIDATES:
{cand_block}

Return ONLY valid JSON with this exact shape:
{{
  "picks": [
    {{"n": 1, "headline": "...", "why": "..."}}
  ],
  "rejected": [
    {{"n": 2, "reason": "short reason"}}
  ]
}}"""


def validate_editorial(raw_reply: str, candidates: list[dict],
                       main_titles: list[str] = ()) -> dict:
    """Parse and deterministically validate the model's editorial selection."""
    parsed = _json_payload(raw_reply)
    if not isinstance(parsed, dict):
        raise ValueError("editorial reply must be a JSON object")
    raw_picks = parsed.get("picks")
    if not isinstance(raw_picks, list):
        raise ValueError("editorial reply missing 'picks' list")

    by_n = {i: c for i, c in enumerate(candidates, 1)}
    main_token_sets = [t for t in (_title_tokens(t) for t in main_titles) if t]

    validated = []
    seen_ns = set()
    seen_tokens = []
    dropped_invalid = []

    for item in raw_picks:
        if len(validated) >= MAX_EDITORIAL_PICKS:
            break
        if not isinstance(item, dict):
            dropped_invalid.append({"item": item, "reason": "not_object"})
            continue
        n = item.get("n")
        if type(n) is not int or n not in by_n:
            dropped_invalid.append({"n": n, "reason": "unknown_candidate"})
            continue
        if n in seen_ns:
            dropped_invalid.append({"n": n, "reason": "duplicate_index"})
            continue
        cand = by_n[n]
        cand_tokens = _title_tokens(cand.get("title") or "")
        if any(_same_story(cand_tokens, mt) for mt in main_token_sets):
            dropped_invalid.append({"n": n, "reason": "matches_main_story"})
            continue
        if any(_same_story(cand_tokens, prev) for prev in seen_tokens):
            dropped_invalid.append({"n": n, "reason": "duplicate_story"})
            continue

        why = _clean_text(item.get("why") or "", MAX_WHY_CHARS)
        if not why or len(why) < 15 or _ABSENCE_META.search(why):
            dropped_invalid.append({"n": n, "reason": "invalid_why"})
            continue

        headline = _clean_text(item.get("headline") or "", MAX_HEADLINE_CHARS)
        if not headline or len(headline) < 10:
            headline = _clean_text(cand.get("title") or "", MAX_HEADLINE_CHARS)

        seen_ns.add(n)
        seen_tokens.append(cand_tokens)
        validated.append({
            "n": n,
            "title": headline,
            "original_title": cand.get("title") or "",
            "why": why,
            "url": cand["link"],
            "outlet": cand.get("outlet"),
            "estimated_original_reports": cand.get("estimated_original_reports"),
            "article_count": cand.get("article_count", 1),
            "cluster_id": cand.get("cluster_id"),
            "first_seen": cand.get("first_seen"),
            "latest_seen": cand.get("latest_seen"),
        })

    rejected = parsed.get("rejected") if isinstance(parsed.get("rejected"), list) else []
    return {
        "picks": validated,
        "rejected": rejected,
        "dropped_invalid": dropped_invalid,
    }


def select_editorial(candidates: list[dict], view_name: str, view_desc: str,
                     main_titles: list[str], chat=_chat, *,
                     as_of: datetime | None = None, view_id: str = "") -> dict:
    """Run the editorial stage over discovery candidates using ``chat``."""
    if not candidates:
        return {
            "picks": [],
            "rejected": [],
            "dropped_invalid": [],
            "usage": {},
            "model": None,
        }
    prompt = build_editorial_prompt(candidates, view_name, view_desc, main_titles, as_of=as_of)
    raw, usage = chat(
        prompt,
        max_tokens=EDITOR_MAX_TOKENS,
        temperature=0.1,
        timeout=120,
        reasoning_effort="low",
    )
    _trace_generation(
        "gdelt-radar-editorial",
        prompt,
        raw,
        usage,
        metadata={"view": view_id or "_all", "candidates": len(candidates)},
    )
    result = validate_editorial(raw, candidates, main_titles)
    result["usage"] = usage or {}
    result["model"] = BRIEFING_MODEL
    return result


def generate_editorial(view_id: str, *, db_opener=None, chat=_chat,
                       as_of: datetime | None = None, persist: bool = True) -> dict:
    """End-to-end worker flow: discover -> close DuckDB -> editorial LLM -> cache."""
    if view_id not in UNDER_THE_RADAR_VIEWS:
        raise ValueError(f"Not an Under the Radar pilot view: {view_id!r}")
    now = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    main_links, main_titles, main_gen_at = main_story_exclusions(view_id)

    if db_opener is None:
        from db import get_db
        db_opener = get_db

    con = db_opener()
    if con is None:
        raise RuntimeError("DuckDB unavailable")
    try:
        candidates = discover(con, view_id, now, main_links, main_titles)
    finally:
        # Ironclad rule: close DuckDB before any LLM call.
        con.close()

    view = find_view(view_id) if view_id else None
    view_name = view["name"] if view else "Global news"
    view_desc = (view.get("description") or "") if view else "World news across all beats"

    result = select_editorial(
        candidates, view_name, view_desc, main_titles,
        chat=chat, as_of=now, view_id=view_id,
    )
    generated_at = _utc_now_str(now)
    meta = {
        "rejected": result["rejected"],
        "dropped_invalid": result["dropped_invalid"],
        "usage": result["usage"],
        "main_titles_count": len(main_titles),
    }
    if persist:
        write_radar_cache(
            view_id,
            # The source's own words travel with the cached pick, for social posts only.
            [dict(p, _social_excerpt=(candidates[p["n"] - 1].get("description") or "")[:450])
             for p in result["picks"]],
            generated_at=generated_at,
            main_generated_at=main_gen_at,
            candidate_count=len(candidates),
            model=result["model"],
            meta=meta,
        )
    return {
        "view": view_id,
        "mode": "editorial",
        "picks": result["picks"],
        "count": len(result["picks"]),
        "generated_at": generated_at,
        "main_generated_at": main_gen_at,
        "candidate_count": len(candidates),
        "model": result["model"],
        "meta": meta,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--view", choices=UNDER_THE_RADAR_VIEWS, help="Single pilot view id ('' for global)")
    parser.add_argument("--all-pilot", action="store_true", help="Generate editorial radar for all 6 pilot views")
    parser.add_argument("--dry-run", action="store_true", help="Do not write to radar_cache")
    args = parser.parse_args(argv)
    if not args.all_pilot and args.view is None:
        parser.error("Pass --view <id> or --all-pilot")
    views = list(UNDER_THE_RADAR_VIEWS) if args.all_pilot else [args.view]
    outputs = []
    for vid in views:
        out = generate_editorial(vid, persist=not args.dry_run)
        outputs.append(out)
    print(json.dumps(outputs, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
