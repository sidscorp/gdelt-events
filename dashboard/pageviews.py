"""Reader beacon data minimisation and expiry. See PAGEVIEWS.md."""
import hmac
import logging
import secrets
import threading
import time
from contextlib import closing
from ipaddress import ip_address
from urllib.parse import urlsplit

from flask import current_app, request
from werkzeug.exceptions import HTTPException

MAX_PAGEVIEW_ROWS = 100_000


def client_ip():
    peer = request.remote_addr or ""
    try:
        address = ip_address(peer)
        if address.is_loopback:
            return str(ip_address(request.headers.get("CF-Connecting-IP", "").strip()))
        return str(address)
    except ValueError:
        return peer


def ip_hash(day):
    # The dashboard has a persistent Flask secret. Standalone blueprint
    # mounts without one get a random app-local key instead.
    secret = current_app.secret_key or current_app.extensions.setdefault(
        "pageview_key", secrets.token_bytes(32))
    if isinstance(secret, str):
        secret = secret.encode()
    salt = hmac.digest(secret, f"gdelt-pageview:{day}".encode(), "sha256")
    return hmac.digest(salt, client_ip().encode(), "sha256")[:16].hex()


def route_pattern(path):
    try:
        adapter = current_app.url_map.bind(request.host)
        rule, _ = adapter.match(urlsplit(path or "/").path, method="GET", return_rule=True)
        return rule.rule
    except (ValueError, HTTPException):
        return "(unknown)"


def referrer_host(referrer):
    try:
        url = urlsplit(referrer or "")
        if url.scheme in ("http", "https") and url.hostname:
            return url.hostname[:253]
    except ValueError:
        pass
    return ""


def enforce_pageview_cap(db):
    """Keep at most one cap's worth of IDs in the caller's write transaction."""
    # INTEGER PRIMARY KEY supports both the maximum lookup and the range delete.
    return db.execute(
        "DELETE FROM pageview_log WHERE id <= (SELECT max(id) FROM pageview_log) - ?",
        (MAX_PAGEVIEW_ROWS,),
    ).rowcount


def prune_pageviews(now="now"):
    """Delete expired rows even on idle sites. SQLite timestamps are UTC."""
    from models import get_user_db

    with closing(get_user_db()) as db, db:
        if not db.execute("PRAGMA table_info(pageview_log)").fetchone():
            return 0  # Before the first beacon.
        db.execute("CREATE INDEX IF NOT EXISTS pageview_ts ON pageview_log(ts)")
        expired = db.execute("DELETE FROM pageview_log WHERE ts < datetime(?, '-30 days')",
                             (now,)).rowcount
        return expired + enforce_pageview_cap(db)


def _retention_loop():
    while True:
        try:
            prune_pageviews()
        except Exception:
            logging.exception("Pageview retention failed, retrying in one hour")
        time.sleep(3600)


def start_retention_worker():
    threading.Thread(target=_retention_loop, name="pageview-retention", daemon=True).start()
