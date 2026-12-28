"""Publish grouped Under the Radar Bluesky threads for @gdeltmonitor.com.

Option B architecture: instead of flooding individual posts, each 6h Under the
Radar editorial refresh publishes at most ONE Bluesky thread:
  * New picks are deduplicated across the pilot views and against posted radar
    items. No model is called: each reply quotes a complete sentence from the
    source, or its original headline attributed to the outlet. Picks without the
    publisher's original headline are left out.
  * Root post: the pick count, up to three hooks in order and a link to
    https://gdeltmonitor.com/?tab=radar
  * Reply posts: up to 18, one per pick, with a clickable label and external
    link card pointing to ``https://gdeltmonitor.com/event/<id>`` (clustered) or
    the direct source URL (singleton).

State lives in ``data/social.db`` (``radar_social_threads`` and
``radar_social_posts``), completely separate from the 6/day Main Stories
``social_candidates`` queue. Reuses ``data/.bluesky_bot`` credentials and
ATProto helpers from ``pipeline/social_publisher.py``.

Usage:
    python pipeline/radar_social.py --dry-run
    python pipeline/radar_social.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "dashboard") not in sys.path:
    sys.path.insert(0, str(REPO / "dashboard"))

from pipeline import social_card  # noqa: E402
from pipeline import social_editor as editor  # noqa: E402
from pipeline import social_publisher as sp  # noqa: E402
from views import UNDER_THE_RADAR_VIEWS, find_view  # noqa: E402

log = logging.getLogger("gdelt.radar_social")

CANON_BASE = sp.CANON_BASE
MAX_RADAR_THREADS_24H = 4
# Deduplicated picks offered to the editor, which keeps the few worth posting.
CURATION_POOL = 80
MIN_THREAD_GAP_S = 3 * 3600
DEDUP_LOOKBACK_H = 72
DEDUP_OVERLAP = 0.65
DEDUP_MIN_SHARED = 4
RADAR_MAX_AGE_S = 24 * 3600

_WORD_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    "the a an to of in on for and or at by from as is s be with its it was are this that".split()
)

_TOPIC_LABELS = {
    "": "World",
    "semiconductors": "Semiconductors",
    "cyber-attacks": "Cybersecurity",
    "oss-vulnerabilities": "OSS Vulnerabilities",
    "public-health": "Public Health",
    "supply-chain-alerts": "Supply Chain",
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS radar_social_threads (
    slot_key     TEXT PRIMARY KEY,
    published_at TEXT NOT NULL,
    root_uri     TEXT,
    root_cid     TEXT,
    pick_count   INTEGER NOT NULL DEFAULT 0,
    error        TEXT
);

CREATE TABLE IF NOT EXISTS radar_social_posts (
    pick_key     TEXT PRIMARY KEY,
    view_id      TEXT NOT NULL,
    url          TEXT NOT NULL,
    title        TEXT NOT NULL,
    title_key    TEXT NOT NULL,
    why          TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL,
    post_uri     TEXT,
    thread_slot  TEXT
);
CREATE INDEX IF NOT EXISTS ix_radar_social_posts_pub
    ON radar_social_posts (published_at DESC);
CREATE INDEX IF NOT EXISTS ix_radar_social_posts_url
    ON radar_social_posts (url);
"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _data_dir() -> Path:
    return Path(os.environ.get("GDELT_DATA_DIR") or (REPO / "data"))


def _connect_social(data_dir: Path | None = None) -> sqlite3.Connection:
    d = data_dir or _data_dir()
    d.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(d / "social.db"), timeout=10.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.executescript(_SCHEMA_SQL)
    con.commit()
    return con


def _title_tokens(title: str) -> set[str]:
    return {w for w in _WORD_RE.findall((title or "").lower()) if len(w) >= 2 and w not in _STOPWORDS}


def _title_key(title: str) -> str:
    return " ".join(sorted(_title_tokens(title)))[:400]


def _is_near_dup(tokens_a: set[str], tokens_b: set[str]) -> bool:
    """Overlap coefficient catches asymmetric-length rewrites of the same story."""
    if len(tokens_a) < 3 or len(tokens_b) < 3:
        return False
    shared = len(tokens_a & tokens_b)
    if shared < DEDUP_MIN_SHARED and min(len(tokens_a), len(tokens_b)) > 3:
        return False
    return (shared / min(len(tokens_a), len(tokens_b))) >= DEDUP_OVERLAP


def _canonical_pick_url(raw_url: str) -> str | None:
    u = (raw_url or "").strip()
    if not u:
        return None
    if u.startswith("/") and not u.startswith("//"):
        u = f"{CANON_BASE}{u}"
    parsed = urllib.parse.urlsplit(u)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or any(c.isspace() for c in u):
        return None
    return parsed.geturl()


def _topic_label(view_id: str) -> str:
    if view_id in _TOPIC_LABELS:
        return _TOPIC_LABELS[view_id]
    v = find_view(view_id) if view_id else None
    return v["name"] if v else "World"


def _pick_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]


def _facet_for_label(text: str, label: str, uri: str) -> dict:
    start = text.rindex(label)
    return {
        "index": {
            "byteStart": len(text[:start].encode("utf-8")),
            "byteEnd": len(text[: start + len(label)].encode("utf-8")),
        },
        "features": [{"$type": "app.bsky.richtext.facet#link", "uri": uri}],
    }


def load_cached_radar_picks(data_dir: Path | None = None, *,
                            now: datetime | None = None) -> list[dict]:
    """Read fresh editorial picks from ``users.db::radar_cache`` (read-only)."""
    d = data_dir or _data_dir()
    users_db = d / "users.db"
    if not users_db.exists():
        return []
    ref = (now or _utcnow()).astimezone(timezone.utc)
    con = sqlite3.connect(f"file:{users_db.resolve()}?mode=ro", uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT view_id, picks_json, generated_at FROM radar_cache"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()

    by_view: dict[str, list[dict]] = {}
    for row in rows:
        vid = row["view_id"] or ""
        if vid not in UNDER_THE_RADAR_VIEWS:
            continue
        gen_str = row["generated_at"] or ""
        try:
            gen_dt = datetime.strptime(gen_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            if not 0 <= (ref - gen_dt).total_seconds() <= RADAR_MAX_AGE_S:
                continue
        except ValueError:
            continue
        try:
            picks = json.loads(row["picks_json"] or "[]")
        except Exception:
            continue
        for p in picks:
            if not isinstance(p, dict):
                continue
            url = _canonical_pick_url(p.get("url") or "")
            title = " ".join((p.get("title") or "").split()).strip()
            if not url or not title:
                continue
            by_view.setdefault(vid, []).append({
                "view_id": vid,
                "topic_label": _topic_label(vid),
                "title": title,
                "original_title": " ".join((p.get("original_title") or "").split()),
                "why": " ".join((p.get("why") or "").split()).strip(),
                "outlet": (p.get("outlet") or "").strip(),
                "excerpt": str(p.get("_social_excerpt") or "")[:450],
                "url": url,
                "is_event": url.startswith(f"{CANON_BASE}/event/"),
                "generated_at": gen_str,
            })

    # Interleave across pilot views in canonical order so every beat gets fair
    # representation if CURATION_POOL caps a busy slot.
    ordered: list[dict] = []
    queues = [list(by_view.get(v, ())) for v in UNDER_THE_RADAR_VIEWS]
    while any(queues):
        for q in queues:
            if q:
                ordered.append(q.pop(0))
    return ordered


def select_unposted_picks(candidates: list[dict], social_con: sqlite3.Connection, *,
                          now: datetime | None = None,
                          max_picks: int = CURATION_POOL) -> list[dict]:
    """Filter out already-posted URLs and 72h / within-thread near-duplicate titles."""
    ref = (now or _utcnow()).astimezone(timezone.utc)
    cutoff = (ref - timedelta(hours=DEDUP_LOOKBACK_H)).strftime("%Y-%m-%d %H:%M:%S")
    posted_urls = {
        r[0] for r in social_con.execute("SELECT url FROM radar_social_posts").fetchall()
    }
    recent_token_sets = [
        _title_tokens(r[0]) for r in social_con.execute(
            "SELECT title FROM radar_social_posts WHERE published_at >= ?", (cutoff,)
        ).fetchall()
    ]

    selected: list[dict] = []
    seen_urls = set(posted_urls)
    seen_tokens = list(recent_token_sets)
    for pick in candidates:
        if len(selected) >= max_picks:
            break
        url = pick["url"]
        if url in seen_urls:
            continue
        toks = _title_tokens(pick["title"])
        if any(_is_near_dup(toks, prev) for prev in seen_tokens):
            continue
        seen_urls.add(url)
        seen_tokens.append(toks)
        selected.append(pick)
    return selected


def _topic_labels(picks: list[dict]) -> list[str]:
    return list(dict.fromkeys(p["topic_label"] for p in picks))[:3]


def build_root_post(picks: list[dict], *, now: datetime | None = None) -> tuple[str, list[dict], dict]:
    """The thread's opening post for curated picks."""
    text = editor.root_text(picks)
    radar_url = f"{CANON_BASE}/?tab=radar"
    facets = [_facet_for_label(text, "Explore Radar →", radar_url)]
    embed = {
        "$type": "app.bsky.embed.external",
        "external": {
            "uri": radar_url,
            "title": "GDELT Monitor — Under the Radar",
            "description": f"{' · '.join(_topic_labels(picks))}: developments Main Stories may have missed.",
        },
    }
    return text, facets, embed


def build_reply_post(pick: dict, index: int, total: int) -> tuple[str, list[dict], dict]:
    """One reply for one curated pick, linked to its original evidence."""
    text, label = editor.reply_text(pick, index, total)
    facets = [_facet_for_label(text, label, pick["url"])]
    embed = {
        "$type": "app.bsky.embed.external",
        "external": {
            "uri": pick["url"],
            "title": pick["hook"],
            "description": pick.get("outlet") or pick["topic_label"],
        },
    }
    return text, facets, embed


def _create_record(did: str, access: str, rkey: str, record: dict) -> tuple[str, str]:
    try:
        resp = sp._json_request(
            f"{sp.BSKY_SERVICE}/xrpc/com.atproto.repo.createRecord",
            {
                "repo": did,
                "collection": "app.bsky.feed.post",
                "rkey": rkey,
                "validate": True,
                "record": record,
            },
            token=access,
            timeout=30,
        )
        return resp["uri"], resp["cid"]
    except urllib.error.HTTPError as exc:
        if exc.code != 409:
            raise
        qs = urllib.parse.urlencode({
            "repo": did, "collection": "app.bsky.feed.post", "rkey": rkey,
        })
        req = urllib.request.Request(
            f"{sp.BSKY_SERVICE}/xrpc/com.atproto.repo.getRecord?{qs}",
            headers={"Authorization": f"Bearer {access}"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            existing = json.loads(r.read().decode("utf-8", "replace"))
        return existing["uri"], existing["cid"]


def _threads_in_last_24h(social_con: sqlite3.Connection, now: datetime) -> tuple[int, str | None]:
    cutoff = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    row = social_con.execute(
        "SELECT count(*), max(published_at) FROM radar_social_threads "
        "WHERE published_at >= ? AND root_uri IS NOT NULL",
        (cutoff,),
    ).fetchone()
    return int(row[0] or 0), row[1]


def publish_radar_thread(*, dry_run: bool = False, data_dir: Path | None = None,
                         now: datetime | None = None,
                         session_fn=None, record_fn=None, blob_fn=None) -> dict:
    """Publish one grouped Under the Radar Bluesky thread for all new editorial picks."""
    ref = (now or _utcnow()).astimezone(timezone.utc)
    now_str = ref.strftime("%Y-%m-%d %H:%M:%S")
    slot_key = ref.strftime("radar-%Y%m%d-%H%M")
    social_con = _connect_social(data_dir)
    try:
        recent_threads, latest_thread_at = _threads_in_last_24h(social_con, ref)
        if not dry_run and recent_threads >= MAX_RADAR_THREADS_24H:
            log.info("radar_social skipped: %d threads in trailing 24h (cap %d)",
                     recent_threads, MAX_RADAR_THREADS_24H)
            return {"status": "skipped_cap", "threads_24h": recent_threads, "posted": 0}
        if not dry_run and latest_thread_at:
            try:
                last_dt = datetime.strptime(latest_thread_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                if (ref - last_dt).total_seconds() < MIN_THREAD_GAP_S:
                    log.info("radar_social skipped: last thread at %s (< %ds cooldown)",
                             latest_thread_at, MIN_THREAD_GAP_S)
                    return {"status": "skipped_cooldown", "last_thread_at": latest_thread_at, "posted": 0}
            except ValueError:
                pass

        candidates = load_cached_radar_picks(data_dir, now=ref)
        picks = select_unposted_picks(candidates, social_con, now=ref)
        if not picks:
            log.info("radar_social skipped: 0 new unposted editorial picks (from %d cached)",
                     len(candidates))
            return {"status": "skipped_empty", "cached": len(candidates), "posted": 0}

        picks = editor.curate(editor.with_evidence(picks, (data_dir or _data_dir()) / "gdelt.duckdb"))
        if not picks:
            log.info("radar_social skipped: the editor kept no picks")
            return {"status": "skipped_editor", "posted": 0}

        root_text, root_facets, root_embed = build_root_post(picks, now=ref)
        replies = [build_reply_post(p, i + 1, len(picks)) for i, p in enumerate(picks)]

        if dry_run:
            return {
                "status": "dry_run",
                "slot_key": slot_key,
                "count": len(picks),
                "root": {"text": root_text, "len": len(root_text)},
                "replies": [{"text": t, "len": len(t), "url": picks[i]["url"]}
                            for i, (t, _, _) in enumerate(replies)],
            }

        if session_fn is None:
            creds = sp._credentials()
            if not creds["handle"] or not creds["password"]:
                raise RuntimeError("Bluesky bot credentials are not configured")
            session = sp._bsky_session(creds)
        else:
            session = session_fn()
        access = session["accessJwt"]
        did = session["did"]

        poster = record_fn or _create_record
        upload_blob = blob_fn or sp._upload_blob
        card = social_card.render_card("Under the Radar", " / ".join(_topic_labels(picks)))
        thumb = upload_blob(access, card or REPO / "dashboard" / "static" / "og-card.png")
        if thumb:
            root_embed["external"]["thumb"] = thumb

        root_rkey = sp._tid_for(slot_key, now_str)
        root_record = {
            "$type": "app.bsky.feed.post",
            "text": root_text,
            "createdAt": ref.isoformat().replace("+00:00", "Z"),
            "langs": ["en"],
            "facets": root_facets,
            "embed": root_embed,
        }
        root_uri, root_cid = poster(did, access, root_rkey, root_record)
        root_ref = {"uri": root_uri, "cid": root_cid}
        parent_ref = root_ref

        posted_uris = []
        for idx, (pick, (reply_text, reply_facets, reply_embed)) in enumerate(zip(picks, replies), 1):
            # Step createdAt by 1s per reply so clients always sort thread replies cleanly
            reply_dt = ref + timedelta(seconds=idx)
            reply_stamp = reply_dt.strftime("%Y-%m-%d %H:%M:%S")
            rkey = sp._tid_for(f"{slot_key}:{idx}:{_pick_key(pick['url'])}", reply_stamp)
            reply_record = {
                "$type": "app.bsky.feed.post",
                "text": reply_text,
                "createdAt": reply_dt.isoformat().replace("+00:00", "Z"),
                "langs": ["en"],
                "facets": reply_facets,
                "embed": reply_embed,
                "reply": {"root": root_ref, "parent": parent_ref},
            }
            uri, cid = poster(did, access, rkey, reply_record)
            parent_ref = {"uri": uri, "cid": cid}
            posted_uris.append(uri)

            with social_con:
                social_con.execute(
                    """
                    INSERT OR REPLACE INTO radar_social_posts (
                        pick_key, view_id, url, title, title_key, why,
                        published_at, post_uri, thread_slot
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _pick_key(pick["url"]), pick["view_id"], pick["url"],
                        pick["title"], _title_key(pick["title"]), pick.get("why") or "",
                        now_str, uri, slot_key,
                    ),
                )

        with social_con:
            social_con.execute(
                """
                INSERT OR REPLACE INTO radar_social_threads (
                    slot_key, published_at, root_uri, root_cid, pick_count, error
                ) VALUES (?, ?, ?, ?, ?, NULL)
                """,
                (slot_key, now_str, root_uri, root_cid, len(posted_uris)),
            )

        log.info("radar_social published thread %s (%d replies) root=%s",
                 slot_key, len(posted_uris), root_uri)
        return {
            "status": "published",
            "slot_key": slot_key,
            "root_uri": root_uri,
            "posted": len(posted_uris),
            "reply_uris": posted_uris,
        }
    finally:
        social_con.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="Build and print the thread without publishing to Bluesky")
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="Override data directory")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", force=True)
    res = publish_radar_thread(dry_run=args.dry_run, data_dir=args.data_dir)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
