"""API key auth, tier definitions, and quota metering for /v1/sec/* (#108).

Stored in its own SQLite database (data/sec_api_accounts.db) so data/sec.db
remains 100% read-only for the dashboard and API server.

CLI usage:
    python -m dashboard.sec_api_auth mint --email dev@example.com --tier free
    python -m dashboard.sec_api_auth list
    python -m dashboard.sec_api_auth revoke <key_id>
"""
from __future__ import annotations

import argparse
import hashlib
import secrets
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

try:
    from _paths import DATA_DIR
except ImportError:
    from dashboard._paths import DATA_DIR

ACCOUNTS_DB = DATA_DIR / "sec_api_accounts.db"
_INITIALIZED_DBS: set[str] = set()
_INIT_LOCK = threading.Lock()

CORE_METRICS = (
    "revenue", "cost_of_revenue", "gross_profit", "operating_income",
    "net_income", "eps_basic", "eps_diluted", "total_assets",
    "total_liabilities", "current_assets", "current_liabilities",
    "stockholders_equity", "long_term_debt", "short_term_debt", "cash",
    "operating_cash_flow", "shares_outstanding", "r_and_d_expense",
    "sga_expense", "interest_expense",
)

TIERS: dict[str, dict] = {
    "free": {
        "daily_limit": 250,
        "rpm_limit": 10,
        "max_periods": 8,
        "max_per_page": 50,
        "allow_provenance": False,
        "allow_pit": False,
        "allow_ttm": False,
        "allow_restatements": False,
        "allow_signals": False,
        "all_metrics": False,
    },
    "dev": {
        "daily_limit": 5_000,
        "rpm_limit": 60,
        "max_periods": 60,
        "max_per_page": 100,
        "allow_provenance": True,
        "allow_pit": False,
        "allow_ttm": True,
        "allow_restatements": False,
        "allow_signals": True,
        "all_metrics": True,
    },
    "pro": {
        "daily_limit": 50_000,
        "rpm_limit": 300,
        "max_periods": 60,
        "max_per_page": 200,
        "allow_provenance": True,
        "allow_pit": True,
        "allow_ttm": True,
        "allow_restatements": True,
        "allow_signals": True,
        "all_metrics": True,
    },
}

_RPM_LOCK = threading.Lock()
_RPM_WINDOWS: dict[str, deque[float]] = {}


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = Path(db_path or ACCOUNTS_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def init_accounts_db(db_path: Path | None = None) -> None:
    resolved = str(Path(db_path or ACCOUNTS_DB).resolve())
    with _INIT_LOCK:
        if resolved in _INITIALIZED_DBS and Path(resolved).exists():
            return
    con = _connect(db_path)
    try:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS api_keys (
                key_id       TEXT PRIMARY KEY,
                key_hash     TEXT UNIQUE NOT NULL,
                owner_email  TEXT NOT NULL,
                tier         TEXT NOT NULL,
                daily_limit  INTEGER NOT NULL,
                rpm_limit    INTEGER NOT NULL,
                created_at   TEXT NOT NULL,
                revoked_at   TEXT
            );
            CREATE TABLE IF NOT EXISTS api_usage_daily (
                key_id       TEXT NOT NULL,
                day_utc      TEXT NOT NULL,
                requests     INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (key_id, day_utc)
            );
            CREATE TABLE IF NOT EXISTS webhooks (
                webhook_id   TEXT PRIMARY KEY,
                key_id       TEXT NOT NULL,
                target_url   TEXT NOT NULL,
                secret_hash  TEXT NOT NULL,
                ciks_json    TEXT,
                forms_json   TEXT NOT NULL,
                active       INTEGER NOT NULL DEFAULT 1,
                created_at   TEXT NOT NULL
            );
        """)
        con.commit()
    finally:
        con.close()
    with _INIT_LOCK:
        _INITIALIZED_DBS.add(resolved)


def mint_key(owner_email: str, tier: str = "free", *, db_path: Path | None = None) -> tuple[str, dict]:
    """Create a new API key. Plaintext token is returned once; only SHA-256 is stored."""
    if tier not in TIERS:
        raise ValueError(f"Unknown tier: {tier!r}; choose from {sorted(TIERS)}")
    init_accounts_db(db_path)
    spec = TIERS[tier]
    key_id = f"k_{secrets.token_hex(6)}"
    raw_token = f"sec_{tier}_{secrets.token_hex(16)}"
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    con = _connect(db_path)
    try:
        con.execute(
            "INSERT INTO api_keys (key_id, key_hash, owner_email, tier, daily_limit, rpm_limit, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key_id, _hash_key(raw_token), owner_email.strip(), tier,
             spec["daily_limit"], spec["rpm_limit"], created_at),
        )
        con.commit()
    finally:
        con.close()
    return raw_token, {
        "key_id": key_id,
        "owner_email": owner_email.strip(),
        "tier": tier,
        "daily_limit": spec["daily_limit"],
        "rpm_limit": spec["rpm_limit"],
        "created_at": created_at,
    }


def revoke_key(key_id: str, *, db_path: Path | None = None) -> bool:
    init_accounts_db(db_path)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    con = _connect(db_path)
    try:
        cur = con.execute(
            "UPDATE api_keys SET revoked_at = ? WHERE key_id = ? AND revoked_at IS NULL",
            (now, key_id),
        )
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def list_keys(*, db_path: Path | None = None) -> list[dict]:
    init_accounts_db(db_path)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    con = _connect(db_path)
    try:
        rows = con.execute(
            """
            SELECT k.key_id, k.owner_email, k.tier, k.daily_limit, k.rpm_limit,
                   k.created_at, k.revoked_at, COALESCE(u.requests, 0) AS today_requests
            FROM api_keys k
            LEFT JOIN api_usage_daily u ON u.key_id = k.key_id AND u.day_utc = ?
            ORDER BY k.created_at DESC
            """,
            (today,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def reset_rpm_windows() -> None:
    with _RPM_LOCK:
        _RPM_WINDOWS.clear()


def authenticate_and_meter(raw_key: str | None, *, db_path: Path | None = None) -> tuple[dict, dict]:
    """Validate API key, enforce RPM + daily quotas, and return (account, rate_headers)."""
    token = (raw_key or "").strip()
    if not token:
        raise AuthError(
            401, "missing_api_key",
            "Provide an API key via 'Authorization: Bearer <key>' or 'X-API-Key: <key>'.",
        )
    init_accounts_db(db_path)
    key_hash = _hash_key(token)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    con = _connect(db_path)
    try:
        row = con.execute(
            "SELECT key_id, owner_email, tier, daily_limit, rpm_limit, revoked_at "
            "FROM api_keys WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        if not row or row["revoked_at"] is not None:
            raise AuthError(401, "invalid_api_key", "API key is invalid or revoked.")
        acct = dict(row)
        acct["policy"] = TIERS.get(acct["tier"], TIERS["free"])

        # Per-minute sliding window check (in-memory)
        now_m = time.monotonic()
        with _RPM_LOCK:
            win = _RPM_WINDOWS.setdefault(acct["key_id"], deque())
            while win and now_m - win[0] >= 60.0:
                win.popleft()
            if len(win) >= acct["rpm_limit"]:
                retry = max(1, int(60 - (now_m - win[0])))
                raise AuthError(
                    429, "rate_limit_exceeded",
                    f"Per-minute rate limit ({acct['rpm_limit']} req/min) exceeded for tier '{acct['tier']}'.",
                    headers={"Retry-After": str(retry), "X-RateLimit-Tier": acct["tier"]},
                )
            win.append(now_m)

        # Atomic daily quota increment
        con.execute(
            "INSERT INTO api_usage_daily (key_id, day_utc, requests) VALUES (?, ?, 1) "
            "ON CONFLICT(key_id, day_utc) DO UPDATE SET requests = requests + 1",
            (acct["key_id"], today),
        )
        used = con.execute(
            "SELECT requests FROM api_usage_daily WHERE key_id = ? AND day_utc = ?",
            (acct["key_id"], today),
        ).fetchone()[0]
        if used > acct["daily_limit"]:
            con.execute(
                "UPDATE api_usage_daily SET requests = requests - 1 WHERE key_id = ? AND day_utc = ?",
                (acct["key_id"], today),
            )
            con.commit()
            with _RPM_LOCK:
                win = _RPM_WINDOWS.get(acct["key_id"])
                if win:
                    win.pop()
            raise AuthError(
                429, "daily_quota_exceeded",
                f"Daily quota ({acct['daily_limit']} req/day) exceeded for tier '{acct['tier']}'.",
                headers={
                    "X-RateLimit-Limit": str(acct["daily_limit"]),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Tier": acct["tier"],
                },
            )
        con.commit()
    finally:
        con.close()

    headers = {
        "X-RateLimit-Limit": str(acct["daily_limit"]),
        "X-RateLimit-Remaining": str(max(0, acct["daily_limit"] - used)),
        "X-RateLimit-Tier": acct["tier"],
    }
    return acct, headers


def _cli() -> int:
    ap = argparse.ArgumentParser(description="Manage /v1/sec API keys")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_mint = sub.add_parser("mint", help="Mint a new API key")
    p_mint.add_argument("--email", required=True)
    p_mint.add_argument("--tier", choices=sorted(TIERS), default="free")
    sub.add_parser("list", help="List API keys and today's usage")
    p_rev = sub.add_parser("revoke", help="Revoke an API key by key_id")
    p_rev.add_argument("key_id")
    args = ap.parse_args()
    if args.cmd == "mint":
        token, info = mint_key(args.email, args.tier)
        print(f"key_id={info['key_id']} tier={info['tier']} daily_limit={info['daily_limit']}")
        print(f"token={token}")
        return 0
    if args.cmd == "list":
        for row in list_keys():
            status = "REVOKED" if row["revoked_at"] else "ACTIVE"
            print(f"{row['key_id']}  {status:7s}  {row['tier']:4s}  {row['today_requests']}/{row['daily_limit']}  {row['owner_email']}")
        return 0
    if args.cmd == "revoke":
        ok = revoke_key(args.key_id)
        print("revoked" if ok else "not_found")
        return 0 if ok else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
