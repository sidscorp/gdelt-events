"""Refresh the two briefing products through authenticated local POSTs.

Public requests only read cached briefings. This worker loads its authorization
from GDELT_BRIEFING_WORKER_TOKEN or data/.briefing_worker_token (host-local).

Since the 2026-11-25 redesign there are exactly two products and no
window-based combinations:

  * **Now** — one per view, every 3h for priority views and 6h for the rest. Its
    question is "what has changed since the previous successful Now briefing
    for this view?". The server owns the freshness decision (prewarm=1).
  * **Daily Recap** — one canonical recap per view per completed UTC day. The
    target date is the most recent day whose 23:59:59 UTC boundary is at least
    DAILY_LAG_S in the past, so ingestion lag is absorbed. The server's
    daily_recap_state row makes a repeat run a read, never a second model call.

3h, 6h, 24h, 72h, 168h and 720h windows are retired. Their old cache rows
and history remain readable through GET /api/briefing.

Combos are warmed on a small bounded thread pool - one worker per generation
slot the dashboard will actually grant (see regen_cap). Each combo's outcome
comes from the attempt state the worker response already carries, so a busy
slot is reported as a skip-and-retry rather than as a failure.

Use --plan for a read-only cache inventory without HTTP or model calls.
"""

import argparse
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

# Products. A window briefing is 'window' (legacy, read-only), so these names
# are also the values stored in briefing_cache.product / briefing_history.product.
PRODUCT_NOW = "now"
PRODUCT_DAILY = "daily"
PRODUCT_RADAR = "radar"

# Under the Radar views (all curated views, sourced from dashboard/views.py).
# Refreshed on the 6h cadence (4 runs/day x 20 views ≈ $0.016/day on Venice Private).
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
_DASH_DIR = str(Path(__file__).resolve().parent.parent / "dashboard")
for _p in (_REPO_ROOT, _DASH_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)
from views import UNDER_THE_RADAR_VIEWS as RADAR_VIEWS  # noqa: E402
RADAR_CADENCE_HOURS = 6
RADAR_FRESH_S = RADAR_CADENCE_HOURS * 3600

# The GDELT-BriefingPrewarm trigger repeats every this many hours (8 runs/day).
# The trigger is anchored to a LOCAL clock time, so every hourly rule in this
# module is local too — a DST change moves the UTC hour of a run and must not
# silently stop a product from ever being warmed.
CADENCE_HOURS = 3
# Every curated view used to be prewarmed on the full cadence. The evidence-first
# pipeline costs three model calls per briefing instead of one (~$0.003), so 20
# views x 8 runs/day would be ~$14/month against the fleet's $30/month ceiling.
# Priority views keep the 3h cadence; a topical feed refreshing every 6h is the
# honest alternative to quietly running the fleet over budget.
PRIORITY_VIEWS = ("", "us", "geopolitics-conflict", "ai-general")
SECONDARY_CADENCE_HOURS = 6
BRIEFING_FRESH_S = 3 * 3600
NOW_FRESH_S = CADENCE_HOURS * 3600          # one Now per cadence slot
# Internal candidate pool for Now. This is NOT a user-facing time window: it is
# how far back the server looks for coverage activity so an older story that
# genuinely developed can be found. Never render this as "last 72 hours".
NOW_LOOKBACK_H = 72
# A completed UTC day is recap-eligible once this much ingestion lag has passed
# after 23:59:59 UTC. GDELT's crawl trails real time by ~1-2 hours.
DAILY_LAG_S = 90 * 60

# Legacy window TTLs: only used when serving an already-cached window briefing
# through GET /api/briefing. No worker generates these any more.
FRESH_BY_HOURS = {
    3: 3 * 3600,
    6: 12 * 3600,
    24: 9 * 3600,
    72: 12 * 3600,
    168: 24 * 3600,
    720: 24 * 3600,
}


def cadence_hours(view) -> int:
    """Hours between scheduled refreshes for one view's Now briefing."""
    return CADENCE_HOURS if (view or "") in PRIORITY_VIEWS else SECONDARY_CADENCE_HOURS


def now_ttl_s(view) -> int:
    """Seconds this view's Now briefing counts as fresh."""
    return cadence_hours(view) * 3600


def slot_runs(view, at=None) -> bool:
    """Whether this view is scheduled on the cadence slot containing ``at``.

    Secondary views run on every second slot. Parity is computed on the UTC slot
    grid so the scheduler and the reader's countdown agree; it only shifts which
    of the two alternating slots a view lands on, never its frequency.
    """
    if cadence_hours(view) <= CADENCE_HOURS:
        return True
    at = at or datetime.utcnow()
    slot = at.replace(minute=0, second=0, microsecond=0)
    slot -= timedelta(hours=slot.hour % CADENCE_HOURS)
    index = int(slot.replace(tzinfo=timezone.utc).timestamp()) // (CADENCE_HOURS * 3600)
    return index % 2 == 0


def next_eligible_at(view, generated_at=None, after=None):
    """First strictly future slot for this Now tier, as naive UTC.

    Each tier's TTL equals its interval. Even a cache generated just now
    expires by the slot after this one, so generated_at cannot defer it.
    """
    slot = next_run_at(CADENCE_HOURS, after)
    if not slot_runs(view, slot):
        slot += timedelta(hours=CADENCE_HOURS)
    return slot


def radar_slot_runs(at=None) -> bool:
    """Whether Under the Radar editorial refresh runs on the slot containing ``at``.

    Runs on the 6h secondary cadence (every second 3h slot), same parity grid as
    secondary Now views so the schedule stays predictable.
    """
    at = at or datetime.utcnow()
    slot = at.replace(minute=0, second=0, microsecond=0)
    slot -= timedelta(hours=slot.hour % CADENCE_HOURS)
    index = int(slot.replace(tzinfo=timezone.utc).timestamp()) // (CADENCE_HOURS * 3600)
    return index % 2 == 0


def next_radar_eligible_at(after=None):
    """First strictly future 6h slot for Under the Radar, as naive UTC."""
    slot = next_run_at(CADENCE_HOURS, after)
    if not radar_slot_runs(slot):
        slot += timedelta(hours=CADENCE_HOURS)
    return slot


def radar_prewarm_due(generated_at, now=None) -> bool:
    """Whether an Under the Radar editorial cache row must refresh this slot."""
    now = now or datetime.utcnow()
    try:
        generated = datetime.strptime(generated_at, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return True
    next_run = next_radar_eligible_at(now)
    return (next_run - generated).total_seconds() >= RADAR_FRESH_S


def fresh_s(hours) -> int:
    """Seconds a cached legacy window briefing counts as fresh."""
    try:
        h = int(hours)
    except (TypeError, ValueError):
        return BRIEFING_FRESH_S
    if h in FRESH_BY_HOURS:
        return FRESH_BY_HOURS[h]
    return max(3 * 3600, min(24 * 3600, h * 900))



CURATED_VIEWS = (
    "",                        # global / all topics
    "ai-general",               # AI Sector
    "ai-regulation",            # AI Governance & Regulation
    "ai-defense",               # AI & Defense
    "ai-sector-impact",         # AI in Industry
    "semiconductors",           # Semiconductors
    "oss-vulnerabilities",      # Open Source Vulnerabilities
    "cyber-attacks",            # Cybersecurity
    "public-health",            # Public Health
    "medical-devices",          # Medical Devices
    "fda-agency",               # FDA
    "nih-news",                 # NIH
    "cms-news",                 # CMS
    "va-news",                  # VA
    "supply-chain-alerts",      # Supply Chain Alerts
    "geopolitics-conflict",     # Geopolitics & Conflict
    "energy-climate",           # Energy & Climate
    "europe",                   # Regions: Europe
    "asia",                     # Regions: Asia
    "us",                       # Regions: United States
)

DATA_DIR = Path(os.environ.get("GDELT_DATA_DIR") or (Path(__file__).resolve().parent.parent / "data"))
VERSION_FILE = DATA_DIR / "data_version.txt"
LAST_PREWARM_FILE = DATA_DIR / ".last_prewarm_version"
STAGGER_S = 0.5

# 420s: measured generations on 2026-11-23 took 238-276s end to end (two model calls, 180s
# budget each). Waiting less than the server needs records failed:timeout for a briefing
# that actually updated, which the freshness label then shows as a failure. The task limit
# is PT72H, so waiting costs only wall time; IgnoreNew prevents overlapping runs.
CLIENT_TIMEOUT_S = 420

# Fallback when the server's REGEN_MAX_CONCURRENT cannot be read. The pool is
# never larger than that cap: a worker beyond it can only be told failed:busy.
DEFAULT_REGEN_CAP = 2

# How long a combo deferred by a full server waits before its single retry. The
# generation it collided with is still running (or was abandoned by an earlier
# run and still holds a slot), so retrying immediately would collide again.
BUSY_RETRY_WAIT_S = 60

# Failure codes that clear on their own within seconds: the generation cap was
# full, or the ingest held the DuckDB write lock while the event query tried to
# open its read-only connection (`failed:db_busy`, which the ingest produces for
# ~30s every 15 min). Left alone they leave a combo stale for another 3h; one
# retry after the queue drains turns them back into normal combos.
RETRYABLE_FAILURES = ("db_busy", "event_query_failed")


def current_version():
    try:
        return VERSION_FILE.read_text().strip()
    except OSError:
        return ""


def last_prewarmed_version():
    try:
        return LAST_PREWARM_FILE.read_text().strip()
    except OSError:
        return ""


def regen_cap(default=DEFAULT_REGEN_CAP):
    """How many generations the dashboard will actually run at once.

    Read from the route module's source literal rather than imported: importing
    ``dashboard.routes.api_briefing`` here would pull in Flask and the article DB
    for one integer, from a script that runs as its own process. Precedence is
    the operator override (tests, A/B measurement), the server's own constant,
    then the documented default.
    """
    override = os.environ.get("GDELT_PREWARM_WORKERS", "").strip()
    if override:
        try:
            return max(1, int(override))
        except ValueError:
            print(f"[{time.strftime('%H:%M:%S')}] ignoring GDELT_PREWARM_WORKERS={override!r}",
                  flush=True)
    src = Path(__file__).resolve().parent.parent / "dashboard" / "routes" / "api_briefing.py"
    try:
        m = re.search(r"^REGEN_MAX_CONCURRENT\s*=\s*(\d+)", src.read_text(encoding="utf-8"), re.M)
        if m:
            return max(1, int(m.group(1)))
    except OSError:
        pass
    return default


@dataclass(frozen=True)
class Outcome:
    """One combo's result. ``status`` is ok | skip | busy | fail."""
    key: str
    status: str
    reason: str = ""
    elapsed: float = 0.0
    detail: str = ""


@dataclass
class RunReport:
    """What a run did, one entry per combo (the last attempt for each key)."""
    outcomes: dict = field(default_factory=dict)
    workers: int = 1
    elapsed: float = 0.0
    max_in_flight: int = 0
    retried: int = 0
    attempts: int = 0

    def count(self, status, reason=None):
        return sum(1 for o in self.outcomes.values()
                   if o.status == status and (reason is None or o.reason == reason))


def classify(key, payload, elapsed):
    """Turn one worker response into an Outcome.

    A current server records the attempt (since #71) and echoes it as
    ``last_attempt_outcome``, so the reply says what happened instead of
    prewarm inferring it from ``stale``: a busy slot, a window with too few
    articles and a provider failure all used to look like the same generic
    "scheduled request failed". Older servers carry no such field, so the body
    shape is still a fallback.
    """
    if not isinstance(payload, dict):
        return Outcome(key, "fail", "invalid_response", elapsed)
    attempt = str(payload.get("last_attempt_outcome") or "")
    if attempt == "failed:busy":
        return Outcome(key, "busy", "busy", elapsed,
                       str(payload.get("last_attempt_detail") or "")[:120])
    if attempt.startswith("failed:"):
        return Outcome(key, "fail", attempt.split(":", 1)[1] or "unknown", elapsed,
                       str(payload.get("error") or "")[:120])
    if attempt == "ok" and (payload.get("briefing") or payload.get("mode") == "editorial"):
        return Outcome(key, "ok", "generated", elapsed)
    if attempt == "skipped_fresh" or attempt == "skipped_existing":
        return Outcome(key, "skip", "fresh" if attempt == "skipped_fresh" else "existing",
                       elapsed)
    # Fallback for a server that records nothing (an older process still serving).
    if payload.get("briefing") and not payload.get("error") and not payload.get("stale"):
        cached = bool(payload.get("cached"))
        return Outcome(key, "skip" if cached else "ok",
                       "fresh" if cached else "generated", elapsed)
    return Outcome(key, "fail", "not_refreshed", elapsed,
                   str(payload.get("error") or "")[:120])


def _worker_token():
    token = os.environ.get("GDELT_BRIEFING_WORKER_TOKEN", "").strip()
    if not token:
        token = (DATA_DIR / ".briefing_worker_token").read_text(encoding="utf-8").strip()
    return token


def _post(url, key, timeout):
    """POST one worker request and classify the reply. Never raises."""
    try:
        token = _worker_token()
    except OSError as exc:
        return Outcome(key, "fail", "no_token", 0.0, str(exc)[:120])
    if not token:
        return Outcome(key, "fail", "no_token", 0.0,
                       "scheduled generation token is not configured")

    # Keep this token on the host; never put it in a URL or diagnostic output.
    req = urllib.request.Request(url, data=b"", method="POST",
                                 headers={"X-GDELT-Briefing-Token": token})
    t0 = time.time()
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
        except urllib.error.HTTPError as exc:
            # A 503 is how the route answers when it has no cached briefing to
            # fall back on; the body still names the attempt outcome, so a busy
            # slot or a thin candidate pool stays a specific outcome instead of
            # becoming a generic request failure.
            body = exc.read() or b"{}"
    except (socket.timeout, TimeoutError):
        return Outcome(key, "fail", "timeout", time.time() - t0, f"{timeout:g}s")
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
            return Outcome(key, "fail", "timeout", time.time() - t0, f"{timeout:g}s")
        return Outcome(key, "fail", "network", time.time() - t0, str(reason)[:120])
    except Exception as exc:  # noqa: BLE001 - a run must not die on one combo
        return Outcome(key, "fail", "request_failed", time.time() - t0,
                       f"{type(exc).__name__}: {exc}"[:120])
    elapsed = time.time() - t0
    try:
        payload = json.loads(body)
    except Exception:
        return Outcome(key, "fail", "invalid_response", elapsed)
    return classify(key, payload, elapsed)


def warm_now(view, base_url, timeout=CLIENT_TIMEOUT_S, force=False):
    """Warm one view's Now briefing. ``force`` maps to refresh=1."""
    mode = "refresh" if force else "prewarm"
    params = f"{mode}=1"
    if view:
        params += f"&view={view}"
    return _post(f"{base_url}/api/now?{params}",
                 f"now:{view or 'global'}", timeout)


def warm_radar(view, base_url, timeout=CLIENT_TIMEOUT_S, force=False):
    """Warm one pilot view's editorial Under the Radar cache."""
    mode = "refresh" if force else "prewarm"
    params = f"{mode}=1"
    if view:
        params += f"&view={view}"
    return _post(f"{base_url}/api/radar?{params}",
                 f"radar:{view or 'global'}", timeout)


def warm_daily(view, recap_date, base_url, timeout=CLIENT_TIMEOUT_S):
    """Warm one view's Daily Recap for one completed UTC day.

    A second run for a date that already has a canonical recap is a read (the
    server returns ``skipped_existing``), not another model call. ``force`` is
    deliberately NOT wired to a regenerate path: Daily is canonical, so there is
    no supported way to overwrite it from the schedule.
    """
    params = f"date={recap_date}&prewarm=1"
    if view:
        params += f"&view={view}"
    return _post(f"{base_url}/api/daily?{params}",
                 f"daily:{view or 'global'}:{recap_date}", timeout)


def format_outcome(out):
    """One log line per attempt; the OK/SKIP/FAIL tags are parsed downstream."""
    tag = {"ok": " OK ", "skip": "SKIP", "busy": "BUSY", "fail": "FAIL"}.get(out.status, "????")
    line = f"[{time.strftime('%H:%M:%S')}] {tag} {out.key:30s} {out.elapsed:5.1f}s"
    if out.status == "fail":
        if out.reason == "timeout":
            line += ("  (timeout after " + (out.detail or "the client timeout")
                     + "; the server may still finish this one)")
        else:
            line += f"  (failed:{out.reason})"
    elif out.status == "busy":
        line += "  (server at its generation cap; not refreshed)"
    return line


def run_products(tasks, *, workers=None, stagger=STAGGER_S, busy_retries=1,
                 busy_retry_wait=BUSY_RETRY_WAIT_S, log=print):
    """Run product tasks on a bounded pool and return a RunReport.

    ``tasks`` is a list of ``(key, callable)``. The pool is the size of the
    server's slot cap because that is all the server will grant: extra workers
    would only collect failed:busy. A task told busy is deferred and retried
    once after the queue drains - it is a skip, not a failure, since the
    generation it collided with is still running and the next scheduled run
    would pick it up anyway. The same deferral covers RETRYABLE_FAILURES, which
    also clear on their own within seconds. With the default ``busy_retries=1``,
    a task still failing db_busy after that retry gets one more: no model call
    was made, so it costs nothing to ask again. Global Now does not wait for the
    queue on its first db_busy: the same worker asks again after the short wait,
    once per run, and that replaces one of its two deferred retries.
    """
    cap = regen_cap()
    workers = max(1, min(int(workers), cap)) if workers else cap
    report = RunReport(workers=workers)
    t_start = time.time()
    state = {"in_flight": 0, "max": 0}
    guard = threading.Lock()

    def _task(key, fn):
        if stagger:
            time.sleep(stagger)
        with guard:
            state["in_flight"] += 1
            state["max"] = max(state["max"], state["in_flight"])
        try:
            out = fn()
            if (key == 'now:global' and busy_retries == 1 and out.status == 'fail'
                    and out.reason == 'db_busy'):
                with guard:
                    if state.get('global_fast_retry'):
                        return out
                    state['global_fast_retry'] = True
                log(format_outcome(out))
                if busy_retry_wait:
                    time.sleep(busy_retry_wait)
                return fn()
            return out
        finally:
            with guard:
                state["in_flight"] -= 1

    pending = list(tasks)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="prewarm") as pool:
        tries = 0
        while pending:
            futures = {pool.submit(_task, key, fn): (key, fn) for key, fn in pending}
            deferred = []
            for fut in as_completed(futures):
                key, fn = futures[fut]
                try:
                    out = fut.result()
                except Exception as exc:  # noqa: BLE001 - one worker must not end the run
                    out = Outcome(key, "fail", "worker_error", time.time() - t_start,
                                  f"{type(exc).__name__}: {exc}"[:120])
                log(format_outcome(out))
                report.attempts += 1
                report.outcomes[out.key] = out
                retryable = out.status == "busy" or (out.status == "fail"
                                                     and out.reason in RETRYABLE_FAILURES)
                if key == 'now:global' and state.get('global_fast_retry'):
                    # The fast retry used one of its attempts.
                    retryable = tries == 0 and out.status == "fail" and out.reason == 'db_busy'
                if retryable:
                    deferred.append((key, fn))
            if tries >= busy_retries:
                if tries != 1 or busy_retries != 1:
                    break
                deferred = [(key, fn) for key, fn in deferred if report.outcomes[key].reason == 'db_busy']
            if not deferred:
                break
            tries += 1
            report.retried += len(deferred)
            pending = deferred
            if busy_retry_wait:
                time.sleep(busy_retry_wait)
    if state.get('global_fast_retry'):
        report.attempts += 1
        report.retried += 1
    report.elapsed = time.time() - t_start
    report.max_in_flight = state["max"]
    return report


def _local_utc_offset():
    # Use one DST-aware sample. Subtracting two clock reads can put an
    # exact trigger just before the minute that the reader should see.
    return datetime.now().astimezone().utcoffset() or timedelta()


def next_run_at(hours=None, after=None):
    """The next cadence slot that may refresh a Now briefing, as naive UTC.

    At a trigger boundary the current run is already in progress. Always
    look ahead to the following trigger. next_eligible_at applies view parity.
    ``hours`` is retained for callers of the legacy window planner.

    ``after`` is naive UTC, the convention used by briefing_cache.generated_at.
    """
    tz_offset = _local_utc_offset()
    after_local = (after or datetime.utcnow()) + tz_offset
    slot = after_local.replace(minute=0, second=0, microsecond=0)
    slot -= timedelta(hours=slot.hour % CADENCE_HOURS)
    return slot + timedelta(hours=CADENCE_HOURS) - tz_offset


def daily_target_date(now=None, lag_s=DAILY_LAG_S):
    """The completed UTC date a Daily Recap run should target, as YYYY-MM-DD.

    A day is only eligible once its 23:59:59 UTC boundary plus the ingestion lag
    has passed. The returned date is always already complete, so a recap never
    summarizes the day it is running in.

        2026-11-25 00:30 UTC -> '2026-11-23'   (24th not yet past lag)
        2026-11-25 01:45 UTC -> '2026-11-24'
        2026-11-25 12:00 UTC -> '2026-11-24'
    """
    now = now or datetime.utcnow()
    cutoff = now - timedelta(seconds=lag_s)
    return (cutoff.date() - timedelta(days=1)).isoformat()


def daily_combos(now=None):
    """(view, recap_date) for this run's Daily Recap phase."""
    date = daily_target_date(now)
    return [(view, date) for view in CURATED_VIEWS]


def prewarm_due(generated_at, hours=None, now=None, *, view=None):
    """Whether this run must refresh, including expiry before the next run.

    ``generated_at`` and ``now`` are naive UTC, matching briefing_cache. A
    skipped combo is guaranteed to remain fresh until the next run that can
    warm this view. Now callers supply a view (empty string for global).
    Hours alone select the legacy window rules.
    """
    now = now or datetime.utcnow()
    try:
        generated = datetime.strptime(generated_at, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return True
    if view is None:
        ttl_s = fresh_s(hours)
        next_run = next_run_at(hours, now)
    else:
        ttl_s = now_ttl_s(view)
        next_run = next_eligible_at(view, after=now)
    return (next_run - generated).total_seconds() >= ttl_s


def now_combos():
    """Cache keys for the Now phase; never infer custom pills from traffic."""
    return [{"key": f"now:{view or '_all'}", "view": view} for view in CURATED_VIEWS]


def radar_combos():
    """Cache keys for the Under the Radar pilot phase."""
    return [{"key": f"radar:{view or '_all'}", "view": view} for view in RADAR_VIEWS]


def cache_plan(now=None):
    """Read-only product cache status for --plan and unit tests."""
    import sqlite3
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    now_naive = now.replace(tzinfo=None)
    caches, daily, radar = {}, {}, {}
    try:
        con = sqlite3.connect(f"file:{DATA_DIR / 'users.db'}?mode=ro", uri=True)
        caches = {r[0]: r[1] for r in con.execute(
            "SELECT cache_key, generated_at FROM briefing_cache")}
        try:
            daily = {(r[0], r[1]): r[2] for r in con.execute(
                "SELECT view_id, recap_date, state FROM daily_recap_state")}
        except sqlite3.OperationalError:
            daily = {}
        try:
            radar = {r[0]: r[1] for r in con.execute(
                "SELECT view_id, generated_at FROM radar_cache")}
        except sqlite3.OperationalError:
            radar = {}
        con.close()
    except Exception:
        pass

    def _fresh(generated_at, ttl_s):
        if not generated_at:
            return False
        try:
            age = (now_naive - datetime.strptime(generated_at, "%Y-%m-%d %H:%M:%S")).total_seconds()
        except ValueError:
            return False
        return age < ttl_s

    plan = []
    for row in now_combos():
        generated_at = caches.get(row["key"])
        fresh = _fresh(generated_at, now_ttl_s(row["view"]))
        if not slot_runs(row["view"], now_naive):
            action = "off-slot"
        elif prewarm_due(generated_at, now=now_naive, view=row["view"]):
            action = "generate"
        else:
            action = "skip"
        plan.append({"product": PRODUCT_NOW, "key": row["key"], "view": row["view"],
                     "fresh": fresh, "action": action,
                     "cadence_h": cadence_hours(row["view"]),
                     "generated_at": generated_at})
    for view, date in daily_combos(now_naive):
        state = daily.get((view or "_all", date))
        plan.append({"product": PRODUCT_DAILY,
                     "key": f"daily:{view or '_all'}:{date}", "view": view,
                     "date": date, "state": state,
                     "fresh": state == "ready",
                     "action": "skip" if state == "ready" else "generate"})
    for row in radar_combos():
        generated_at = radar.get(row["view"])
        fresh = _fresh(generated_at, RADAR_FRESH_S)
        if not radar_slot_runs(now_naive):
            action = "off-slot"
        elif radar_prewarm_due(generated_at, now=now_naive):
            action = "generate"
        else:
            action = "skip"
        plan.append({"product": PRODUCT_RADAR, "key": row["key"], "view": row["view"],
                     "fresh": fresh, "action": action,
                     "cadence_h": RADAR_CADENCE_HOURS,
                     "generated_at": generated_at})
    return plan


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8015, help="Dashboard port (default: 8015)")
    parser.add_argument("--generation-port", type=int, default=None,
                        help="Send generation requests to a separate briefing worker on this port")
    parser.add_argument("--force", action="store_true",
                        help="Force Now regeneration even if fresh (never force Daily)")
    parser.add_argument("--workers", type=int, default=None,
                        help="Pool size; clamped to the server's REGEN_MAX_CONCURRENT")
    parser.add_argument("--plan", action="store_true",
                        help="Report cache coverage; make no HTTP calls")
    parser.add_argument("--now-only", action="store_true", help="Skip the Daily Recap phase")
    parser.add_argument("--all-slots", action="store_true",
                        help="Bootstrap: warm every view now, ignoring the tiered slot. "
                             "Use after an outage; the schedule resumes on the next run.")
    parser.add_argument("--daily-only", action="store_true", help="Skip the Now and Radar phases")
    parser.add_argument("--radar-only", action="store_true", help="Run only the Under the Radar phase")
    parser.add_argument("--no-social", action="store_true",
                        help="Skip publishing the Under the Radar Bluesky thread after radar refresh")
    parser.add_argument("--no-timeline", action="store_true",
                        help="Skip generating frozen day-by-day AI event timelines after prewarm")
    args = parser.parse_args()

    if args.generation_port is not None and (
            args.port != 8015 or args.generation_port in (8015, 8016) or not 0 < args.generation_port < 65536):
        parser.error("--generation-port needs --port 8015 and a port of its own, not 8015 or 8016")
    base_url = f"http://localhost:{args.generation_port or args.port}"

    ver = current_version()
    if not ver:
        print(f"[{time.strftime('%H:%M:%S')}] no data version — assuming first run", flush=True)
    plan = cache_plan()
    if args.plan:
        for row in plan:
            print(f"{row['action'].upper():8s} {row['key']}")
        print(f"{len(plan)} product keys: {sum(r['fresh'] for r in plan)} fresh now, "
              f"{sum(r['action'] == 'generate' for r in plan)} due this run")
        return

    cap = regen_cap()
    workers = cap
    if args.workers:
        workers = min(max(1, args.workers), cap)
        if args.workers > cap:
            print(f"[{time.strftime('%H:%M:%S')}] --workers {args.workers} clamped to the server "
                  f"cap {cap} (a larger pool only collects failed:busy)", flush=True)

    tasks = []
    radar_tasks = []
    now_utc = datetime.utcnow()
    if not args.daily_only and not args.radar_only:
        due_views = [row for row in now_combos()
                     if args.all_slots or slot_runs(row["view"], now_utc)]
        skipped_tier = [row["view"] for row in now_combos()
                        if not (args.all_slots or slot_runs(row["view"], now_utc))]
        if skipped_tier:
            print(f"[{time.strftime('%H:%M:%S')}] off-slot for {len(skipped_tier)} secondary "
                  f"view(s): {', '.join(v or 'global' for v in skipped_tier)}", flush=True)
        tasks += [(f"now:{row['view'] or 'global'}",
                   (lambda v=row["view"]: warm_now(v, base_url, force=args.force)))
                  for row in due_views]
    if not args.now_only and not args.radar_only:
        tasks += [(f"daily:{view or 'global'}:{date}",
                   (lambda v=view, d=date: warm_daily(v, d, base_url)))
                  for view, date in daily_combos()]
    if not args.daily_only:
        if args.all_slots or args.radar_only or radar_slot_runs(now_utc):
            radar_tasks = [(f"radar:{row['view'] or 'global'}",
                            (lambda v=row["view"]: warm_radar(v, base_url, force=args.force)))
                           for row in radar_combos()]
        else:
            print(f"[{time.strftime('%H:%M:%S')}] off-slot for {len(RADAR_VIEWS)} "
                  f"Under the Radar view(s)", flush=True)

    total = len(tasks) + len(radar_tasks)
    target = daily_target_date()
    print(f"[{time.strftime('%H:%M:%S')}] refreshing {total} briefing products on port "
          f"{args.port} with {workers} worker{'s' if workers != 1 else ''} "
          f"(Now cadence {CADENCE_HOURS}h; Radar cadence {RADAR_CADENCE_HOURS}h; "
          f"Daily target {target} UTC)"
          + (" (forced Now/Radar regeneration)" if args.force else ""), flush=True)

    report = run_products(tasks, workers=workers) if tasks else RunReport(workers=workers)
    if radar_tasks:
        # Run Radar AFTER Now so freshly updated Main Stories are excluded.
        radar_report = run_products(radar_tasks, workers=workers)
        report.outcomes.update(radar_report.outcomes)
        report.elapsed += radar_report.elapsed
        report.max_in_flight = max(report.max_in_flight, radar_report.max_in_flight)
        report.retried += radar_report.retried
        report.attempts += radar_report.attempts
        # Publish grouped Under the Radar Bluesky thread on prod (:8015) only,
        # non-fatally so a Bluesky hiccup never fails briefing prewarm.
        if not args.no_social and args.port == 8015:
            try:
                from pipeline import radar_social
                rs = radar_social.publish_radar_thread()
                print(f"[{time.strftime('%H:%M:%S')}] radar bluesky: {rs.get('status')} "
                      f"(posted={rs.get('posted', 0)})", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[{time.strftime('%H:%M:%S')}] radar bluesky failed (non-fatal): {exc}",
                      flush=True)
    if not args.no_timeline and not args.daily_only and not args.radar_only:
        try:
            from _paths import DATA_DIR
            from pipeline import event_timeline
            et_res = event_timeline.run_batch(DATA_DIR, limit=20, min_size=5)
            print(
                f"[{time.strftime('%H:%M:%S')}] event timelines: "
                f"updated={et_res.get('updated_clusters', 0)}/{et_res.get('candidates', 0)} "
                f"new_days={et_res.get('new_days_written', 0)}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[{time.strftime('%H:%M:%S')}] event timelines failed (non-fatal): {exc}",
                  flush=True)
    skipped = report.count("skip")
    print(f"[{time.strftime('%H:%M:%S')}] no LLM call: {skipped}/{total}", flush=True)
    if report.retried:
        print(f"[{time.strftime('%H:%M:%S')}] {report.retried} retry attempt(s) after a held or "
              f"failing resource (generation cap, database lock or event query)", flush=True)

    ok_count = report.count("ok")
    busy_count = report.count("busy")
    fail_count = report.count("fail")
    timeout_count = report.count("fail", "timeout")
    print(f"[{time.strftime('%H:%M:%S')}] done: {ok_count} successful, {skipped} skipped, "
          f"{busy_count} busy-skipped, {fail_count} failed ({timeout_count} timeout) "
          f"of {total} products in {report.elapsed:.1f}s "
          f"({workers} workers, max in flight {report.max_in_flight})", flush=True)

    if ver and not fail_count:
        try:
            LAST_PREWARM_FILE.write_text(ver)
        except OSError:
            pass
    return 1 if fail_count else 0


if __name__ == "__main__":
    sys.exit(main())
