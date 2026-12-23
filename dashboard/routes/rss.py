"""RSS 2.0 for the same ranked, English first page as a public dashboard view."""
import html
import math
import re
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from flask import Blueprint, Response, abort, current_app, request

from routes.api_feed import api_articles
from routes.pages import CANON_BASE, SITE_TITLE
from views import find_view

bp = Blueprint("rss", __name__)
TTL_SECONDS = 300
ATOM = "http://www.w3.org/2005/Atom"
ET.register_namespace("atom", ATOM)
_INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _render(view, cards):
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    title = SITE_TITLE + (f" — {view['name']}" if view else "")
    ET.SubElement(channel, "title").text = title
    ET.SubElement(channel, "link").text = CANON_BASE + "/" + (f"?view={view['id']}" if view else "")
    ET.SubElement(channel, "description").text = "Top stories from " + title
    ET.SubElement(channel, f"{{{ATOM}}}link", rel="self", type="application/rss+xml",
                  href=CANON_BASE + request.path)
    for card in cards:
        url = card.get("url") or ""
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or not parsed.hostname or _INVALID_XML.search(url):
            continue
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = _INVALID_XML.sub("", card.get("title") or "") or url
        ET.SubElement(item, "link").text = url
        # The publisher link can change as coverage arrives for the same event.
        cluster_id = card.get("cluster_id")
        ET.SubElement(item, "guid").text = f"{CANON_BASE}/event/{cluster_id}" if cluster_id else url
        if card.get("description"):
            # RSS readers interpret description as HTML after decoding XML.
            text = _INVALID_XML.sub("", card["description"])
            ET.SubElement(item, "description").text = html.escape(text)
        if card.get("timestamp"):
            stamp = datetime.fromisoformat(card["timestamp"]).replace(tzinfo=timezone.utc)
            ET.SubElement(item, "pubDate").text = format_datetime(stamp, usegmt=True)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


@bp.get("/rss.xml")
@bp.get("/rss/<view_id>.xml")
def rss(view_id=None):
    view = find_view(view_id)
    if view_id and not view:
        abort(404)
    # Only registered public topics can become cache keys.
    cache = current_app.extensions.setdefault("rss_cache", {})
    expiry, payload = cache.get(view_id, (0, None))
    if expiry <= time.monotonic():
        params = dict(hours=(view or {}).get("default_hours") or 24, match_types="legal",
                      en_only=1, page=1, per_page=50)
        if view:
            params["view"] = view_id
        with current_app.test_request_context("/api/articles", query_string=params):
            response = current_app.make_response(api_articles())
        if response.status_code != 200:
            abort(503)
        payload = _render(view, response.get_json()["articles"])
        expiry = time.monotonic() + TTL_SECONDS
        cache[view_id] = (expiry, payload)
    response = Response(payload, mimetype="application/rss+xml")
    response.cache_control.public = True
    response.cache_control.max_age = max(0, math.ceil(expiry - time.monotonic()))
    response.add_etag()
    return response.make_conditional(request)
