"""Publish grouped Under the Radar Bluesky threads for @gdeltmonitor.com.

Option B architecture: instead of flooding individual posts, each 6h Under the
Radar editorial refresh publishes ONE Bluesky thread:
  * Root post: summary count + topics + link to https://gdeltmonitor.com/?tab=radar
  * Reply posts: one per unique new editorial pick across the pilot views
    (deduped across views and against the last 72h of posted radar items),
    with a clickable facet label + external link card pointing to
    ``https://gdeltmonitor.com/event/<id>`` (clustered) or the direct source
    URL (singleton).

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

from pipeline import social_publisher as sp  # noqa: E402
from views import UNDER_THE_RADAR_VIEWS, find_view  # noqa: E402

log = logging.getLogger("gdelt.radar_social")

CANON_BASE = sp.CANON_BASE
POST_LIMIT = 300
MAX_RADAR_THREADS_24H = 4
MAX_PICKS_PER_THREAD = 18
MIN_THREAD_GAP_S = 3 * 3600
ROOT_HIGHLIGHTS_MAX = 4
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
    start = text.index(label)
    return {
        "index": {
            "byteStart": len(text[:start].encode("utf-8")),
            "byteEnd": len(text[: start + len(label)].encode("utf-8")),
        },
        "features": [{"$type": "app.bsky.richtext.facet#link", "uri": uri}],
    }


def _trim(text: str, limit: int) -> str:
    clean = " ".join((text or "").split()).strip()
    if len(clean) <= limit:
        return clean
    if limit <= 1:
        return clean[:limit]
    cut = clean[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or clean[: limit - 1]).rstrip() + "…"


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
            if (ref - gen_dt).total_seconds() > RADAR_MAX_AGE_S:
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
                "why": " ".join((p.get("why") or "").split()).strip(),
                "outlet": (p.get("outlet") or "").strip(),
                "url": url,
                "is_event": url.startswith(f"{CANON_BASE}/event/"),
                "generated_at": gen_str,
            })

    # Interleave across pilot views in canonical order so every beat gets fair
    # representation if MAX_PICKS_PER_THREAD caps a busy slot.
    ordered: list[dict] = []
    queues = [list(by_view.get(v, ())) for v in UNDER_THE_RADAR_VIEWS]
    while any(queues):
        for q in queues:
            if q:
                ordered.append(q.pop(0))
    return ordered


def select_unposted_picks(candidates: list[dict], social_con: sqlite3.Connection, *,
                          now: datetime | None = None,
                          max_picks: int = MAX_PICKS_PER_THREAD) -> list[dict]:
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


def _root_hook_picks(picks: list[dict]) -> list[dict]:
    """Order picks for root-post one-liners: specialist topics first, 1 per topic before repeats."""
    non_world = [p for p in picks if p.get("view_id")]
    world = [p for p in picks if not p.get("view_id")]
    ranked = non_world + world
    first_per_topic: list[dict] = []
    rest: list[dict] = []
    seen_topics: set[str] = set()
    for p in ranked:
        tid = p.get("view_id") or ""
        if tid not in seen_topics:
            seen_topics.add(tid)
            first_per_topic.append(p)
        else:
            rest.append(p)
    return first_per_topic + rest


def build_root_post(picks: list[dict], *, now: datetime | None = None) -> tuple[str, list[dict], dict]:
    """Build the thread's root post with concrete one-line story hooks (<= 300 chars)."""
    ref = (now or _utcnow()).astimezone(timezone.utc)
    stamp = ref.strftime("%b %d · %H:%M UTC")
    link_label = "gdeltmonitor.com"
    header = f"Under the Radar ({stamp}):"
    n = len(picks)
    noun = "story" if n == 1 else "stories"

    ordered = _root_hook_picks(picks)
    bullets: list[str] = []
    used = 0
    for idx, pick in enumerate(ordered[:ROOT_HIGHLIGHTS_MAX]):
        rem_after = n - (idx + 1)
        footer = (
            f"+{rem_after} more in thread ↓ · {link_label}"
            if rem_after > 0 else f"Details in thread ↓ · {link_label}"
        )
        # Account for header + existing bullets + newline before this bullet + newline before footer
        fixed_len = len(header) + sum(len(b) + 1 for b in bullets) + 1 + len(footer) + 1
        avail = POST_LIMIT - fixed_len - 2  # "- 2" for "• "
        if avail < 24:
            break
        # Target crisp ~52-char one-liners so 4 distinct stories fit cleanly
        hook = _trim(pick["title"], min(54, avail))
        bullets.append(f"• {hook}")
        used += 1

    remaining = n - used
    footer = (
        f"+{remaining} more in thread ↓ · {link_label}"
        if remaining > 0 else f"Details in thread ↓ · {link_label}"
    )
    text = "\n".join([header, *bullets, footer])
    assert len(text) <= POST_LIMIT, f"root post exceeded {POST_LIMIT} chars: {len(text)}"

    radar_url = f"{CANON_BASE}/?tab=radar"
    facets = [_facet_for_label(text, link_label, radar_url)]
    embed = {
        "$type": "app.bsky.embed.external",
        "external": {
            "uri": radar_url,
            "title": "GDELT Monitor — Under the Radar",
            "description": f"Niche developments Main Stories may have missed ({n} {noun}).",
        },
    }
    return text, facets, embed


def build_reply_post(pick: dict, index: int, total: int) -> tuple[str, list[dict], dict]:
    """Build one reply post in the thread, guaranteed <= 300 chars with UTF-8 link facet."""
    host = (urllib.parse.urlsplit(pick["url"]).hostname or "").removeprefix("www.")
    link_label = "Evidence · gdeltmonitor.com" if pick["is_event"] else f"Source · {host or 'link'}"
    header = f"[{index}/{total}] {pick['topic_label']}"
    if pick.get("outlet"):
        header += f" · {pick['outlet']}"
    footer = f"\n\n{link_label}"

    # Reserve exact room for header + newlines + footer
    avail = POST_LIMIT - len(header) - len(footer) - 1
    title = _trim(pick["title"], min(125, max(40, avail)))
    why = pick.get("why") or ""
    body = title
    rem = avail - len(title) - 1
    if why and rem >= 28:
        body = f"{title}\n{_trim(why, rem)}"
    text = f"{header}\n{body}{footer}"
    assert len(text) <= POST_LIMIT, f"reply exceeded {POST_LIMIT} chars: {len(text)}"

    facets = [_facet_for_label(text, link_label, pick["url"])]
    embed = {
        "$type": "app.bsky.embed.external",
        "external": {
            "uri": pick["url"],
            "title": _trim(pick["title"], 280),
            "description": _trim(pick.get("why") or pick.get("outlet") or "Under the Radar pick", 280),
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
        thumb = upload_blob(access, REPO / "dashboard" / "static" / "og-card.png")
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
