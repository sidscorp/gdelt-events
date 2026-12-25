# Official Public Feeds Sidecar (`data/public_feeds.db`)

Backend-only ingestion of free, zero-auth official primary-source feeds into an
isolated SQLite WAL database (`data/public_feeds.db`). Follows the same sidecar
pattern as `data/sec.db`: zero DuckDB lock contention, zero LLM calls, and zero
impact on `GDELT-Ingest` if an upstream API changes or stalls.

**Current status (2026-12-25):** Ingesting automatically every 2 hours on
`rainbow-boi` via `GDELT-PublicFeeds` (`scripts/register_public_feeds_task.ps1`).
Not yet wired to the dashboard frontend, briefings, or Bluesky — kept backend-only
while designing cross-story / entity / thread linking.

---

## Sources

| `source` | `source_label` | Endpoint | Scope / Filter | Mapped `topic_id`s |
|---|---|---|---|---|
| `cisa_kev` | `CISA KEV` | `cisa.gov/.../known_exploited_vulnerabilities.json` | Full catalog on `--backfill`; 30d window on incremental. Escalates `knownRansomwareCampaignUse == "Known"` to `severity = "critical"`. | `oss-vulnerabilities`, `cyber-attacks` |
| `federal_register` | `Federal Register` | `federalregister.gov/api/v1/documents.json` | 9 agencies (BIS, USTR, FDA, CDC, NIH, CMS, VA, FTC, DOE). Keeps all `Rule`, `Proposed Rule`, `Presidential Document`, and substantive `Notice`; filters PRA/meeting/Sunshine boilerplate notices. | Per-agency (`FED_REG_AGENCY_TOPICS` in `pipeline/public_feeds_ingest.py`) |
| `who_don` | `WHO DON` | `who.int/api/news/diseaseoutbreaknews` | OData JSON ordered by `PublicationDate desc` (100 backfill / 30 incremental). | `public-health` |
| `ghsa` | `GitHub Advisories` | `api.github.com/advisories` | Reviewed `critical` + `high` advisories only; skips withdrawn; strips markdown headings; extracts `ecosystem/package`, `cvss_score`, `epss_percentage`, `patched_versions`. | `oss-vulnerabilities`, `cyber-attacks` |
| `cdc_han` | `CDC HAN` | `cdc.gov/han/site.html` + `/han/php/notices/hanXXXXX.html` | Parses index once; fetches individual HTML pages only for unseen IDs + top 3 recent notices; extracts summary from `<main>` (ignoring `.gov` banner). | `public-health` |

---

## Schema (`pipeline/public_feeds_schema.py`)

- **`feed_items`** — `PRIMARY KEY (source, external_id)`. Upsert-only; preserves
  `first_seen_at` across re-syncs so consumers can distinguish newly discovered
  notices from updates.
  - Core columns: `title`, `summary`, `url` (validated `https://`), `published_at`,
    `updated_at`, `first_seen_at`, `last_seen_at`, `source_label`, `item_type`,
    `severity`, `agency_or_vendor`, `cve_id`, `topics_json`, `raw_json`.
  - Indexes: `(published_at DESC, source)`, `(source, published_at DESC)`,
    partial index on `cve_id WHERE cve_id IS NOT NULL`, and `(first_seen_at DESC)`.
- **`feed_item_topics`** — normalized `(source, external_id, topic_id, published_at)`
  join table indexed on `(topic_id, published_at DESC)` for fast topic queries.
- **`source_state`** — per-source `last_ok_at`, `last_attempt_at`, `last_status`,
  `last_error`, `consecutive_failures`, `cursor_json`.
- **`ingest_log`** — append-only per-source run log (`fetched`, `inserted`,
  `updated`, `elapsed_s`, `error`, `note`).

---

## Operations

```powershell
# Health and row counts (read-only)
.\.venv\Scripts\python.exe pipeline\public_feeds_ingest.py --status

# Incremental refresh (what GDELT-PublicFeeds runs every 2h)
.\.venv\Scripts\python.exe pipeline\public_feeds_ingest.py --source all --days-back 7

# One-off broader backfill
.\.venv\Scripts\python.exe pipeline\public_feeds_ingest.py --backfill

# Single source dry-run without writing
.\.venv\Scripts\python.exe pipeline\public_feeds_ingest.py --source federal_register --dry-run
```

---

## Wiring notes for future integration

1. **Always open read-only from the dashboard:** use `public_feeds_schema.connect(DATA_DIR, read_only=True)` — never open DuckDB and SQLite write handles across slow calls.
2. **Exact join keys already built in:**
   - **`cve_id`** joins `cisa_kev` ↔ `ghsa` ↔ GDELT `gal` headlines/descriptions (e.g., enriches bare CVE mentions with official vendor, product, patched version, EPSS, and active-exploitation status).
   - **`topic_id`** in `feed_item_topics` matches `dashboard/views.py::VIEWS` IDs verbatim (asserted in `tests/test_public_feeds.py`).
   - **`first_seen_at`** vs **`published_at`** separates newly published primary records from historical backfills when building "what changed" timelines or story threads.
3. **Future knowledge-graph / cross-story linking:** keep `feed_items` immutable as the raw primary-record store and build derived links (edges between primary records, GDELT clusters, SEC filings, and ongoing briefing threads) in a separate derived table/layer, following the `sec_ingest` → `sec_derive` separation.
