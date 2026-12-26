"""Durable publication history & press-to-prior-event story memory (data/story_memory.db).

Design invariants (STORY-AWARE-BRIEFINGS-AND-RADAR.md, Milestone B):
  * Lives in its own SQLite WAL store (``data/story_memory.db``), completely outside
    ``pipeline/graph_schema.py::replace_graph`` so graph rebuilds never wipe edition
    history or verified press-to-press connections.
  * Works 100% press-only even when ``public_feeds.db`` and ``knowledge_graph.db``
    are absent.
  * Strict temporal cutoff freeze (no lookahead): retrieval only sees editions and
    evidence observed/published strictly before ``cutoff_at``.
  * Explicit separation of ``candidate``, ``selected``, and ``cited`` claims so
    selected-only metadata is never misattributed as published prose.
  * Deterministic syndication/wire collapse, identifier-title compatibility checks,
    geography/scope checks, legal/process state preservation, and self-link/orphan
    suppression.
  * Sidecar enrichment table keyed strictly by ``edition_digest`` so readers never
    mix one edition's prose with another edition's links, and flipping
    ``GDELT_STORY_CONTEXT_MODE=off`` immediately serves plain baseline output.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

DB_NAME = "story_memory.db"
SCHEMA_VERSION = 1
VERIFIER_VERSION_DET = "det-v1"
DEFAULT_LOOKBACK_DAYS = 7
MAX_CANDIDATES_PER_STORY = 6

_CLUSTER_ID_RE = re.compile(r"^c[0-9a-fA-F]{6,32}$")
_EVENT_PATH_RE = re.compile(r"^/event/(c[0-9a-fA-F]{6,32})$")
_CITE_NUM_RE = re.compile(r"\[(\d+)\]")
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_IDENT_RE = re.compile(
    r"\b(?:CVE-\d{4}-\d{4,7}|(?:H\.?R\.?|S\.?R\.?|S\.?|A\.?B\.?|S\.?B\.?)\s?\d{2,6}|"
    r"K\d{6}|510\(k\)|FDA-\d{4}-[A-Z]-\d{3,6})\b",
    re.IGNORECASE,
)

_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "src", "source", "ocid",
}

_WIRE_PATTERNS = {
    "reuters": ("reuters", "reuters.com"),
    "ap": ("associated press", "apnews.com", "ap news"),
    "afp": ("afp", "france 24", "agence france-presse"),
    "bloomberg": ("bloomberg", "bloomberg.com"),
    "upi": ("upi", "upi.com"),
    "xinhua": ("xinhua", "news.cn"),
    "kyodo": ("kyodo", "kyodonews"),
    "tass": ("tass", "tass.com"),
    "dpa": ("dpa", "dpa-international"),
}

_STOPWORDS = {
    "the", "and", "for", "are", "but", "not", "you", "all", "can", "had", "her",
    "was", "one", "our", "out", "day", "get", "has", "him", "his", "how", "its",
    "let", "may", "new", "now", "old", "see", "two", "way", "who", "did", "own",
    "say", "she", "too", "use", "via", "yet", "set", "run", "put", "top", "try",
    "per", "off", "nor", "few", "got", "saw", "won", "also", "been", "both",
    "each", "even", "ever", "from", "full", "give", "goes", "good", "have",
    "here", "into", "just", "keep", "know", "less", "like", "long", "look",
    "made", "many", "more", "most", "much", "must", "name", "near", "next",
    "once", "only", "onto", "over", "part", "past", "real", "said", "same",
    "seen", "self", "show", "some", "soon", "such", "sure", "take", "tell",
    "than", "that", "them", "then", "they", "this", "thus", "told", "took",
    "true", "turn", "upon", "used", "very", "want", "well", "went", "were",
    "what", "when", "whom", "wide", "will", "with", "your", "across", "among",
    "become", "becomes", "behind", "beyond", "cannot", "coming", "either",
    "enough", "except", "facing", "failed", "fails", "finds", "given", "gives",
    "going", "great", "having", "inside", "issued", "itself", "likely", "limits",
    "making", "nearly", "needed", "others", "really", "remain", "remains",
    "seeking", "seeks", "seems", "shown", "taking", "things", "though",
    "trying", "unlike", "wanted", "would", "could", "should", "there", "these",
    "those", "their", "where", "which", "while", "about", "after", "again",
    "against", "before", "being", "below", "between", "under", "until", "above",
}

_GENERIC_TOKENS = _STOPWORDS | {
    "about", "after", "again", "against", "agency", "alert", "alerts", "amid",
    "among", "announced", "announces", "another", "around", "article", "articles",
    "authorities", "authority", "back", "because", "been", "before", "being",
    "between", "bill", "bills", "briefing", "business", "call", "called", "calling",
    "calls", "case", "cases", "center", "chief", "city", "claim", "claimed", "claims",
    "company", "companies", "concern", "concerns", "confirm", "confirmed", "confirms",
    "conflict", "continue", "continued", "continues", "could", "country", "countries",
    "court", "coverage", "crisis", "current", "daily", "data", "days", "deal", "death",
    "deaths", "decision", "department", "despite", "details", "development",
    "developments", "during", "earlier", "early", "economy", "effort", "efforts",
    "emergency", "event", "events", "executive", "expected", "experts", "federal",
    "first", "five", "following", "force", "forces", "foreign", "former", "found",
    "four", "friday", "from", "future", "general", "global", "government",
    "governments", "group", "groups", "have", "health", "heavy", "high", "house",
    "impact", "including", "increase", "industry", "international", "into", "issue",
    "issues", "joint", "judge", "killed", "large", "last", "later", "latest",
    "launch", "launched", "law", "laws", "leader", "leaders", "legal", "level",
    "local", "major", "make", "makes", "manufacturer", "many", "market", "markets",
    "measure", "measures", "media", "meeting", "member", "members", "million",
    "minister", "ministry", "monday", "month", "months", "more", "most", "move",
    "national", "near", "need", "news", "next", "north", "notice", "number",
    "official", "officials", "ongoing", "only", "open", "order", "other", "outbreak",
    "outbreaks", "over", "part", "party", "past", "people", "percent", "period",
    "plan", "planned", "plans", "police", "policy", "possible", "potential", "power",
    "president", "press", "price", "prices", "prime", "private", "product", "products",
    "program", "project", "public", "raise", "raises", "rate", "rates", "recent",
    "record", "records", "region", "regional", "release", "released", "report",
    "reported", "reporting", "reports", "research", "response", "review", "right",
    "rights", "risk", "risks", "rule", "rules", "safety", "said", "same", "saturday",
    "says", "second", "sector", "security", "senate", "service", "services", "several",
    "share", "shares", "should", "show", "shows", "side", "sides", "signal", "since",
    "site", "sites", "situation", "small", "some", "source", "sources", "south",
    "special", "spokesperson", "state", "statement", "states", "still", "story",
    "stories", "strike", "strikes", "study", "sunday", "support", "system", "systems",
    "take", "takes", "talks", "target", "targets", "team", "tech", "technology",
    "tell", "tells", "than", "that", "their", "them", "then", "there", "these",
    "they", "third", "this", "those", "threat", "three", "through", "thursday",
    "time", "times", "today", "told", "total", "toward", "trade", "travel", "tuesday",
    "two", "under", "union", "united", "until", "update", "updates", "used", "using",
    "very", "video", "warn", "warned", "warning", "warnings", "warns", "watch",
    "water", "wednesday", "week", "weeks", "were", "west", "what", "when", "where",
    "which", "while", "wide", "will", "with", "within", "without", "work", "workers",
    "working", "world", "would", "year", "years", "yesterday", "action", "actions",
    "attack", "attacks", "fda", "recall", "recalls", "clearance", "clearances",
    "enforcement", "device", "devices", "drug", "drugs", "medical", "patient",
    "patients", "hospital", "hospitals", "disease", "virus", "infection",
    "infections", "vaccine", "vaccines",
}

# Major countries/jurisdictions for geographic-scope compatibility checks.
_GEO_ALIASES = {
    "ukraine": "ukraine", "kyiv": "ukraine", "kiev": "ukraine", "zelenskyy": "ukraine",
    "zelensky": "ukraine", "kharkiv": "ukraine", "odesa": "ukraine",
    "russia": "russia", "moscow": "russia", "kremlin": "russia", "putin": "russia",
    "drc": "drc", "dr congo": "drc", "congo": "drc", "kinshasa": "drc", "goma": "drc",
    "kenya": "kenya", "nairobi": "kenya",
    "uganda": "uganda", "kampala": "uganda",
    "ghana": "ghana", "accra": "ghana",
    "afghanistan": "afghanistan", "kabul": "afghanistan",
    "china": "china", "beijing": "china", "shanghai": "china",
    "taiwan": "taiwan", "taipei": "taiwan",
    "iran": "iran", "tehran": "iran", "hormuz": "iran",
    "israel": "israel", "gaza": "gaza", "jerusalem": "israel", "tel aviv": "israel",
    "lebanon": "lebanon", "beirut": "lebanon",
    "syria": "syria", "damascus": "syria",
    "iraq": "iraq", "baghdad": "iraq",
    "kuwait": "kuwait",
    "yemen": "yemen",
    "sudan": "sudan", "khartoum": "sudan",
    "india": "india", "delhi": "india", "mumbai": "india", "lakshadweep": "india",
    "pakistan": "pakistan", "islamabad": "pakistan",
    "japan": "japan", "tokyo": "japan",
    "south korea": "south_korea", "seoul": "south_korea",
    "north korea": "north_korea", "pyongyang": "north_korea",
    "singapore": "singapore", "malaysia": "malaysia", "johor": "malaysia",
    "france": "france", "paris": "france",
    "germany": "germany", "berlin": "germany",
    "britain": "uk", "uk": "uk", "london": "uk",
    "canada": "canada", "ottawa": "canada",
    "mexico": "mexico",
    "brazil": "brazil",
    "serbia": "serbia", "belgrade": "serbia", "kosovo": "kosovo", "hungary": "hungary",
    "poland": "poland", "warsaw": "poland", "turkey": "turkey", "ankara": "turkey",
    "egypt": "egypt", "cairo": "egypt", "saudi arabia": "saudi", "riyadh": "saudi",
    "dubai": "uae", "uae": "uae", "qatar": "qatar", "doha": "qatar",
    "australia": "australia", "nigeria": "nigeria", "ethiopia": "ethiopia",
    "south africa": "south_africa", "argentina": "argentina", "venezuela": "venezuela",
    "vietnam": "vietnam", "thailand": "thailand", "indonesia": "indonesia",
    "philippines": "philippines", "spain": "spain", "italy": "italy", "sweden": "sweden",
    "united states": "us", "u.s.": "us", "washington": "us",
    "new york": "us_ny", "california": "us_ca", "texas": "us_tx",
    "king county": "us_wa", "seattle": "us_wa",
}

_REGIONAL_BRIDGE_TOKENS = {"who", "un", "unicef", "cdc", "ecdc", "nato", "eu", "asean", "regional", "border", "africa"}

_STATE_RULES: list[tuple[str, re.Pattern]] = [
    ("convicted", re.compile(r"\b(?:convicted|sentenced|guilty verdict|found guilty)\b", re.I)),
    ("charged", re.compile(r"\b(?:indicted|charged with|faces charges|criminal charges|prosecutors charged)\b", re.I)),
    ("accused", re.compile(r"\b(?:accused|accuses|alleged|allegations|alleges|blamed)\b", re.I)),
    ("expired", re.compile(r"\b(?:expired|ended|lapsed|came to an end|after (?:it|the truce|the ceasefire) ended|post-expiry)\b", re.I)),
    ("effective", re.compile(r"\b(?:took effect|takes effect|entered into force|now in effect|enacted|went into effect)\b", re.I)),
    ("agreed", re.compile(r"\b(?:signed into law|signed the bill|approved|passed|agreed to|ratified|reached (?:a |an )?(?:deal|agreement|truce))\b", re.I)),
    ("proposed", re.compile(r"\b(?:proposed|proposes|called for|calls for|intends to sign|intent to sign|plans to sign|expected to sign|drafted|pitch(?:ed|ing)?|considering|weighing|urged)\b", re.I)),
]


def utc_now_iso(instant: datetime | None = None) -> str:
    dt = (instant or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_utc(value: str | datetime | int | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    s = str(value).strip()
    if not s:
        return None
    if s.isdigit() and len(s) >= 8:
        s = s.zfill(14)[:14]
        try:
            return datetime(
                int(s[0:4]), int(s[4:6]), int(s[6:8]),
                int(s[8:10]), int(s[10:12]), int(s[12:14]),
            )
        except ValueError:
            return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19] if "T" in fmt or " " in fmt else s[:10], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def fmt_utc_stamp(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def normalize_view(view_id: str | None) -> str:
    """Explicitly normalize global aliases ('', '_all', 'global') to 'global'."""
    v = (view_id or "").strip().lower()
    if not v or v in ("_all", "global", "all"):
        return "global"
    return v


def content_digest(text: str | None) -> str:
    norm = " ".join((text or "").split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


def make_edition_key(product: str, canonical_view: str, generated_at: str, digest: str) -> str:
    raw = f"{product}|{canonical_view}|{generated_at}|{digest}"
    return "ed_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def validate_cluster_id(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if _CLUSTER_ID_RE.match(s):
        return s
    m = _EVENT_PATH_RE.match(s)
    if m:
        return m.group(1)
    return None


def canonicalize_url(url: str | None) -> str:
    if not url or not isinstance(url, str):
        return ""
    u = url.strip()
    if not u.startswith(("http://", "https://")):
        return ""
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if not host:
        return ""
    qs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    clean_qs = [(k, v) for k, v in qs if k.lower() not in _TRACKING_PARAMS]
    clean_qs.sort()
    path = parsed.path.rstrip("/") or "/"
    query = urllib.parse.urlencode(clean_qs)
    return urllib.parse.urlunsplit(("https", host, path, query, ""))


def detect_source_family(outlet: str | None, url: str | None) -> str:
    blob = f"{outlet or ''} {url or ''}".lower()
    for fam, needles in _WIRE_PATTERNS.items():
        if any(n in blob for n in needles):
            return fam
    if url:
        try:
            host = (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.")
            if host:
                return host
        except ValueError:
            pass
    clean = re.sub(r"[^a-z0-9]+", "-", (outlet or "").lower()).strip("-")
    return clean or "unknown"


def detect_state_label(text: str | None) -> str:
    s = text or ""
    for label, rx in _STATE_RULES:
        if rx.search(s):
            return label
    return "reported"


def _content_tokens(text: str | None) -> set[str]:
    words = re.findall(r"[a-zA-Z0-9][a-zA-Z0-9'-]{2,}", (text or "").lower())
    out = set()
    for w in words:
        w = w.strip("'-")
        if len(w) < 4 or w.isdigit() or w in _GENERIC_TOKENS:
            continue
        out.add(w)
    return out


def _headline_tokens(text: str | None) -> set[str]:
    words = re.findall(r"[a-z0-9]{2,}", (text or "").lower())
    stop = {"the", "and", "for", "with", "from", "into", "over", "amid", "after", "says", "said"}
    return {w for w in words if w not in stop}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / float(len(a | b))


def _extract_entities(text: str | None) -> set[str]:
    """Extract multi-word proper nouns and distinctive acronyms/entities."""
    s = text or ""
    ents: set[str] = set()
    # Multi-word capitalized phrases (e.g. "DR Congo", "King County", "Georgia Today")
    for m in re.finditer(r"\b(?:[A-Z][a-zA-Z0-9'’-]+(?:\s+[A-Z][a-zA-Z0-9'’-]+)+)\b", s):
        phrase = m.group(0).strip().lower()
        parts = [p for p in phrase.split() if p not in _GENERIC_TOKENS]
        if parts and len(phrase) >= 5:
            ents.add(phrase)
    # Distinctive all-caps acronyms (WHO, FDA, CDC, NATO, CVE, etc.)
    for m in re.finditer(r"\b[A-Z]{2,6}\b", s):
        tok = m.group(0).lower()
        if tok not in {"the", "and", "for", "new", "now", "utc", "est", "edt", "gmt", "usd", "api"}:
            ents.add(tok)
    # Single proper nouns not at start of sentence (e.g., Zelenskyy, Kyiv, Ebola, Ghana)
    for m in re.finditer(r"(?<=[a-z,;:—–-]\s)([A-Z][a-z]{3,})\b", s):
        w = m.group(1).lower()
        if w not in _GENERIC_TOKENS:
            ents.add(w)
    return ents


def _extract_identifiers(text: str | None) -> set[str]:
    if not text:
        return set()
    out = set()
    for m in _IDENT_RE.finditer(text):
        norm = re.sub(r"[\s.]+", "", m.group(0).upper())
        out.add(norm)
    return out


_GEO_WORD_TOKENS = {
    w for alias in _GEO_ALIASES for w in re.findall(r"[a-z]{2,}", alias.lower())
}


def _subject_tokens(text: str | None) -> set[str]:
    return _content_tokens(text) - _GEO_WORD_TOKENS
def _extract_geos(text: str | None) -> set[str]:
    low = f" {(text or '').lower()} "
    found: set[str] = set()
    for alias, code in _GEO_ALIASES.items():
        if re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", low):
            found.add(code)
    return found


def _has_stale_year_in_text(text: str | None, ref_year: int) -> bool:
    for m in _YEAR_RE.finditer(text or ""):
        y = int(m.group(1))
        if 1995 <= y <= ref_year - 2:
            return True
    return False


_DANGLING_TAIL = {
    "a", "an", "and", "as", "at", "between", "by", "despite", "for", "from", "in",
    "into", "of", "on", "or", "over", "the", "to", "with", "amid", "after", "before",
    "about", "under", "through", "against", "during", "toward",
}


_OUTLET_SUFFIX_RE = re.compile(r"\s+(?:\||—|–|-\s+)(?:[^|]{2,48})$")


def _strip_outlet_chrome(title: str | None) -> str:
    """Strip trailing publisher chrome (' | Arkansas Democrat Gazette') before matching."""
    s = str(title or "").strip()
    if not s:
        return ""
    if " | " in s:
        s = s.rsplit(" | ", 1)[0].strip()
    # Strip trailing " - Outlet.com" / " - Outlet Name" when short (<=4 words)
    m = re.search(r"\s+[-–—]\s+([^-–—]{2,42})$", s)
    if m:
        tail = m.group(1).strip()
        if len(tail.split()) <= 4 and (
            "." in tail
            or any(w in tail.lower() for w in ("news", "times", "post", "herald", "gazette", "online", "daily", "today", "wire", "press", "reuters", "bbc", "cnn", "npr"))
        ):
            s = s[: m.start()].strip()
    return s


def _sanitize_anchor_title(title: str | None, max_len: int = 84) -> str:
    """Clean a title into safe descriptive text (strips markdown/HTML/control chars)."""
    s = _strip_outlet_chrome(title)
    s = re.sub(r"[\x00-\x1f\x7f-\x9f\[\]()<>\"`]", "", s)
    s = re.sub(r"\s+", " ", s).strip(" -–—:|·")
    if len(s) > max_len:
        cut = s[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
        words = cut.split()
        while len(words) > 3 and words[-1].lower().strip(",;:-") in _DANGLING_TAIL:
            words.pop()
        s = " ".join(words).rstrip(" ,;:-") + "…"
    return s


# ---------------------------------------------------------------------------
# SQLite store & versioned schema
# ---------------------------------------------------------------------------
def db_path(data_dir: Path) -> Path:
    return Path(data_dir) / DB_NAME


def connect(data_dir: Path, *, read_only: bool = False) -> sqlite3.Connection:
    p = db_path(data_dir)
    if read_only:
        con = sqlite3.connect(f"file:{p.resolve()}?mode=ro", uri=True, timeout=5.0)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(p), timeout=10.0)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=5000")
    con.row_factory = sqlite3.Row
    return con


def create(con: sqlite3.Connection) -> None:
    """Idempotently initialize versioned schema for story_memory.db."""
    con.executescript("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS editions (
            edition_key    TEXT PRIMARY KEY,
            product        TEXT NOT NULL,
            canonical_view TEXT NOT NULL,
            recap_date     TEXT,
            generated_at   TEXT NOT NULL,
            cutoff_at      TEXT NOT NULL,
            content_digest TEXT NOT NULL,
            history_id     INTEGER,
            article_count  INTEGER NOT NULL DEFAULT 0,
            indexed_at     TEXT NOT NULL,
            UNIQUE (product, canonical_view, generated_at, content_digest)
        );
        CREATE INDEX IF NOT EXISTS ix_editions_cutoff
            ON editions (cutoff_at DESC, generated_at DESC);
        CREATE INDEX IF NOT EXISTS ix_editions_view_cutoff
            ON editions (canonical_view, cutoff_at DESC);

        CREATE TABLE IF NOT EXISTS published_claims (
            claim_id       TEXT PRIMARY KEY,
            edition_key    TEXT NOT NULL REFERENCES editions(edition_key) ON DELETE CASCADE,
            source_ref     TEXT NOT NULL,
            cluster_id     TEXT,
            citation_num   INTEGER,
            status         TEXT NOT NULL, -- 'cited' | 'selected' | 'candidate'
            headline       TEXT NOT NULL,
            excerpt        TEXT NOT NULL DEFAULT '',
            actor          TEXT,
            action         TEXT,
            obj            TEXT,
            jurisdiction   TEXT,
            state_label    TEXT NOT NULL DEFAULT 'reported',
            event_time     TEXT,
            confidence     INTEGER NOT NULL DEFAULT 70
        );
        CREATE INDEX IF NOT EXISTS ix_claims_edition ON published_claims (edition_key);
        CREATE INDEX IF NOT EXISTS ix_claims_cluster ON published_claims (cluster_id);
        CREATE INDEX IF NOT EXISTS ix_claims_status ON published_claims (status, cluster_id);

        CREATE TABLE IF NOT EXISTS evidence (
            evidence_id      TEXT PRIMARY KEY,
            edition_key      TEXT NOT NULL REFERENCES editions(edition_key) ON DELETE CASCADE,
            cluster_id       TEXT,
            canonical_url    TEXT NOT NULL DEFAULT '',
            source_family    TEXT NOT NULL DEFAULT 'unknown',
            headline         TEXT NOT NULL,
            rep_member       TEXT NOT NULL DEFAULT '',
            published_at     TEXT,
            first_observed_at TEXT,
            edition_at       TEXT NOT NULL,
            supporting_span  TEXT NOT NULL DEFAULT '',
            member_urls_json TEXT NOT NULL DEFAULT '[]',
            topics_json      TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS ix_evidence_edition ON evidence (edition_key);
        CREATE INDEX IF NOT EXISTS ix_evidence_cluster ON evidence (cluster_id);
        CREATE INDEX IF NOT EXISTS ix_evidence_url ON evidence (canonical_url);

        CREATE TABLE IF NOT EXISTS connections (
            connection_id              TEXT PRIMARY KEY,
            src_cluster_id             TEXT NOT NULL,
            dst_cluster_id             TEXT NOT NULL,
            relation                   TEXT NOT NULL,
            direction                  TEXT NOT NULL,
            forward_label              TEXT NOT NULL,
            reverse_label              TEXT NOT NULL,
            dst_title                  TEXT NOT NULL,
            dst_date                   TEXT,
            src_title                  TEXT NOT NULL DEFAULT '',
            src_date                   TEXT,
            supporting_evidence_ids_json TEXT NOT NULL DEFAULT '[]',
            basis                      TEXT NOT NULL DEFAULT '',
            verifier_version           TEXT NOT NULL,
            decision                   TEXT NOT NULL, -- 'accepted' | 'rejected'
            rejection_reason           TEXT,
            built_at                   TEXT NOT NULL,
            reference_version          TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_conn_src ON connections (src_cluster_id, decision);
        CREATE INDEX IF NOT EXISTS ix_conn_dst ON connections (dst_cluster_id, decision);

        CREATE TABLE IF NOT EXISTS story_context_sidecar (
            edition_digest    TEXT PRIMARY KEY,
            canonical_view    TEXT NOT NULL,
            mode              TEXT NOT NULL, -- 'shadow' | 'on'
            generated_at      TEXT NOT NULL,
            cutoff_at         TEXT NOT NULL,
            baseline_briefing TEXT NOT NULL,
            enriched_briefing TEXT,
            links_json        TEXT NOT NULL DEFAULT '[]',
            diagnostics_json  TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS ix_sidecar_view_time
            ON story_context_sidecar (canonical_view, generated_at DESC);
    """)
    row = con.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (SCHEMA_VERSION,)).fetchone()
    if not row:
        con.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (SCHEMA_VERSION, utc_now_iso()),
        )
    con.commit()


# ---------------------------------------------------------------------------
# Edition indexing (from live writes or idempotent backfill from briefing_history)
# ---------------------------------------------------------------------------
def _extract_prose_sentences_by_cite(briefing_text: str) -> dict[int, str]:
    """Map local citation number [N] -> single-story bullet excerpt from briefing prose.

    Deliberately ignores multi-story synthesis paragraphs (len(unique_cites) > 1)
    so unrelated stories mentioned in the same big_picture paragraph never
    cross-contaminate each other's claim excerpts.
    """
    out: dict[int, str] = {}
    for line in (briefing_text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        is_bullet = bool(re.match(r"^[-*•]\s+", s))
        nums = list(dict.fromkeys(int(m.group(1)) for m in _CITE_NUM_RE.finditer(s)))
        if not nums:
            continue
        # Only bind single-story bullets (or single-cite sentences) to prevent cross-story bleed
        if not is_bullet and len(nums) > 1:
            continue
        if len(nums) > 2:
            continue
        clean = re.sub(r"^[-*•]\s+", "", s)
        clean = re.sub(r"\*\*([^*]+)\*\*", r"\1", clean)
        clean = re.sub(r"\[(?:NEW|ONGOING[^\]]*|MATERIAL UPDATE[^\]]*|REPORTED [^\]]+|PRIOR[^\]]*|FOLLOW-UP[^\]]*)\]\s*", "", clean)
        clean = " ".join(clean.split())[:320]
        target_nums = [nums[0]] if is_bullet else nums
        for n in target_nums:
            if n not in out or (is_bullet and len(clean) > len(out[n])):
                out[n] = clean
    return out


def _extract_payload_items_by_id(meta: dict) -> dict[int, dict]:
    out: dict[int, dict] = {}
    payload = meta.get("payload") if isinstance(meta, dict) else None
    if not isinstance(payload, dict):
        return out
    for item in payload.get("what_matters_now") or []:
        if isinstance(item, dict) and isinstance(item.get("id"), int):
            out[item["id"]] = item
    return out


def index_edition(
    con: sqlite3.Connection,
    *,
    product: str,
    view_id: str | None,
    generated_at: str,
    briefing_text: str,
    sources: list[dict] | None,
    meta: dict | None = None,
    recap_date: str | None = None,
    history_id: int | None = None,
    article_count: int = 0,
) -> str | None:
    """Idempotently index one published Now or Daily edition into story_memory.db.

    Returns the deterministic ``edition_key`` (or None if skipped/invalid).
    Never indexes empty text, failed runs, or shadow outputs.
    """
    if product not in ("now", "daily"):
        return None
    if not briefing_text or not briefing_text.strip():
        return None
    if isinstance(meta, dict) and meta.get("shadow_only"):
        return None

    cview = normalize_view(view_id)
    gen_dt = parse_utc(generated_at)
    if gen_dt is None:
        return None
    gen_str = fmt_utc_stamp(gen_dt) or generated_at

    cutoff_raw = (meta or {}).get("candidate_observed_at") if isinstance(meta, dict) else None
    if product == "daily" and recap_date:
        # A Daily Recap covers the completed UTC day; cutoff is end of that day or generated_at
        cutoff_dt = parse_utc(f"{recap_date} 23:59:59") or gen_dt
    else:
        cutoff_dt = parse_utc(cutoff_raw) or gen_dt
    cutoff_str = fmt_utc_stamp(min(cutoff_dt, gen_dt)) or gen_str

    digest = content_digest(briefing_text)
    ed_key = make_edition_key(product, cview, gen_str, digest)

    existing = con.execute("SELECT 1 FROM editions WHERE edition_key = ?", (ed_key,)).fetchone()
    if existing:
        return ed_key

    prose_by_cite = _extract_prose_sentences_by_cite(briefing_text)
    payload_by_id = _extract_payload_items_by_id(meta or {})
    # Carried stories were indexed with the edition that first published them.
    src_list = [s for s in (sources or []) if isinstance(s, dict)
                and not s.get("carried") and not s.get("supporting")]
    now_str = utc_now_iso()

    claims_rows = []
    ev_rows = []
    for idx, src in enumerate(src_list, 1):
        cite_n = src.get("n") if isinstance(src.get("n"), int) else idx
        cid = validate_cluster_id(src.get("cluster_id")) or validate_cluster_id(src.get("event_url"))
        raw_link = src.get("link") or src.get("url") or ""
        canon_url = canonicalize_url(raw_link)
        title = (src.get("title") or "").strip()
        if not title and not cid and not canon_url:
            continue

        outlet = (src.get("outlet") or "").strip()
        source_fam = detect_source_family(outlet, raw_link)
        chosen = bool(src.get("chosen"))
        wm = payload_by_id.get(cite_n)
        excerpt = ""
        if wm:
            parts = [wm.get("headline") or "", wm.get("what_happened") or "", wm.get("why_it_matters") or ""]
            excerpt = " ".join(p.strip() for p in parts if p and p.strip())[:360]
        elif cite_n in prose_by_cite:
            excerpt = prose_by_cite[cite_n]

        if chosen and excerpt:
            status = "cited"
        elif chosen:
            status = "selected"
        else:
            status = "candidate"

        source_ref = cid or canon_url or f"src:{cite_n}:{content_digest(title)[:10]}"
        member_urls: list[str] = []
        if canon_url:
            member_urls.append(canon_url)
        for m in src.get("latest_coverage") or []:
            if isinstance(m, dict):
                mu = canonicalize_url(m.get("url"))
                if mu and mu not in member_urls:
                    member_urls.append(mu)

        first_obs = fmt_utc_stamp(parse_utc(src.get("first_seen")))
        ev_time = (src.get("event_date") or "").strip() or None
        if ev_time and not re.match(r"^\d{4}-\d{2}-\d{2}$", ev_time):
            ev_time = None
        pub_at = fmt_utc_stamp(parse_utc(src.get("published_at")))  # NULL if unknown

        claim_text = f"{title} {excerpt}".strip()
        state_lbl = detect_state_label(claim_text)
        geos = sorted(_extract_geos(claim_text))
        jurisdiction = geos[0] if geos else None

        claim_id = "clm_" + hashlib.sha256(f"{ed_key}|{cite_n}|{source_ref}".encode("utf-8")).hexdigest()[:20]
        ev_id = "ev_" + hashlib.sha256(f"{ed_key}|{cite_n}|{source_ref}".encode("utf-8")).hexdigest()[:20]

        claims_rows.append((
            claim_id, ed_key, source_ref, cid, cite_n, status,
            title[:240], excerpt, None, None, None, jurisdiction, state_lbl,
            ev_time, 85 if status == "cited" else (70 if status == "selected" else 40),
        ))
        ev_rows.append((
            ev_id, ed_key, cid, canon_url, source_fam,
            title[:240], (src.get("latest_title") or title)[:240],
            pub_at, first_obs, gen_str,
            (excerpt or (src.get("event_date_evidence") or ""))[:320],
            json.dumps(member_urls[:20], ensure_ascii=True),
            json.dumps([cview], ensure_ascii=True),
        ))

    with con:
        con.execute(
            """
            INSERT OR IGNORE INTO editions (
                edition_key, product, canonical_view, recap_date, generated_at,
                cutoff_at, content_digest, history_id, article_count, indexed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ed_key, product, cview, recap_date, gen_str, cutoff_str,
             digest, history_id, int(article_count or len(src_list)), now_str),
        )
        if claims_rows:
            con.executemany(
                """
                INSERT OR IGNORE INTO published_claims (
                    claim_id, edition_key, source_ref, cluster_id, citation_num,
                    status, headline, excerpt, actor, action, obj, jurisdiction,
                    state_label, event_time, confidence
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                claims_rows,
            )
        if ev_rows:
            con.executemany(
                """
                INSERT OR IGNORE INTO evidence (
                    evidence_id, edition_key, cluster_id, canonical_url, source_family,
                    headline, rep_member, published_at, first_observed_at, edition_at,
                    supporting_span, member_urls_json, topics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ev_rows,
            )
    return ed_key


def sync_from_users_db(
    data_dir: Path,
    *,
    source_users_db: Path | None = None,
    days: int = DEFAULT_LOOKBACK_DAYS,
    now: datetime | None = None,
) -> dict:
    """Idempotently ingest recent Now + Daily editions from users.db::briefing_history."""
    users_path = Path(source_users_db) if source_users_db else (Path(data_dir) / "users.db")
    if not users_path.exists():
        return {"indexed": 0, "scanned": 0, "skipped": 0, "note": "users.db absent"}

    ref_now = (now or datetime.now(timezone.utc))
    if ref_now.tzinfo is not None:
        ref_now = ref_now.astimezone(timezone.utc).replace(tzinfo=None)
    since_str = (ref_now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

    ucon = sqlite3.connect(f"file:{users_path.resolve()}?mode=ro", uri=True, timeout=5.0)
    ucon.row_factory = sqlite3.Row
    try:
        rows = ucon.execute(
            """
            SELECT id, view_id, product, recap_date, generated_at, briefing,
                   article_count, sources_json, meta_json
            FROM briefing_history
            WHERE product IN ('now', 'daily')
              AND generated_at >= ?
            ORDER BY generated_at ASC, id ASC
            """,
            (since_str,),
        ).fetchall()
    finally:
        ucon.close()

    con = connect(data_dir)
    indexed = 0
    skipped = 0
    try:
        create(con)
        for r in rows:
            try:
                sources = json.loads(r["sources_json"] or "[]")
            except Exception:
                sources = []
            try:
                meta = json.loads(r["meta_json"] or "{}")
            except Exception:
                meta = {}
            ek = index_edition(
                con,
                product=r["product"],
                view_id=r["view_id"],
                generated_at=r["generated_at"],
                briefing_text=r["briefing"] or "",
                sources=sources,
                meta=meta,
                recap_date=r["recap_date"],
                history_id=r["id"],
                article_count=r["article_count"] or 0,
            )
            if ek:
                indexed += 1
            else:
                skipped += 1
    finally:
        con.close()
    return {"indexed": indexed, "scanned": len(rows), "skipped": skipped}


# ---------------------------------------------------------------------------
# Press-event -> prior-event retrieval, syndication collapse & classification
# ---------------------------------------------------------------------------
def _collapse_syndicated(records: list[dict]) -> list[dict]:
    """Collapse syndicated copies (same canonical URL, wire + similar headline, or near-dup)."""
    families: list[dict] = []
    for rec in records:
        url = rec.get("canonical_url") or ""
        fam = rec.get("source_family") or "unknown"
        htoks = _headline_tokens(rec.get("headline"))
        merged = False
        for existing in families:
            same_url = bool(url and existing.get("canonical_url") and url == existing["canonical_url"])
            sim = _jaccard(htoks, existing["_htoks"])
            same_wire = fam in _WIRE_PATTERNS and fam == existing.get("source_family") and sim >= 0.55
            near_dup = sim >= 0.72
            same_cluster = bool(rec.get("cluster_id") and rec["cluster_id"] == existing.get("cluster_id"))
            if same_url or same_wire or near_dup or same_cluster:
                existing["syndication_count"] += 1
                existing["supporting_evidence_ids"].append(rec["evidence_id"])
                # Prefer cited over selected, and keep the most recent edition copy
                if (rec["status"] == "cited" and existing["status"] != "cited") or (
                    rec["status"] == existing["status"] and rec["edition_at"] > existing["edition_at"]
                ):
                    for k in ("headline", "excerpt", "status", "edition_at", "cutoff_at",
                              "product", "canonical_view", "state_label", "event_time",
                              "cluster_id", "supporting_span"):
                        if rec.get(k):
                            existing[k] = rec[k]
                for mu in rec.get("member_urls") or []:
                    if mu not in existing["member_urls"]:
                        existing["member_urls"].append(mu)
                merged = True
                break
        if not merged:
            item = dict(rec)
            item["_htoks"] = htoks
            item["syndication_count"] = 1
            item["supporting_evidence_ids"] = [rec["evidence_id"]]
            item["member_urls"] = list(rec.get("member_urls") or [])
            families.append(item)
    return families


def classify_prior_candidate(
    current: dict,
    prior: dict,
    *,
    ref_now: datetime,
    is_live_target: Callable[[str], bool] | None = None,
) -> dict:
    """Classify & verify one (current story, prior evidence family) pair.

    Returns a structured verdict dict with:
      relation, decision ('accepted'|'rejected'), rejection_reason,
      direction, forward_label, reverse_label, attribution, score, basis,
      dst_cluster_id, dst_title, dst_date.
    """
    src_cid = validate_cluster_id(current.get("cluster_id")) or validate_cluster_id(current.get("event_url"))
    dst_cid = validate_cluster_id(prior.get("cluster_id"))

    src_title = _strip_outlet_chrome(current.get("title") or "")
    src_desc = (current.get("description") or "").strip()
    src_text = f"{src_title} {src_desc}".strip()
    dst_title = _strip_outlet_chrome(prior.get("headline") or "")
    dst_excerpt = (prior.get("excerpt") or prior.get("supporting_span") or "").strip()
    dst_text = f"{dst_title} {dst_excerpt}".strip()

    dst_date = prior.get("event_time") or (prior.get("edition_at") or "")[:10] or None
    clean_dst_title = _sanitize_anchor_title(dst_title)

    base = {
        "src_cluster_id": src_cid or "",
        "dst_cluster_id": dst_cid or "",
        "dst_title": clean_dst_title,
        "dst_date": dst_date,
        "dst_product": prior.get("product"),
        "dst_view": prior.get("canonical_view"),
        "dst_status": prior.get("status"),
        "syndication_count": prior.get("syndication_count", 1),
        "supporting_evidence_ids": prior.get("supporting_evidence_ids", []),
        "attribution": "published_edition" if (prior.get("status") == "cited" and dst_excerpt) else "earlier_reporting",
        "direction": "prior_to_current",
    }

    def _reject(relation: str, reason: str, score: float = 0.0, basis: str = "") -> dict:
        return {
            **base,
            "relation": relation,
            "decision": "rejected",
            "rejection_reason": reason,
            "forward_label": "",
            "reverse_label": "",
            "score": round(score, 3),
            "basis": basis,
        }

    # 1. No target cluster or self-link
    if not dst_cid:
        return _reject("insufficient", "no_verified_target_cluster")
    if src_cid and dst_cid == src_cid:
        return _reject("repeat", "self_link_same_cluster")

    # 2. Target liveness check (expired / pruned / unarchived target rejected)
    if is_live_target is not None and not is_live_target(dst_cid):
        return _reject("insufficient", "target_event_expired_or_missing")

    # 3. Stale article year check (e.g. 2022/2023 Radar artifacts)
    if _has_stale_year_in_text(dst_title, ref_now.year):
        return _reject("insufficient", "stale_dated_article")

    # 4. Canonical URL / member URL overlap + wire / near-duplicate repeat check
    src_urls = {canonicalize_url(current.get("link") or current.get("url"))}
    for m in current.get("latest_coverage") or []:
        if isinstance(m, dict):
            cu = canonicalize_url(m.get("url"))
            if cu:
                src_urls.add(cu)
    src_urls.discard("")
    dst_urls = set(prior.get("member_urls") or [])
    if prior.get("canonical_url"):
        dst_urls.add(prior["canonical_url"])

    shared_urls = src_urls & dst_urls
    src_htoks = _headline_tokens(src_title)
    dst_htoks = _headline_tokens(dst_title)
    title_sim = _jaccard(src_htoks, dst_htoks)

    src_fam = detect_source_family(current.get("outlet"), current.get("link") or current.get("url"))
    dst_fam = prior.get("source_family") or "unknown"
    src_state = detect_state_label(src_text)
    dst_state = prior.get("state_label") or detect_state_label(dst_text)

    if shared_urls and title_sim >= 0.65:
        return _reject("repeat", "identical_url_or_syndicated_copy", score=title_sim,
                       basis=f"shared_url title_sim={title_sim:.2f}")
    if (src_fam in _WIRE_PATTERNS and src_fam == dst_fam and title_sim >= 0.55) or title_sim >= 0.78:
        return _reject("repeat", "duplicate_wire_or_near_identical_headline", score=title_sim,
                       basis=f"wire={src_fam} title_sim={title_sim:.2f}")

    # 5. Anchor extraction (identifiers, entities, specific non-generic tokens, geographies)
    src_ids = _extract_identifiers(src_text)
    dst_ids = _extract_identifiers(dst_text)
    shared_ids = src_ids & dst_ids

    src_toks = _content_tokens(src_text)
    dst_toks = _content_tokens(dst_text)
    shared_toks = src_toks & dst_toks

    src_ents = _extract_entities(src_text)
    dst_ents = _extract_entities(dst_text)
    shared_ents = src_ents & dst_ents

    src_geos = _extract_geos(src_text)
    dst_geos = _extract_geos(dst_text)
    shared_geos = src_geos & dst_geos

    # 6. Identifier compatibility check (e.g. NY bill S10462 with incompatible title)
    if shared_ids:
        # Remove the identifier tokens themselves when checking subject compatibility
        non_id_shared = {t for t in shared_toks if t.upper() not in shared_ids}
        if len(non_id_shared) < 2:
            return _reject(
                "insufficient",
                "identifier_title_or_authority_mismatch",
                score=0.1,
                basis=f"shared_ids={sorted(shared_ids)} non_id_overlap={sorted(non_id_shared)}",
            )

    # 7. FDA / manufacturer regulatory action separation check
    fda_context = ("fda" in (src_text + " " + dst_text).lower()) or any(
        w in (src_text + " " + dst_text).lower() for w in ("recall", "510(k)", "warning letter", "clearance")
    )
    if fda_context and not shared_ids:
        # Sharing just a manufacturer + generic FDA words is insufficient without specific product/issue
        if len(shared_toks) < 3:
            return _reject(
                "insufficient",
                "same_manufacturer_or_generic_fda_action",
                score=0.15,
                basis=f"fda_context shared_toks={sorted(shared_toks)}",
            )

    # 8. Geographic scope compatibility check
    # If both explicitly name primary geographies and share NONE of them, reject unless
    # there is an explicit regional/multilateral bridge (e.g., WHO regional warning + specific disease).
    has_regional_bridge = bool((src_ents | dst_ents | src_toks | dst_toks) & _REGIONAL_BRIDGE_TOKENS)
    if src_geos and dst_geos and not shared_geos:
        if not (has_regional_bridge and len(shared_toks) >= 2):
            return _reject(
                "insufficient",
                "incompatible_geography_or_scope",
                score=0.15,
                basis=f"src_geos={sorted(src_geos)} dst_geos={sorted(dst_geos)}",
            )

    # 9. Minimum specificity gate (reject generic-only overlaps and geo-only overlaps
    # such as two unrelated Russia/Ukraine stories with no shared subject/event anchor).
    src_title_subj = _subject_tokens(src_title)
    dst_title_subj = _subject_tokens(dst_title)
    shared_title_subj = src_title_subj & dst_title_subj
    shared_subj_all = _subject_tokens(src_text) & _subject_tokens(dst_text)
    non_geo_ents = {
        e for e in shared_ents
        if not all(w in _GEO_WORD_TOKENS for w in re.findall(r"[a-z]{2,}", e))
    }

    if not shared_urls and not shared_ids:
        if not shared_title_subj and not non_geo_ents:
            reason = "geo_only_no_shared_subject" if shared_geos else "no_headline_anchor_overlap"
            return _reject(
                "insufficient",
                reason,
                score=0.0,
                basis=f"geos={sorted(shared_geos)} src_subj={sorted(src_title_subj)[:5]} dst_subj={sorted(dst_title_subj)[:5]}",
            )

    specific_score = (
        (1.0 if shared_urls else 0.0)
        + 0.45 * len(shared_ids)
        + 0.35 * len(non_geo_ents)
        + 0.30 * len(shared_title_subj)
        + 0.15 * len(shared_subj_all - shared_title_subj)
        + 0.20 * len(shared_geos)
    )
    if not shared_urls and not shared_ids:
        if len(shared_title_subj) < 1 and len(non_geo_ents) < 1:
            return _reject(
                "insufficient",
                "generic_or_weak_overlap",
                score=specific_score,
                basis=f"subj={sorted(shared_title_subj)} ents={sorted(non_geo_ents)}",
            )
        if len(shared_title_subj) < 2 and not (shared_title_subj and (shared_geos or non_geo_ents)):
            return _reject(
                "insufficient",
                "insufficient_specific_anchors",
                score=specific_score,
                basis=f"subj={sorted(shared_title_subj)} geos={sorted(shared_geos)} ents={sorted(non_geo_ents)}",
            )
        if specific_score < 0.70:
            return _reject(
                "insufficient",
                "below_specificity_threshold",
                score=specific_score,
                basis=f"score={specific_score:.2f} subj={sorted(shared_title_subj)}",
            )

    # 10. Repeat-of-same-action check (e.g., chip export bill intent-to-sign repeated)
    if src_state == dst_state and src_state == "proposed" and title_sim >= 0.45:
        return _reject(
            "repeat",
            "same_proposed_action_already_reported",
            score=specific_score,
            basis=f"state={src_state} title_sim={title_sim:.2f}",
        )

    # 11. Relation & plain-English directional label classification
    if dst_state == "proposed" and src_state in ("agreed", "effective", "expired", "reported"):
        relation = "changed_action"
        forward_label = "Earlier proposal"
        reverse_label = "Subsequent development"
    elif dst_state == "accused" and src_state in ("charged", "convicted"):
        relation = "changed_action"
        forward_label = "Earlier accusation"
        reverse_label = "Subsequent legal action"
    elif dst_state == "agreed" and src_state in ("effective", "expired"):
        relation = "changed_action"
        forward_label = "Earlier agreement"
        reverse_label = "Subsequent status update"
    elif src_state == "accused" and dst_state in ("proposed", "agreed", "expired", "reported"):
        relation = "related_background"
        forward_label = "Earlier coverage"
        reverse_label = "Accusations reported"
    elif dst_state == "expired" or ("truce" in dst_text.lower() or "ceasefire" in dst_text.lower()):
        relation = "related_background"
        forward_label = "Earlier truce coverage" if "truce" in dst_text.lower() else "Earlier ceasefire coverage"
        reverse_label = "Subsequent reporting"
    elif shared_geos and len(shared_toks) >= 2 and src_state != dst_state:
        relation = "added_consequence"
        forward_label = "Earlier development"
        reverse_label = "Later development"
    else:
        relation = "related_background"
        forward_label = "Related background"
        reverse_label = "Related follow-up"

    basis = (
        f"score={specific_score:.2f} toks={sorted(shared_toks)[:6]} "
        f"ents={sorted(shared_ents)[:4]} geos={sorted(shared_geos)} "
        f"states={dst_state}->{src_state}"
    )
    return {
        **base,
        "relation": relation,
        "decision": "accepted",
        "rejection_reason": None,
        "forward_label": forward_label,
        "reverse_label": reverse_label,
        "score": round(specific_score, 3),
        "basis": basis,
    }


def retrieve_for_stories(
    data_dir: Path,
    stories: list[dict],
    *,
    cutoff_at: datetime | str,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    max_candidates: int = MAX_CANDIDATES_PER_STORY,
    max_accepted: int = 2,
    exclude_edition_key: str | None = None,
    is_live_target: Callable[[str], bool] | None = None,
) -> dict[int, dict]:
    """Batch-retrieve verified prior context for selected stories with zero lookahead.

    Opens ``story_memory.db`` read-only, freezes at ``cutoff_at``, collapses
    syndicated copies, scores bounded candidates, and returns per-story
    ``{accepted: [...], rejected: [...], candidate_count: int}``.
    """
    p = db_path(data_dir)
    if not p.exists() or not stories:
        return {s["n"]: {"accepted": [], "rejected": [], "candidate_count": 0} for s in stories if "n" in s}

    cutoff_dt = parse_utc(cutoff_at) or datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff_str = fmt_utc_stamp(cutoff_dt) or utc_now_iso()
    floor_str = fmt_utc_stamp(cutoff_dt - timedelta(days=lookback_days)) or ""

    con = connect(data_dir, read_only=True)
    try:
        sql = """
            SELECT
                ev.evidence_id, ev.edition_key, ev.cluster_id, ev.canonical_url,
                ev.source_family, ev.headline, ev.rep_member, ev.published_at,
                ev.first_observed_at, ev.edition_at, ev.supporting_span,
                ev.member_urls_json,
                ed.product, ed.canonical_view, ed.cutoff_at, ed.generated_at,
                pc.status, pc.excerpt, pc.state_label, pc.event_time
            FROM evidence ev
            JOIN editions ed ON ed.edition_key = ev.edition_key
            LEFT JOIN published_claims pc
                ON pc.edition_key = ev.edition_key
               AND (
                    (ev.cluster_id IS NOT NULL AND pc.cluster_id = ev.cluster_id)
                    OR (ev.canonical_url != '' AND pc.source_ref = ev.canonical_url)
               )
            WHERE ed.cutoff_at < ?
              AND ed.generated_at < ?
              AND ed.generated_at >= ?
              AND COALESCE(pc.status, 'selected') IN ('cited', 'selected')
            ORDER BY ed.generated_at DESC
            LIMIT 1200
        """
        rows = con.execute(sql, (cutoff_str, cutoff_str, floor_str)).fetchall()
    except sqlite3.Error:
        return {s["n"]: {"accepted": [], "rejected": [], "candidate_count": 0} for s in stories if "n" in s}
    finally:
        con.close()

    records: list[dict] = []
    for r in rows:
        if exclude_edition_key and r["edition_key"] == exclude_edition_key:
            continue
        try:
            murls = json.loads(r["member_urls_json"] or "[]")
        except Exception:
            murls = []
        records.append({
            "evidence_id": r["evidence_id"],
            "edition_key": r["edition_key"],
            "cluster_id": r["cluster_id"],
            "canonical_url": r["canonical_url"] or "",
            "source_family": r["source_family"] or "unknown",
            "headline": r["headline"] or "",
            "rep_member": r["rep_member"] or "",
            "published_at": r["published_at"],
            "first_observed_at": r["first_observed_at"],
            "edition_at": r["edition_at"],
            "cutoff_at": r["cutoff_at"],
            "supporting_span": r["supporting_span"] or "",
            "member_urls": murls,
            "product": r["product"],
            "canonical_view": r["canonical_view"],
            "status": r["status"] or "selected",
            "excerpt": r["excerpt"] or "",
            "state_label": r["state_label"] or "reported",
            "event_time": r["event_time"],
        })

    families = _collapse_syndicated(records)
    # Precompute tokens/entities once per family for fast bounded batch retrieval
    for f in families:
        fblob = f"{_strip_outlet_chrome(f['headline'])} {f['excerpt']}".strip()
        f["_toks"] = _content_tokens(fblob)
        f["_ents"] = _extract_entities(fblob)
        f["_ids"] = _extract_identifiers(fblob)
        f["_urls"] = set(f["member_urls"]) | ({f["canonical_url"]} if f["canonical_url"] else set())

    results: dict[int, dict] = {}
    for story in stories:
        n = story.get("n")
        if n is None:
            continue
        stext = f"{_strip_outlet_chrome(story.get('title') or '')} {story.get('description') or ''}".strip()
        stoks = _content_tokens(stext)
        sents = _extract_entities(stext)
        sids = _extract_identifiers(stext)
        surls = {canonicalize_url(story.get("link") or story.get("url"))}
        for m in story.get("latest_coverage") or []:
            if isinstance(m, dict):
                cu = canonicalize_url(m.get("url"))
                if cu:
                    surls.add(cu)
        surls.discard("")

        # Fast candidate pre-filter: prioritize verified distinct target clusters so
        # unclustered singletons and self-links never crowd out real prior events.
        src_cid = validate_cluster_id(story.get("cluster_id")) or validate_cluster_id(story.get("event_url"))
        scored_fams: list[tuple[int, float, dict]] = []
        for f in families:
            url_hit = bool(surls & f["_urls"])
            id_hit = len(sids & f["_ids"])
            ent_hit = len(sents & f["_ents"])
            tok_hit = len(stoks & f["_toks"])
            if not (url_hit or id_hit or ent_hit or tok_hit):
                continue
            dst_cid = validate_cluster_id(f.get("cluster_id"))
            is_distinct_cluster = 1 if (dst_cid and dst_cid != src_cid) else 0
            rough = (2.0 if url_hit else 0.0) + 1.2 * id_hit + 0.8 * ent_hit + 0.4 * tok_hit
            scored_fams.append((is_distinct_cluster, rough, f))

        scored_fams.sort(
            key=lambda item: (-item[0], -item[1], item[2].get("edition_at") or ""),
            reverse=False,
        )
        shortlist = [f for _, _, f in scored_fams[:max_candidates]]

        accepted: list[dict] = []
        rejected: list[dict] = []
        seen_dst: set[str] = set()
        for fam in shortlist:
            verdict = classify_prior_candidate(
                story, fam, ref_now=cutoff_dt, is_live_target=is_live_target
            )
            dst_cid = verdict.get("dst_cluster_id")
            if verdict["decision"] == "accepted":
                if dst_cid in seen_dst:
                    continue
                seen_dst.add(dst_cid)
                accepted.append(verdict)
            else:
                rejected.append(verdict)

        accepted.sort(key=lambda v: (-v["score"], v.get("dst_date") or ""), reverse=False)
        results[n] = {
            "accepted": accepted[:max_accepted],
            "rejected": rejected,
            "candidate_count": len(shortlist),
        }
    return results


def persist_connections(
    data_dir: Path,
    verdicts: list[dict],
    *,
    src_title_by_cid: dict[str, str] | None = None,
    src_date_by_cid: dict[str, str] | None = None,
    reference_version: str,
    verifier_version: str = VERIFIER_VERSION_DET,
) -> int:
    """Persist verified accepted & rejected connections cleanly (no self-links/duplicates)."""
    if not verdicts:
        return 0
    con = connect(data_dir)
    now_str = utc_now_iso()
    written = 0
    try:
        create(con)
        rows = []
        for v in verdicts:
            src_cid = validate_cluster_id(v.get("src_cluster_id"))
            dst_cid = validate_cluster_id(v.get("dst_cluster_id"))
            if not src_cid or not dst_cid or src_cid == dst_cid:
                continue
            cid_hash = hashlib.sha256(
                f"{src_cid}|{dst_cid}|{v['relation']}|{verifier_version}".encode("utf-8")
            ).hexdigest()[:20]
            conn_id = "cn_" + cid_hash
            rows.append((
                conn_id, src_cid, dst_cid, v["relation"],
                v.get("direction") or "prior_to_current",
                v.get("forward_label") or "Related background",
                v.get("reverse_label") or "Related follow-up",
                _sanitize_anchor_title(v.get("dst_title") or ""),
                v.get("dst_date"),
                _sanitize_anchor_title((src_title_by_cid or {}).get(src_cid) or ""),
                (src_date_by_cid or {}).get(src_cid),
                json.dumps(v.get("supporting_evidence_ids") or [], ensure_ascii=True),
                v.get("basis") or "",
                verifier_version,
                v["decision"],
                v.get("rejection_reason"),
                now_str,
                reference_version,
            ))
        if rows:
            with con:
                con.executemany(
                    """
                    INSERT OR REPLACE INTO connections (
                        connection_id, src_cluster_id, dst_cluster_id, relation,
                        direction, forward_label, reverse_label, dst_title, dst_date,
                        src_title, src_date, supporting_evidence_ids_json, basis,
                        verifier_version, decision, rejection_reason, built_at,
                        reference_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            written = len(rows)
    finally:
        con.close()
    return written


def save_context_sidecar(
    data_dir: Path,
    *,
    edition_digest: str,
    canonical_view: str,
    mode: str,
    generated_at: str,
    cutoff_at: str,
    baseline_briefing: str,
    enriched_briefing: str | None,
    links: list[dict],
    diagnostics: dict,
) -> None:
    """Persist shadow or on-mode enrichment sidecar keyed strictly by edition_digest."""
    con = connect(data_dir)
    try:
        create(con)
        with con:
            con.execute(
                """
                INSERT OR REPLACE INTO story_context_sidecar (
                    edition_digest, canonical_view, mode, generated_at, cutoff_at,
                    baseline_briefing, enriched_briefing, links_json, diagnostics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    edition_digest,
                    normalize_view(canonical_view),
                    mode,
                    generated_at,
                    cutoff_at,
                    baseline_briefing,
                    enriched_briefing,
                    json.dumps(links, ensure_ascii=False),
                    json.dumps(diagnostics, ensure_ascii=False),
                ),
            )
    finally:
        con.close()


def load_context_sidecar(data_dir: Path, edition_digest: str) -> dict | None:
    """Read-only lookup of validated enrichment matching an exact edition_digest."""
    p = db_path(data_dir)
    if not p.exists() or not edition_digest:
        return None
    con = None
    try:
        con = connect(data_dir, read_only=True)
        row = con.execute(
            """
            SELECT edition_digest, canonical_view, mode, generated_at, cutoff_at,
                   baseline_briefing, enriched_briefing, links_json, diagnostics_json
            FROM story_context_sidecar
            WHERE edition_digest = ?
            """,
            (edition_digest,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["links"] = json.loads(d.pop("links_json") or "[]")
        d["diagnostics"] = json.loads(d.pop("diagnostics_json") or "{}")
        return d
    except Exception:
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    repo = Path(__file__).resolve().parent.parent
    for p in (str(repo), str(repo / "dashboard")):
        if p not in sys.path:
            sys.path.insert(0, p)

    parser = argparse.ArgumentParser(description="Sync publication history & run story-context replay")
    parser.add_argument("--data-dir", required=True, help="Target data directory containing users.db")
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKBACK_DAYS, help="Lookback days to index")
    parser.add_argument("--enrich-views", default="", help="Comma-separated views to enrich from latest Now cache")
    parser.add_argument("--mode", default="shadow", choices=("shadow", "on"), help="Sidecar mode for enrichment")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir)
    sync_res = sync_from_users_db(data_dir, days=args.days)
    out = {"sync": sync_res, "enriched": []}

    views = [v.strip() for v in args.enrich_views.split(",") if v.strip()]
    if views:
        import duckdb
        import story_context as sc

        duck_path = data_dir / "gdelt.duckdb"
        dcon = None
        live_checker = None
        if duck_path.exists():
            try:
                dcon = duckdb.connect(str(duck_path), read_only=True)
                spill = data_dir / "duckdb_tmp"
                spill.mkdir(parents=True, exist_ok=True)
                dcon.execute(f"SET temp_directory='{spill.as_posix()}'")
                # Snapshot all cluster IDs once so DuckDB closes immediately
                live_ids = {r[0] for r in dcon.execute("SELECT cluster_id FROM clusters").fetchall()}
                live_checker = lambda cid, _ids=live_ids: validate_cluster_id(cid) in _ids
            finally:
                if dcon is not None:
                    dcon.close()

        ucon = sqlite3.connect(f"file:{(data_dir / 'users.db').resolve()}?mode=ro", uri=True, timeout=5.0)
        ucon.row_factory = sqlite3.Row
        try:
            for v in views:
                cview = normalize_view(v)
                ckey = "now:_all" if cview == "global" else f"now:{cview}"
                row = ucon.execute(
                    "SELECT briefing, sources_json, generated_at, meta_json FROM briefing_cache WHERE cache_key = ?",
                    (ckey,),
                ).fetchone()
                if not row:
                    out["enriched"].append({"view": cview, "status": "no_cached_now"})
                    continue
                sources = json.loads(row["sources_json"] or "[]")
                meta = json.loads(row["meta_json"] or "{}")
                selected = [s for s in sources if isinstance(s, dict) and s.get("chosen")]
                cutoff = meta.get("candidate_observed_at") or row["generated_at"]
                res = sc.enrich_now_edition(
                    data_dir,
                    view_id="" if cview == "global" else cview,
                    baseline_briefing=row["briefing"] or "",
                    selected=selected,
                    generated_at=row["generated_at"],
                    cutoff_at=cutoff,
                    mode=args.mode,
                    is_live_target=live_checker,
                    use_llm_rewrite=False,
                )
                out["enriched"].append({
                    "view": cview,
                    "edition_digest": res["edition_digest"],
                    "diagnostics": res["diagnostics"],
                    "links": res["links"],
                })
        finally:
            ucon.close()

    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

