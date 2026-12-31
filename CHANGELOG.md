# Changelog

Every change that reaches production gets an entry here **before** it is promoted.

The point of this file is the **Why**. Git already records *what* changed; what it
loses is the reasoning — the symptom that started it, the thing we measured, the
approach we rejected. Six months from now that context is the whole value.

Format for each entry:

```
## YYYY-MM-DD — Short title
**What** — the change, in one or two sentences.
**Why** — the symptom or goal. What was wrong, how it showed up, who noticed.
**How it was verified** — the actual check that was run, with numbers where there are numbers.
**Files** — paths touched.
**Notes** — rejected alternatives, follow-ups, anything that would surprise the next reader.
```

## 2026-12-31 — Financials (/sec-analysis) front-end upheaval: materialized speed, async news, typeahead, cash flow/peers, screener, compare (#109)

**What** — Overhaul `/sec-analysis` UI and query layer atop the `#108` SEC schema:
- **P0 Latency:** Route Landing, Browse, Notable Changes, and Metrics Screener queries through materialized `latest_company_metrics` (with legacy CTE fallback), eliminating N+1 and double window scans; add `/api/sec/news` for non-blocking async news hydration under `GDELT_READER_ROOT` (warm cache hits still SSR inline; cold misses render an accessible `aria-busy="true"` semantic skeleton).
- **P0 Navigation & Layout:** Add FTS5 `/api/sec/suggest` live typeahead combobox and `localStorage` recent-ticker chips; promote the company name to `<h1>` on company views with compact search embedded inside the sticky topbar; add a 30-day filing-activity pulse sparkline on Landing; replace the redundant Overview scorecard with margin waterfall bars and cash-flow/TTM figures.
- **P1 Analytical Depth & Screener:** Surface Operating Cash Flow, CapEx, Free Cash Flow, TTM Revenue/FCF, EBITDA, Cash vs Debt, and bank NII/deposits/loans; add bank/broker/insurer/REIT `ROE`/`ROA` Industry Peer Range SVG bars; link SIC badges into the filtered Screener and show a "Top peers in SIC" strip with one-click Compare links; add `Combined | Quarterly | Annual` period toggle and collapsible `fact_ledger` XBRL provenance disclosure; upgrade Metrics table into a filterable Screener (`filer_class`, `sic`, keyword `q`, presets, and asc/desc `aria-sort` column sorting).
- **P2 Head-to-Head Compare:** Add `/sec-analysis?compare=AAPL,MSFT` side-by-side comparison table and mini trend charts plus `/v1/sec/openapi.json` API links.
**Why** — Live audit measured `1.4–3.8s` TTFB on Landing/Browse/Metrics and cold company views, duplicate KPI repetition in Overview, missing bank peer ranges, and static tables without filtering or typeahead.
**How it was verified** — `tests/test_sec_*.py` (`72 passed`, including `sec_copy_quality` template contract and new end-to-end `#109` coverage) and `node --check dashboard/static/js/sec.js`.
**Files** — dashboard/routes/sec_analysis.py, dashboard/templates/sec_analysis.html, dashboard/static/css/sec.css, dashboard/static/js/sec.js, dashboard/static/sw.js, tests/test_sec_upgrade.py.

## 2026-12-31 — Add SEC Data API v1 (/v1/sec/*), 37-metric + IFRS schema, fact_ledger, and materialized screener (#108)

**What** — Expand the SEC fundamentals pipeline and expose a versioned, read-only JSON API under `/v1/sec/*`:
- **Schema & pipeline (Phase 1):** Expand `pipeline/sec_normalize.py` to 37 standardized metrics (adding `capex`, computed `free_cash_flow`, dividends/buybacks/SBC, working capital, goodwill/intangibles, and bank NII/deposits/loans), add `ifrs-full` fallback chains for 20-F foreign filers, raise retention to `PERIODS_KEPT = 60` (~15y), persist every filed XBRL version in `fact_ledger` for point-in-time (`as_of`) and restatement queries, add derived cash-flow/balance-sheet ratios (`fcf_margin`, `fcf_yoy`, `ebitda`, `net_debt`, `current_ratio`, `debt_to_equity`) plus bank `ROE`/`ROA` `sector_stats`, and materialize `latest_company_metrics` (with 4-quarter TTM rollups) inside `sec_derive.py`'s atomic TEMP-table swap.
- **API & metering (Phase 2):** Add `dashboard/sec_api_auth.py` (SHA-256 API keys, Free/Dev/Pro tier policies, sliding-window RPM + atomic SQLite daily metering in separate `data/sec_api_accounts.db`, plus `mint`/`list`/`revoke` CLI) and `dashboard/routes/api_sec_v1.py` serving 12 endpoints (`/v1/sec/health`, `/openapi.json`, `/companies/search`, `/companies/{id}`, `/financials`, `/ttm`, `/insights`, `/filings`, `/restatements`, `/signals`, `/screener`, `/sectors/{sic}`) with `ETag`/`304`, rate-limit headers, and strict `?mode=ro` reads on `sec.db`.
**Why** — Turn the cleaned EDGAR fundamentals database into a productizable Free/Dev/Pro data API with auditable XBRL provenance and point-in-time restatement history while laying the `latest_company_metrics` foundation for sub-20ms Financials UI landing/screener queries.
**How it was verified** — Full offline pytest suite including 9 new Phase 1 & Phase 2 tests in `tests/test_sec_api_v1.py` covering FCF/IFRS/ledger restatements, legacy DB auto-migration, real `sec_derive` output, auth/revocation/ETag/429 limits, Free/Dev/Pro gating, point-in-time `as_of` reconstruction, restatement diffs, screener/sectors, and `serve.py::split_app` routing.
**Files** — pipeline/sec_normalize.py, pipeline/sec_schema.py, pipeline/sec_ingest.py, pipeline/sec_derive.py, dashboard/sec_api_auth.py, dashboard/routes/api_sec_v1.py, dashboard/app.py, tests/test_sec_api_v1.py.
**Notes** — `data/sec_api_accounts.db` is intentionally kept separate from `data/sec.db` so staging `sec_ingest --backfill` swaps never touch API keys or daily usage counters.

## 2026-12-31 — Fix SEC XBRL period deduplication, revenue/equity concept priority, and broker filer class (#35)

**What** — Overhaul `pipeline/sec_normalize.py` following a live `sec.db` data-quality audit: (1) key `periods()` on `(end, is_annual)` and resolve true `(fp, fy)` from original non-comparative filings / fiscal-year-end month instead of comparative filing labels; (2) rank consolidated `Revenues` ahead of ASC 606 sub-line `RevenueFromContractWithCustomerExcludingAssessedTax` and total `StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest` ahead of parent-only `StockholdersEquity`; (3) prefer most recently `filed` facts on restatements/amendments; (4) require same-concept + single-quarter step in `_decumulate()`; (5) replace a CIK's snapshots on re-ingest (`replace_snapshots`) so stale mislabeled duplicates cannot linger; and (6) add `SIC 6200–6299` broker/investment firm framing in `dashboard/routes/sec_analysis.py`.
**Why** — Live audit of `307,389` snapshots exposed `49,848` duplicate quarter rows across `6,434` filers, `11,544` impossible `fy` labels across `5,015` filers, `1,150` rows with `gross_profit > revenue` (e.g. `URI` reporting `$1.07B` sub-line instead of `$4.89B`, `ESP` FY `$6.79M` instead of `$46.12M`), and Up-C balance-sheet mismatches (`RMAX`, `MAX`). Meanwhile `97.6%` (`14,516/14,879`) of `liabilities > assets` rows were confirmed genuine negative-equity filers.
**How it was verified** — `tests/test_sec_*.py` (62/62 including 4 new regression tests in `tests/test_sec_normalize.py`) plus live verification against SEC EDGAR `companyfacts` for `URI`, `ESP`, `MAX`, `UPXI`, and `RMAX` (all 5 achieved `dup_q=0`, `q_gt_fy=0`, `gp_gt_rev=0`, and exact `A = L + E` balance-sheet identity).
**Files** — pipeline/sec_normalize.py, pipeline/sec_schema.py, pipeline/sec_ingest.py, dashboard/routes/sec_analysis.py, tests/test_sec_normalize.py, tests/test_sec_upgrade.py.

## 2026-12-30 — Brief retry window for catalog _prune() and lightweight _data_version() check

**What** — Retry the exclusive reader advisory lock inside `pipeline/reader_publication.py::_prune()` for up to 1.0s (50ms intervals) before deferring pruning, and switch `dashboard/articles.py::_data_version()` to `reader_publication.generation(root)` instead of `current(root)`.
**Why** — Non-blocking `_prune()` skipped pruning whenever a single short HTTP request overlapped publish completion (accumulating up to 6 old 1.3 GB catalogs), and `_data_version()` was stat'ing all 336 daily Parquet files on every warm cache hit just to read the active generation hex.
**How it was verified** — `tests/test_reader_publication.py` passed.
**Files** — pipeline/reader_publication.py, dashboard/articles.py.

## 2026-12-30 — Fix ?org= and legacy entity params returning unfiltered GAL corpus (#33)

**What** — Map `org`, `person`, `location`, and `theme` query parameters to `title`/`description` substring predicates in `dashboard/articles.py::_build_gal_where`.
**Why** — After `/api/articles` became GAL-only, `_has_text_filters()` still routed `?org=`/`?person=` requests out of importance mode into `_fetch_gal_plain`, where `_build_gal_where` ignored those params completely — causing `?source=gkg&org=Alphabet` to jump from 80 events to 426,298 unfiltered rows.
**How it was verified** — `tests/test_entity_filters.py` passed (verifying strict narrowing and zero-match empty returns for `org`, `person`, and `location`).
**Files** — dashboard/articles.py, tests/test_entity_filters.py.

## 2026-12-30 — Cut cold global homepage latency via two-phase cluster query and indexed wire fingerprinting (#20)

**What** — Precompute `title_set` and use O(1) length-ratio bounds plus a pigeonhole title-token index in `dashboard/wire_fingerprint.py::count_reports`, and fetch top clusters in two phases (`WITH top AS (...) JOIN clusters`) in `dashboard/articles.py::_global_window_events` so DuckDB filters without scanning `members_json` blobs.
**Why** — Live golden-query test `importance_global_24h` failed at `5.27s > 3.0s`; profiling on `rainbow-boi` showed `py_cards` (`wire_fingerprint.count_reports`) burning `2,436 ms` on 40 clusters and `clusters_sql` burning `891 ms` (dropping to `28.7 ms` with the two-phase query).
**How it was verified** — `tests/test_wire_fingerprint.py` (including brute-force equivalence and 300-member scaling check) and `tests/test_reader_publication.py` passed.
**Files** — dashboard/wire_fingerprint.py, dashboard/articles.py, tests/test_wire_fingerprint.py.

## 2026-12-30 — Upgrade Financials (/sec-analysis) visual parity, peer ranges, sticky tables, and news cache (#106)

**What** — Align `/sec-analysis` with the upgraded main dashboard and `/event/` design system: add a sticky single-row navigation bar, editorial masthead with quick-pick chips and tracked-filer count, a 4-KPI summary strip on company views, an inline trend chart in Overview mode, deterministic inline-SVG industry peer range bars from stored `sector_stats`, keyboard-accessible sticky headers and first columns on the Metrics and History tables, event-timeline links in company news, and a generation-keyed news cache under `GDELT_READER_ROOT`.
**Why** — After upgrading the main feed and event pages, Financials lacked sticky navigation, overview visuals, peer percentile visualization, and sticky table headers, and re-ran 7-day company news scans on every repeat company view.
**How it was verified** — `tests/test_sec_*.py` (including `tests/test_sec_upgrade.py` and the `sec_copy_quality` template contract) passed.
**Files** — dashboard/routes/sec_analysis.py, dashboard/templates/sec_analysis.html, dashboard/static/css/sec.css, dashboard/static/sw.js, tests/test_sec_upgrade.py.

## 2026-12-30 — Collapse duplicate and near-identical headlines on /event/<cluster_id> (#105)

**What** — Group exact and near-identical syndicated headlines within each UTC day bucket on `/event/<cluster_id>` into a single canonical article row with an expandable native `<details>` provenance list showing all sibling outlets, timestamps, and links; update outlet/keyword filters so matching siblings auto-expand and article counts stay exact.
**Why** — Large event pages frequently repeated dozens of syndicated wire copies or near-identical rewrites (`US` vs `the U.S.`, trailing `| Outlet` chrome), burying distinct reporting angles.
**How it was verified** — `tests/test_event_headline_grouping.py` and existing event timeline/reader tests passed.
**Files** — dashboard/event_context.py, dashboard/routes/pages.py, dashboard/templates/event_detail.html, dashboard/static/css/event_detail.css, dashboard/static/sw.js, tests/test_event_headline_grouping.py.

## 2026-12-30 — Speed up /event/<cluster_id> under isolated reader (#104)

**What** — Hydrate member descriptions from `members_json["desc"]` before touching `gal_recent` (and add day-aligned `crawled_at` partition bounds when fallback lookups are needed), add `cluster_members(cluster_id)` and `article_tags(article_id)` indexes to published reader catalogs, and cache enriched event rows in-process keyed by immutable publication `generation`.
**Why** — Live `/event/<cluster_id>` requests averaged 1.1–1.4s because `enrich_members_and_topics` scanned all 8 daily `gal_recent` Parquet files (~680ms) even when 100% of members already carried `"desc"` in `members_json`, `article_tags`/`cluster_members` topic joins ran unindexed (~100ms), and repeat event opens had no cache under `GDELT_READER_ROOT`.
**How it was verified** — `tests/test_event_detail_perf.py`, `tests/test_reader_publication.py`, and `tests/test_reader_store.py` passed.
**Files** — dashboard/event_context.py, dashboard/routes/pages.py, pipeline/reader_publication.py, tests/test_event_detail_perf.py, tests/test_reader_publication.py.

## 2026-12-30 — Give --briefing-worker 4 Waitress threads (#107)

**What** — Run `dashboard/serve.py` with `threads=4` for both `--public-reader` and `--briefing-worker` (was `threads=2` on the worker).
**Why** — `pipeline/prewarm_briefings.py` issues up to 2 concurrent generation POSTs against `:8017`, which saturated both Waitress threads and caused `pipeline_health.py`'s 5-second loopback liveness check to time out during active prewarm runs.
**How it was verified** — `tests/test_reader_worker.py` passed with updated thread assertion.
**Files** — dashboard/serve.py, tests/test_reader_worker.py.

## 2026-12-30 — Monitor isolated-reader publication, briefing worker, pill scorer and failure diagnostics

**What** — Add `reader-pub` (manifest validity, publish age <= 45m, published GAL age
<= 60m, catalog pruning ceiling with throttled news alerts), `briefing-wrk` (loopback
`:8017` 404 worker-role liveness), `pill-scorer` (log freshness and stuck `.scoring.lock`
detection), and automatic failure-time `pipeline_diag.jsonl` capture (lock files and
active Python PIDs/RSS/command lines) to `pipeline/pipeline_health.py`.
**Why** — With isolated reads live, a stalled `GDELT-PublishReader` or dead `:8017`
worker could serve fast 200s on stale data; capturing active holders automatically on
failure removes guesswork from post-mortems.
**How it was verified** — `tests/test_pipeline_health.py` and `tests/test_freshness_gate.py`
passed (16/16); verified live on `rainbow-boi` via `python -m pipeline.pipeline_health`.
**Files** — pipeline/pipeline_health.py, tests/test_pipeline_health.py.
**Notes** — Checks degrade cleanly to PASS ("not configured") on instances without
`data/reader_pub`.

## 2026-12-30 — Candidate: Windows task wiring and release bundle for isolated reader

**What** — Add `--reader-root` to `dashboard/serve.py`, `--recent-dirty-days` and
`--retry-busy-seconds` (plus repo-root `sys.path` bootstrap) to
`pipeline/reader_publication.py`, and phased Windows Task Scheduler wiring in
`scripts/register_isolated_reader_tasks.ps1` (`status`, `prepare`, `cutover`,
`rollback`, with `-DryRun` and a hard manifest validation gate before cutover).
**Why** — Production tasks inherit `C:\Windows\System32` as cwd, must not leak
`GDELT_READER_ROOT` into dev `:8016`, and need a safe, reversible cutover that
separates one-time bootstrap from flipping `GDELT-Dashboard` and `GDELT-BriefingPrewarm`.
**How it was verified** — Full offline pytest suite passed; `register_isolated_reader_tasks.ps1`
passed Windows PowerShell parse + `-Phase status` + `-Phase prepare -DryRun` +
`-Phase rollback -DryRun` against `rainbow-boi` with zero live modifications.
**Files** — dashboard/serve.py, pipeline/reader_publication.py,
scripts/register_isolated_reader_tasks.ps1, tests/test_reader_worker.py,
tests/test_reader_publication.py.
**Notes** — Not deployed. Release and rollback bundles assembled under
`~/projects/serververse-work/.state/releases/20261230-isolated-reader/` awaiting
explicit owner approval.

## 2026-12-30 — Local experiment: partition GKG daily for production-scale publishing

**What** — Move `gkg` from `WHOLE` tables into daily Parquet partitions keyed on
`V1DATE // 1000000` (preserving `NULL` `V1DATE` rows in bucket `00000000`), and read
`/about` + `/methodology` storage bounds from precomputed `reader_stats` when isolated
mode is active. Raise `_build_catalog` memory limit to 8 GB.
**Why** — A production sizing audit showed `gkg` (4.31M live rows) was 94% of `WHOLE`
table Parquet volume (315.8 MB on the 7-day dev slice -> ~2.6 GB Parquet / ~12 GiB
catalog on prod), which would have been copied and rebuilt in full on every 15-minute
publication. Five production `gkg` rows also have `NULL` `V1DATE`, which a strict
non-null day partitioner would reject.
**How it was verified** — Full offline pytest suite: 1,887 passed, 1 skipped, 36 live
deselected. On the Windows 7-day dev copy, `catalog-*.duckdb` dropped from 1,546 MB to
35.3 MB (44x smaller), dirty-day incremental publish dropped from 29.8s to 7.8s, and
78-route parity stayed 0/78 differences with 0 errors under an active writer lock.
Live read-only production timing probe on the 180 GB `gdelt.duckdb` measured:
`day_counts` 0.36s across all 3 daily tables (261 `gal` + 8 `gal_recent` + 65 `gkg`
days), 1 dirty day 7.87s (`gal` 159.8 MB / 3.28s, `gal_recent` 152.9 MB / 3.07s,
`gkg` 58.1 MB / 1.52s), `article_tags` 3.11M rows / 78.4 MB / 2.21s, `fda_match_cache`
1.8 MB / 0.12s, `clusters` 113.7k rows / 468.4 MB / 11.54s (~24s total steady-state
DB hold).
**Files** — pipeline/reader_publication.py, dashboard/routes/pages.py,
tests/test_reader_publication.py, docs/isolated-reader.md.
**Notes** — Not deployed. Initial 261-day `gal` + 65-day `gkg` bootstrap takes ~11 min
(~20 GB Parquet) and yields when a 15-minute writer arrives; run the one-time bootstrap
with background writers paused briefly while the existing dashboard stays online, then
schedule steady-state refreshes with `--dirty-day <today> --keep-generations 2`.

## 2026-12-30 — Local experiment: publication lifecycle, embed/score split and Windows replay fixes

**What** — Add generation retention (`--keep-generations`), content-signature reuse
(`--incremental`), staleness rejection (`--max-age-minutes`), and `--embed-only` /
`--score-only` modes with an exclusive scoring lock. Fix deterministic tie-breaking on
global events, topic windows, and facets; switch plain GAL text search to single-pass
materialized CTEs using `contains(lower(...))` for plain ASCII terms with post-filter
`linked_headlines` regexes; match reader threads to `db.CONN_THREADS` (4) and create
the `duckdb_tmp` parent directory before Windows DuckDB spills.
**Why** — A 78-route Windows replay on a 7-day dev copy caught three failures: untied
`ORDER BY` clauses shifted global/RSS/facet ordering across Parquet copies; double-scan
`ILIKE` search hit 5.08s P95 on 2 threads; and SEC news (`linked_headlines=1`) exceeded
its 4s timeout on both original and published catalogs. Windows also failed catalog
builds when `duckdb_tmp` did not yet exist during spill.
**How it was verified** — Full offline pytest suite: 1,886 passed, 1 skipped, 36 live
deselected. Windows 78-route replay against an isolated 7-day dev copy with an active
writer lock and 4 concurrent readers: 0 errors, 0 of 78 differences; search P95 dropped
5,084 -> 1,285 ms; SEC news 503 -> 200 (1,986 ms original / 2,440 ms published); event
P95 1,174 ms. Live Windows `--public-reader` (:8028) + `--briefing-worker` (:8029)
split passed 7/7 HTTP routing and auth checks.
**Files** — pipeline/reader_publication.py, pipeline/embed_new_articles.py,
dashboard/articles.py, tests/test_reader_publication.py, tests/test_semantic_recovery.py.
**Notes** — Not deployed. A read-only production sizing probe showed `gkg` (4.31M live
rows) is 94% of `WHOLE` table Parquet volume (~2.6 GB Parquet / ~12 GiB catalog rebuilt
every publish); partition `gkg` daily before attempting a 15-minute production schedule.

## 2026-12-30 — Local experiment: isolate dashboard reads and generation

**What** — Publish versioned Parquet days and a read-only catalog, precompute
facets and stats, and allow scheduled generation on a separate loopback worker.
Page missing embeddings by time and URL without queuing repeated URLs.
**Why** — Pipeline writes block cold pages. Filters hit a shared DuckDB memory
ceiling. A 5,200-URL synthetic batch with one timestamp lost 200 URLs when
the cursor advanced by timestamp alone.
**How it was verified** — A million synthetic rows, four Flask clients and a
separate writer: all 100 comparisons matched. Cold homepage 189.5 ms; event,
topic and keyword search p95 85.2, 40.1 and 111.9 ms (32 each). Tested rejected
publications, role routing, worker authorization and equal-time paging.
**Files** — pipeline/reader_publication.py, prewarm_briefings.py and
embed_new_articles.py; dashboard db, articles, routes and serve; reader tests,
semantic recovery tests, scripts/reader_rehearsal.py and docs/isolated-reader.md.
**Notes** — Not deployed. Publication and worker roles require explicit
configuration. No scheduler changes, data repair or new frontend assets.

## 2026-12-30 — Candidate: preserve public reading during database writes

**What** — Save bounded public feed and event data in SQLite. Yield new dashboard
reads to queued loaders and cluster merges. Stage recent clustering inputs before
vector searches, narrow topic joins, interrupt slow queries and log long holds.
Commit GAL, its recent mirror and the import record together. Reconcile only exact
prior copies, stop on fatal errors and rotate the writer after three new archives.
**Why** — A writer waited 240 seconds and gave up. An interrupted archive left
5,711 rows in the corpus but none in the mirror. Restarting the site did not fix either.
**How it was verified** — With four local readers, emptied process cache and a
separate DuckDB writer, 20/20 requests returned actual warmed content versus 0/20
on the prior code. Synthetic tests also cover a failed copy, concurrent writer
access during cluster search, broken archives, conflicting rows and expired copies.
**Files** — dashboard reader_store, db, articles, briefing, feed and page routes,
templates and static shell; pipeline loader, writer_intent, gal_loader and
build_clusters; reader, ingestion and writer tests.
**Notes** — Saved public feeds last up to two hours, events six. Not all URLs
are saved. No search or personal results are persisted by this feature. The
single interrupt is not a hard deadline for multi-statement work. No change to
model selection. Production-scale checkpoint and copy costs still need validation.

## 2026-12-28 — Candidate: optional checked additions to Global Now

**What** — With `.global_editor_enabled` in the data directory, a finished Global page may gain short
sentences on thin stories and, where it has no short intro, an opening, shown as Top Stories and Also
Worth Knowing. Gemma writes them and GPT-OSS on Venice Private must cite the evidence fields for each;
only details it ties to that story's evidence are added.
**Why** — Many Global entries say little beyond their headline. Some carried pages already have a short
intro and others have none.
**How it was verified** — Candidate only, not deployed: offline tests with scripted model replies. A
trial on a real cached page added nothing because the checker rejected every claim; each claim is now
sent with its own evidence, and only claims that could be used are sent. Rechecking the same draft
directly through Venice kept all 20 entries and added two sentences. A simulated timeout returned the
original page. The production gateway route still needs an activation check.
**Files** — `dashboard/global_editor.py`, `dashboard/global_enhancement.py`,
`dashboard/global_prompts.py`, `dashboard/briefing.py`, `dashboard/routes/api_briefing.py`,
`dashboard/templates/about.html`, `dashboard/templates/methodology.html`, tests
**Notes** — Off by default. At most two extra calls per edition, one attempt each. The published page
is the fallback for any failure or unfamiliar layout, and publication memory is unchanged.

## 2026-12-28 — Candidate: retry Global Now before the queue drains

**What** — On a database lock, give Global Now its first scheduled retry after
the usual minute on the same worker. Keep the attempt cap. Identify the saved
edition in both reader freshness bars instead of exposing the lock code.
**Why** — The 09:00 EST Global Now update hit a writer. The cached edition
remained readable, but the retry waited about 22 minutes for unrelated desks.
**How it was verified** — 54 recovery, concurrency and freshness tests including
ordering, persistent failures and both rendered notices. JavaScript syntax checks.
**Files** — `pipeline/prewarm_briefings.py`, `dashboard/static/js/markdown.js`,
`dashboard/templates/index.html`, `dashboard/static/sw.js` and focused tests.
**Notes** — Separate from the social release. No reader-triggered model calls.

## 2026-12-28 — Candidate: reliable discovery, source context and Bluesky measurement

**What** — Stage small sets before joining the tag archive, retry transient database
opens, and retain the existing memory limit and publishing cadence. Cache original
Radar excerpts privately. Separate tagged request types and sample public post counts.
**Why** — Discovery ran out of memory while scheduled publication still worked.
An apparent traffic surge included hundreds of repeated HEAD/GET sequences.
Database locks also left Radar with headlines instead of the available excerpts.
**How it was verified** — 131 focused tests, lint, identical ordered results on the
frozen slice, 44 eligible events on a read-only full-size scan, and a 25-post public
count sample on an isolated SQLite copy. In a cached replay, 15 of 18 replies used
source sentences versus 10 before; the unseen pool had 4 of 17 versus zero.
**Files** — Social publisher, store, admin template, event route, Radar editorial
cache, social editor, Radar publisher and associated tests.
**Notes** — Candidate only. New request classes are aggregate signals, not unique
visitors. No changes to approval gates, posting schedules or site reader layout.

## 2026-12-27 — Candidate: Bluesky dispatches and source-led Radar threads

**What** — Lead with the news, verify the actual post, link a compact footer and render
branded PNGs. Order Radar highlights and replies together, quoting the source sentence
or attributing the publisher headline. Preserve six standalone posts and four Radar
threads per rolling day, up to 18 replies per thread. No scheduler edits.
**Why** — 11 of 12 recent highlights were cut off. Free-form Radar rewrites introduced
unsupported details even after a second model check.
**How it was verified** — Offline fixtures and no-post replay of 40 cached picks; 18
replies with matching destinations and intact UTF-8 link spans. Not deployed.
**Files** — `pipeline/social_{publisher,editor,card}.py`, `pipeline/radar_social.py`,
`requirements.txt`, social and Radar tests.
**Notes** — Pillow enables dynamic cards; static artwork remains the fallback.

## 2026-12-27 — Candidate: one carried entry per story, and no site tagline as a summary

**What** — Stories kept in view are deduplicated with the same rule as new ones within an edition, and a
known publisher tagline is no longer used as a summary.
**Why** — On development both House export-control headlines stayed on the page: both were carried, so
neither passed through the edition's duplicate check.
**How it was verified** — Candidate only, not deployed: focused offline tests. No live generation.
**Files** — `dashboard/rolling_now.py`, `tests/test_rolling_now.py`
**Notes** — The newer entry is kept; the other's summary is not merged into it. The tagline match is
exact.

## 2026-12-27 — Candidate: release blockers in counting, selection and overview

**What** — A change verified against a new report is counted and labelled a material update, also on a
new cluster. An editor reply of `[]` is asked for once more and still fails if repeated. An overview
with a number its sources lack is left out while the stories stay. Two headlines that the same
export-control bill passed Congress and awaits the same signature are one story in an edition.
**Why** — Live development runs: a verified change was counted as new, an unusable editor verdict failed a desk,
an unsupported year reached an overview and one bill appeared twice.
**How it was verified** — Candidate only, not deployed: focused offline tests with a scripted model.
No live generation.
**Files** — `dashboard/briefing_evidence.py`, `dashboard/now_integrity.py`,
`tests/test_now_integrity.py`
**Notes** — The bill rule is deliberately narrow and English. An empty array is never treated as a
quiet desk.

## 2026-12-27 — Candidate: optional checked overview on quiet pages

**What** — With `GDELT_DESK_OPENING=1`, or a `.desk_opening_enabled` file in the data directory, a quiet
or background-only Now page may open with two model-written sentences, each checked against its own
source by a second call. Otherwise, and on any doubt, the quoted opening applies, which now skips
summaries that restate their headline or open on "The company", "The device" or "The agency".
**Why** — Quoted summaries often repeated the headline or meant little away from their entry.
**How it was verified** — Candidate only, not deployed: offline tests with a scripted model. No live
generation, so the prose and the check's judgement are unmeasured.
**Files** — `dashboard/briefing_evidence.py`, `dashboard/routes/api_briefing.py`,
`dashboard/rolling_now.py`, `dashboard/templates/methodology.html`, `tests/test_rolling_now.py`
**Notes** — Off by default. Up to two extra model calls per quiet run when on. Current-news writing is
unchanged.
**Live first pass** — On development the model put related reporting first and added implications, and
from a cut-off CMS summary it reversed a court ruling, which the second call accepted; CMS was
regenerated with the feature off. The prompt now asks only for printed facts, non-related sources come
first, and cut-off, overlong or captioned summaries and challenges to court rulings are never sent. These
changes have not been run live, and the check cannot be relied on to catch a reversal. Keep it off.

## 2026-12-27 — Candidate: carried headlines are no longer cut off

**What** — Carried entries keep the whole headline instead of cutting it at 110 characters, and an
already cached page shows the publisher's full headline where the cut line starts it exactly.
**Why** — A screenshot showed an FDA headline ending at "but the…", which lost the point that the trial
was small and uncontrolled.
**How it was verified** — Candidate only, not deployed: focused offline tests with synthetic cache rows.
No browser check.
**Files** — `dashboard/rolling_now.py`, `dashboard/routes/pages.py`,
`dashboard/routes/api_briefing.py`, `tests/test_rolling_now.py`
**Notes** — The stored edition is not rewritten. A headline the publisher's feed had already cut, or
one that does not start the same way, stays as it is.

## 2026-12-27 — Candidate: more coverage, a quoted opening on quiet pages and a week of desk context

**What** — Related reporting lists up to 6 and earlier coverage up to 5. The earlier editor may select
a headline as its quote. Pages with no new reporting can open with up to two attributed publisher
summaries moved up from their own entries. The fact stage sees up to 6 matching headlines this desk
briefed 1–7 days ago.
**Why** — Pages showed little, quiet desks opened on a status line, and nothing beyond the last
briefing told the fact stage what the desk had already covered.
**How it was verified** — Candidate only, not deployed: focused offline tests with a temporary SQLite
history and a scripted model. No live generation.
**Files** — `dashboard/briefing.py`, `dashboard/briefing_evidence.py`, `dashboard/rolling_now.py`,
`dashboard/routes/api_briefing.py`, `dashboard/templates/methodology.html`, tests
**Notes** — History is never cited, numbered or used as a baseline, and a failed read is recorded and
ignored. Full-text mode gets neither history nor the quoted opening.

## 2026-12-27 — Candidate: undatable current reports fall back to dated background

**What** — When every selected report fails the source date check but dated earlier or related
coverage passes, the page publishes that alone, says the latest dates could not be verified and marks
`current_freshness_failed`. Without such coverage the run still fails and the previous page stays. A
lone overview that only repeats its one story is dropped, a cut-off carried headline can use the
publisher's complete one, and the writer is told to state consequences directly.
**Why** — On development every VA pick failed the date check although reviewed history existed.
**How it was verified** — Candidate only, not deployed: focused offline tests with synthetic data and
a scripted model. No live generation.
**Files** — `dashboard/briefing_evidence.py`, `dashboard/routes/api_briefing.py`,
`dashboard/rolling_now.py`, `dashboard/templates/methodology.html`, tests
**Notes** — Failed links are never counted as new or listed as related, and nothing is added to
publication memory. Full-text mode still fails as before.

## 2026-12-27 — Candidate: ongoing badges say where they go, and plainer overview writing

**What** — Ongoing badges end in "Event" or "Source". A carried story whose event page still exists
links its badge there, while its citation stays on the publisher. The overview is asked for the
documented outcome or pending decision in short sentences without stock implications. A cut-off or
overlong publisher summary can give its first whole sentence, and dated overflow links carry one.
**Why** — On development 14 of 87 carried stories had an existing event, yet every badge pointed to
an outside page.
**How it was verified** — Candidate only, not deployed: focused offline tests with synthetic data and
a scripted model. No live generation and no browser check.
**Files** — `dashboard/routes/api_briefing.py`, `dashboard/routes/pages.py`,
`dashboard/static/js/markdown.js`, `dashboard/static/js/dashboard.js`, `dashboard/static/sw.js`,
`dashboard/templates/index.html`, `dashboard/templates/methodology.html`,
`dashboard/briefing_evidence.py`, `dashboard/rolling_now.py`, tests
**Notes** — The event check happens when the edition is prepared, so an event pruned later can still
404. The first-sentence rules are conservative English patterns.

## 2026-12-27 — Candidate: Integrated reader recovery

**What** — Merges production's recovery fixes (`18ecab7`, documented at `c84454a`) into the reader
candidate: semantic jobs and the topic activity refresh wait out another process's DuckDB lock through
one shared helper, a partial embedding run fails, and a Global window whose source query failed is
reported as an error rather than as empty. The candidate keeps its richer Topics sheet and search,
which already contain production's compact-sheet fix.
**Why** — The reader candidate has to carry the fixes already live before it can be staged.
**How it was verified** — Candidate only, not deployed. Offline on macOS: the non-live pytest suite,
the topic activity, topics layout, reader zone and Topics viewport scripts, and pinned ruff. No model
calls, not run on Windows. Dev staging is prepared separately.
**Files** — merge of the files in the entries below; conflicts resolved in `CHANGELOG.md`,
`dashboard/articles.py`, `pipeline/loader.py`, `pipeline/topic_activity.py`, static files and tests

## 2026-12-27 — Production: semantic recovery and Global candidate handling

**What** — Promoted the three candidate entries below together at `18ecab7`.
**Why** — Repeated database contention blocked scheduled work; a Global refresh
reported no candidates even as ingestion continued. Its exact cause is unproven.
**How it was verified** — 64 isolated checks passed on each of Windows and macOS.
All nine installed files matched the release. After the scoped restart, all 20
public smoke checks passed, the homepage served 50 cards and Global Now was fresh.
**Files** — The nine runtime Python files in the entries below. No static or schema changes.
**Notes** — No historical cluster replay. A separate external monitor checks the
public homepage, date feed and Global Now every five minutes.

## 2026-12-27 — Candidate: failed Global candidate queries are not reported as an empty window

**What** — When the Global window yields no cards and a source query failed, the error is now
raised (briefings report `event_query_failed`, which prewarm retries) instead of returning an empty
list. A missing clusters table is still tolerated, and partial results are still served. Prewarm
gives a product still failing `db_busy` after its retry one more attempt.
**Why** — Global Now warned `insufficient_articles`, while both candidate queries in
`_global_window_events` discarded their exceptions. Nothing shows whether a query actually failed
or the window was short; this stops a failure from looking like the latter.
**How it was verified** — Candidate only, not deployed. `pytest -q tests/test_global_candidate_recovery.py tests/test_importance.py
tests/test_prewarm_concurrency.py tests/test_topic_activity.py` on macOS with synthetic data:
47 passed; `git diff --check`
passed. No model calls; not run on Windows.
**Files** — `dashboard/articles.py`, `dashboard/routes/api_feed.py`,
`pipeline/prewarm_briefings.py`, `tests/test_global_candidate_recovery.py`
**Notes** — The Global importance feed uses the same function, so a query failure with no other
cards now answers a JSON 503 there instead of an empty 200 page. The reply is not cached and does
not include the database error.

## 2026-12-27 — Candidate: topic activity refresh waits out a DuckDB lock

**What** — The topic activity refresh waits up to 15s on another process's DuckDB lock before
failing. Other open errors still fail at once and leave the published snapshot in place.
**Why** — At 09:15 on 2026-12-27, 4962 GAL articles loaded but the topic activity refresh failed
opening DuckDB on another process's lock. The failure was nonfatal to the ingest.
**How it was verified** — Candidate only, not deployed. `pytest -q tests/test_semantic_recovery.py
tests/test_topic_activity.py` on macOS: first 23 passed, 1 failed (`test_starred_selection`, a
stale Node harness raising `topicSearch is not defined`); after updating the harness, 24 passed.
`git diff --check` passed. Synthetic lock injection only; no UI changes; not run on Windows.
**Files** — `pipeline/topic_activity.py`, `tests/test_semantic_recovery.py`,
`tests/js/topic_activity.mjs`

## 2026-12-27 — Candidate: semantic jobs wait for DuckDB and fail on partial embedding

**What** — Embedding, pruning and clustering open DuckDB with a bounded lock-conflict retry;
embed and prune read it read-only. Clustering loads its manifest, FAISS index and vectors before
opening production, then adds any vectors committed during that load. The loader reads a lock
holder's command line with `ps` on macOS. An embedding run that stores fewer articles than it found now raises before
pill scoring; batches already stored are kept.
**Why** — On 2026-12-27: DuckDB contention errors on Windows; the scorer timed out after 90s while
clustering held a production reader during its index load (more than 140s observed); and an embed
run stored 0 of 2072 articles yet reported success, following a missing Ollama runtime. The root
cause of the prune failure is not established.
**How it was verified** — Candidate only, not deployed. `pytest -q tests/test_semantic_recovery.py
tests/test_loader_lock_retry.py` with synthetic temporary data: 16 passed on macOS; no live app,
FAISS index or model. Not run on Windows.
**Files** — `pipeline/db_retry.py`, `pipeline/loader.py`, `pipeline/embed_new_articles.py`,
`pipeline/build_clusters.py`, `pipeline/prune_embeddings.py`, `tests/test_semantic_recovery.py`
**Notes** — No scoring, watermark, clustering or retention changes.

## 2026-12-26 — Topics and reader release rehearsal (not production)

**What** — Runtime `af018db` brings together the Topics explorer, search, reading settings,
recap archive, guides, discovery refresh and ingestion fixes below. Search requires separate opt-in.
**Why** — The original viewport failure and a one-hour feed gap both left readers without usable
news. The first registry rebuild also came within one second of its timeout.
**How it was verified** — 767 offline tests passed, one skipped, 36 deselected; lint, 11 JS files,
Topics viewport and Chrome browser smoke passed. The isolated replay loaded 24,472 GAL rows from
15 archives with zero load errors. After restoring the slice key, the tagger scanned 7,805 English
rows, recorded 3,033 matches and published 19 topic series. The dev index held 338,134 URLs through
21:01 UTC and 8,775 searchable company IDs. All 20 endpoint and 25 live query checks passed on
that snapshot, including the original one-hour English check. Rehearsed installation and reversal
of the 25 runtime paths on a separate copy. See `docs/discovery-dev.md` for the separate scale run.
**Files** — Runtime paths in `git diff --name-only ca7b263 af018db -- dashboard pipeline scripts`;
`tests/e2e_smoke.mjs` now checks Main Stories, the optional Radar tab and Daily Recap in order.
**Notes** — JS v57, dashboard CSS v53, service worker v82. No production scheduler run or release
is implied. No account migrations. Keep the last known good registry and index together on rollback.

## 2026-12-26 — Candidate: wider, ranked related reporting for the agency pages

**What** — FDA, CMS, NIH and VA run one extra read-only query over 7 days of English reports that lack
the desk's topic tag (FDA also marks device-registry company matches). Narrower program names count only
with a health topic tag or registry match. Candidates are ranked by
relevance and age before truncation, up to 12 from the desk's own reports and 12 from the wider search
(24 in all, backfilled), and rows carry a label for the kind of report.
**Why** — Related reporting could only choose from what topic tagging had caught, newest first, so
weightier reports were cut by recent noise.
**How it was verified** — Pre-deployment checks: the offline suite with a temporary DuckDB and a
scripted model. A preliminary, simpler query took about 0.4 s per desk on real data; this one has not
been measured.
**Files** — `dashboard/agency_retrieval.py`, `dashboard/briefing.py`, `dashboard/briefing_evidence.py`,
`dashboard/rolling_now.py`, `dashboard/routes/api_briefing.py`, `dashboard/templates/methodology.html`,
tests
**Notes** — Tagging, the main and earlier candidate lists and the official feeds are unchanged. Off with
full-text checks. A failed query leaves the briefing as before and is recorded in
`interest_retrieval`. The ranking is English word rules.
**First trial follow-up** — The live candidate list took in a weekend digest with an emptied summary, a
"Top 5 articles" list, an anonymised case study and one man's alleged benefits theft. Digests, numbered
lists, stock watchlists, case studies, individual allegations and headlines over 220 characters are now
left out. A headline about families, patients, caregivers or community groups and what they stand to
lose is labelled "Impact and access" even when it mentions a rule.

## 2026-12-26 — Candidate: related reporting on agency pages, page openings and freer explanations

**What** — FDA, NIH, CMS and VA list up to 4 reports from 7 days under "Related reporting", chosen by
one extra call from publishers' own headlines and date-checked. Up to 6 single-outlet stories give the
fact stage the opening (750 characters) of the page already downloaded for the date check. The Now
candidate summary is 400 characters, the writer is told the outlet, may write one to three sentences
and may leave the consequence empty. VA Medical Center is recognised in any capitalisation.
**Why** — Narrowing agency feeds to agency actions lost reporting about effects, funding, litigation
and pending decisions; entries were thin or repeated themselves.
**How it was verified** — Pre-deployment checks: the offline suite with synthetic pages and a scripted
model. No new live model generation or page fetch.
**Files** — `dashboard/briefing_evidence.py`, `dashboard/article_freshness.py`,
`dashboard/rolling_now.py`, `dashboard/routes/api_briefing.py`, `dashboard/briefing.py`,
`dashboard/views.py`, templates, tests
**Notes** — The connection test is English word rules. Related links are not remembered between
editions, so one can repeat until it ages out. Off with full-text checks. Page openings are sent to the
fact model and removed from the saved dashboard prompts; what the model provider logs is outside this.

## 2026-12-26 — Candidate: reader time zone, agency identity, official FDA notices, richer writing

**What** — Times default to US Eastern and follow a selected zone (footer or Aa), including dates the
server wrote into cached Now text. Agency feeds require evidence of the US agency; Medical Devices
drops consumer glasses and retail software. The FDA briefing lists the agency's own press releases and
recall notices from two fixed RSS feeds. The writer is asked for a concrete second detail; earlier
links carry a short publisher summary; long carried headlines are cut at a word.
**Why** — Readers saw UTC, a foreign or look-alike agency could reach a US feed, official
announcements were absent and entries often repeated their headline.
**How it was verified** — Pre-deployment checks: the offline suite with synthetic feeds, a scripted
model and Node runs of the shipped scripts. No live feed fetch from this code, no model generation and
no browser check.
**Files** — `dashboard/fda_notices.py`, `dashboard/briefing_evidence.py`, `dashboard/rolling_now.py`,
`dashboard/routes/api_briefing.py`, `dashboard/routes/pages.py`, `dashboard/static/js/`,
`dashboard/static/css/`, `dashboard/static/sw.js`, templates, tests
**Notes** — A real US report that says only "FDA", with no US reference, is now left out. CMS needs the
agency's name, or "CMS" with Medicare or Medicaid. The Aa time zone choice appears only on the
dashboard; a Daily Recap page shows its generation time in that choice, and its day stays UTC. Server-painted tooltips stay UTC
until the page script repaints. New cache files: `fda_notices_press.json` and
`fda_notices_recall.json` under the data directory.
A carried story whose publisher headline reports an appeal or challenge to a court decision now shows
only that headline and the outlet, because a stored summary of one CMS appeal contradicted its source.

## 2026-12-26 — Candidate: earlier coverage is reviewed separately, over each feed's own window

**What** — Each feed has its own retention and look-back window (24/48 hours up to 72/168). Older
reports are retrieved in separate bounded queries, core and deeper ages apart, and judged by one
dedicated editor call that quotes the source; up to 3 are listed with a date they were covered. This
replaces mixing earlier rows into the main editor's list when current candidates were few, and the
72-hour widening outside full-text mode. The new-story cut-off stays 24 hours.
**Why** — One shared 72-hour rule fitted neither fast nor slow topics, and earlier reporting only
appeared when current candidates were almost absent.
**How it was verified** — Pre-deployment checks: the offline suite with synthetic data, stubbed
queries and a scripted model. No new live model generation; query cost over up to 7 days on real data
has not been measured.
**Files** — `dashboard/rolling_now.py`, `dashboard/briefing.py`, `dashboard/briefing_evidence.py`,
`dashboard/routes/api_briefing.py`, `dashboard/templates/methodology.html`, tests
**Notes** — One more model call on most runs. A failed review or older-report query keeps current news;
with nothing current it keeps the previous briefing. Full-text mode keeps the old widening and has no earlier review.
"Already briefed" memory is still 72 hours, so an older briefed story can reappear as earlier coverage.
Decision keys change, so cached judgements are made again once.
**First trial follow-up** — On the development instance one licence was listed under two headlines,
speculative and superseded reports were picked, and an agency feed accepted nothing. The earlier editor
is now told to choose one report per decision and no conjecture; quotes are no longer split at "U.S.";
cut-off headlines are refused; two headlines on one approval, licence, recall or removal keep the
fuller one; and each refusal is recorded with its reason. Not yet run live.

## 2026-12-26 — Candidate: thin feeds show dated earlier reporting and recover missing impact

**What** — With 1 to 5 current candidates, up to 16 distinct reports from 24–72 hours ago are judged in
the same calls and up to 3 are listed as dated "Earlier coverage". A large pool left with two or fewer
stories for want of an impact gets one review that may only copy an exact source clause. Missing
relevance, impact or reach is asked for once more. Paraphrased copies within one edition are merged.
Decision keys are version 2.
**Why** — On the development instance one article in 24 hours blocked the fallback although 32 existed
in 72, and AI and Energy lost 11 and 10 picks to a missing impact.
**How it was verified** — Pre-deployment checks: the offline suite with synthetic data and a scripted
model. No new live model generation.
**Files** — `dashboard/routes/api_briefing.py`, `dashboard/briefing_evidence.py`,
`dashboard/now_integrity.py`, `dashboard/rolling_now.py`, `dashboard/templates/methodology.html`, tests
**Notes** — Earlier reports never reach new, changed or the writer, and are off in full-text mode. The
main 24-hour rule is unchanged. The impact review and field correction apply only to pools of 20 or
more. Version 2 keys mean earlier cached judgements are made again once. The in-edition copy rule is
literal English and needs a shared name in both summaries; different legislative stages stay separate.

## 2026-12-26 — Candidate: fuller Now feeds with stable editorial decisions

**What** — Larger candidate pools (100 Global, 70 per topic), an editor asked only for its
recommendations with one second look when a large pool yields two or fewer, formal actions counted as
consequences (and, on topic feeds, a literal source statement can supply one), per-feed page capacity
with 18 stored stories, up to four "Also worth reading" links, and reuse of judgements on unchanged
reporting for six hours. Token use records cached input per stage.
**Why** — Feeds, Semiconductors especially, were too thin, and the same reporting could be kept by one
run and dropped by the next.
**How it was verified** — Pre-deployment checks: the offline suite with synthetic data and a scripted
model. No new live model generation; larger prompts, their cost and query time are not measured.
**Files** — `dashboard/articles.py`, `dashboard/briefing.py`, `dashboard/briefing_evidence.py`,
`dashboard/rolling_now.py`, `dashboard/routes/api_briefing.py`, `dashboard/routes/pages.py`,
`pipeline/story_memory.py`, `dashboard/templates/methodology.html`, tests
**Notes** — Pages with no verifiable date were previously rejected (the date check reports
`no_publication_date`, which the filter did not match); they are now kept for supporting links only.
Failed fetches and old dates are still rejected. An unchanged rejection now holds for six hours even if
the model would have changed its mind. Full-text mode gets no reuse, supporting links or action
fallback. Only a sparse first pass gets a second look; an edition emptied by later checks does not.

## 2026-12-26 — Candidate: keep relevant stories in view between Now editions

**What** — Global Now draws a wider candidate pool (240 clusters, 80 newest singles, up to 6 recent
items per public topic) and shortlists 40. After an edition is checked, earlier supported stories and
candidates approved again are shown dated and marked ongoing under "Still in focus". They fill the page
up to 6 main stories (up to 12 new ones can still appear, with none carried), 10 are stored, and each
is kept 24–168 hours from last coverage by feed. A story on that list also counts as already seen, so
it cannot come back as new; one judged off-feed or below the significance floor is removed. Verified changes move to the top and
are listed once; an empty change section is no longer printed.
**Why** — With the relevance gates, live runs were often empty or showed one or two items, so the front
page between editions was of little use.
**How it was verified** — Pre-deployment checks: `tests/test_rolling_now.py` and the offline suite with
synthetic data and a scripted model. No new live model generation; candidate query cost has not been
measured on real data.
**Files** — `dashboard/rolling_now.py`, `dashboard/articles.py`, `dashboard/briefing.py`,
`dashboard/briefing_evidence.py`, `dashboard/routes/api_briefing.py`, `dashboard/routes/api_feed.py`,
`pipeline/story_memory.py`, `dashboard/templates/methodology.html`, tests
**Notes** — Carried stories never enter an edition's payload, change claims or publication memory, are
not indexed again in story memory and are left out of Topics previews. An edition that only carries
stories is stored as not quiet, with `context_only`. Full-text mode carries only previously checked
text. Older cached editions seed nothing: the list builds from the first run after this. A story
approved again with newer coverage can reappear after it had aged out.

## 2026-12-26 — Candidate: Now keeps only stories that are central, consequential and current

**What** — The editor and the fact stage share a feed scope; the fact stage also returns relevance and
a reported consequence. Stories not judged direct, or with no stated consequence, are dropped whatever
their salience. The main 24-hour briefing holds only newly seen stories or supported changes, and
opens on the top-ranked one. The editor is no longer asked to include under-covered stories.
**Why** — Curiosities, passing mentions and older carryover were reaching the briefing, partly because
the editor was asked to include some under-covered items.
**How it was verified** — Pre-deployment checks: `tests/test_now_integrity.py` and the Now pipeline
tests with a scripted model. No new live model generation; how a real model judges relevance has not
been checked.
**Second iteration** — The first live development run (`91b67bf`) put a routine local arrest and a
holiday retail footfall report in Global News, with "suspect arrested" and "decline in retail
footfall" accepted as consequences. The Global scope now rejects these kinds of story, and the fact
stage returns who is directly affected: individual and local are dropped, sector needs salience 4.
A missing value fails the run. Topic feeds have no such requirement.
**Third iteration** — Live development runs of that version (`af731d3`) were all quiet: county flood
warnings and chip trade rules were rejected for stating no consequence. The fact stage is now told
that a warning covering an area, a binding restriction, a change in access to treatment or a service
disruption is itself the effect to state, without speculating further. The checks in code are
unchanged. This wording has not been run live.
**False novelty and invention** — A retitled report of an already published "first" (a chimpanzee's
pacemaker) was treated as new, and a live model expanded an abbreviation into an institution and
called a president "former". Two headlines announcing the same "first" now match without a summary,
unless they name different people or places or differ in count; the prompts forbid inferred titles,
institutions and expansions, and exclude interviews recounting older milestones. Scripted tests only.
The headline rule is English and literal, and the prompt rules are instructions, not checks.
**Files** — `dashboard/briefing_evidence.py`, `dashboard/templates/methodology.html`,
`tests/test_now_integrity.py`, `tests/test_briefing_now_routes.py`
**Notes** — No new model stage. Expect shorter and more often quiet briefings. A reply that omits the
new fields fails the run and keeps the previous briefing. A story first seen more than 24 hours ago
appears only with a change that passes the wording check. The same holds for an undated single-outlet
report and for reaction coverage, however important.

## 2026-12-26 — Candidate: rising topics need different headlines, bare "MRI" needs clinical context

**What** — A topic is rising only if both raw article volume and different normalised headlines are up
1.5× with at least 10 in the last three hours. Breakout cards show the two counts instead of a cached
briefing headline. Medical Devices ignores a bare "mri" with no clinical word in the text. JS v58,
shell v83.
**Why** — Dec 26: 90 syndicated copies of a retail-footfall story citing MRI Software were tagged
Medical Devices and drove a 23× spike, shown beside an unrelated cached headline.
**How it was verified** — Candidate only, not deployed. `tests/test_topic_activity.py`,
`test_topic_previews.py` and `CHANNEL=chrome node tests/topics_viewport.mjs` on synthetic data.
Frozen-input checks are in the private release record. No new live model generation.
**Files** — `pipeline/topic_activity.py`, `pipeline/tagger.py`, `dashboard/static/js/dashboard.js`,
`dashboard/static/sw.js`, `dashboard/templates/index.html`, `dashboard/templates/methodology.html`
**Notes** — Existing tags are not removed and age out. Snapshots written before this have no headline
counts, so nothing is rising until the next ingest refresh. Rewritten copies still count separately.
The context rule is English words only and applies to no other keyword or to readers' own keywords.

## 2026-12-26 — Candidate: Now briefings claim only supported changes and stay quiet otherwise

**What** — Now compares with what was published, not the candidate list; a change needs one sentence
of a newer report stating it in the same words and order; repeats from the last 72 hours are not
marked New; copies of one event are merged; thin or all-repeat feeds give a quiet edition and widened
windows list only earlier coverage. With full text on, losing a story or change at the entailment
step keeps the previous briefing.
**Why** — A seven-day audit found reporting presented as new that readers had already been told,
change bullets with no newer coverage, and context drawn from rejected candidates.
**How it was verified** — Candidate only, not deployed. `tests/test_now_integrity.py`,
`test_briefing_now_routes.py`, `test_briefing_evidence.py` and `test_briefing_entailment.py` with a
scripted model.
Frozen-input checks are in the private release record. No new live model generation.
**Files** — `dashboard/now_integrity.py`, `dashboard/briefing_evidence.py`,
`dashboard/briefing_entailment.py`, `dashboard/routes/api_briefing.py`,
`dashboard/templates/about.html`, `dashboard/templates/methodology.html`, `docs/discovery-dev.md`
**Notes** — Expect more quiet editions. The wording check rejects true changes phrased differently and
cannot judge whether a source is right. Cached editions keep their old text until regenerated; the
first run afterwards takes its memory from the cached one. One existing full-text route test now
keeps a supported sentence, because losing a whole story is now a refusal.

## 2026-12-26 — Candidate: keep the tagger's key in the development slice

**What** — `build_dev_snapshot.py` restores the `(category, source_type)` primary key on `tag_state`
after copying the table.
**Why** — A real staged replay of fresh GAL files on an isolated slice failed: `CREATE TABLE AS`
drops constraints, so `tag_new_rows` raised a Binder Error on `ON CONFLICT` after inserting.
Production already has the key; only slices built by this script lack it.
**How it was verified** — `tests/test_dev_snapshot.py` on a synthetic database: the key accepts
`INSERT OR REPLACE`, discovery runs registry then index whether or not the registry step fails, and
the source database is unchanged.
**Files** — `scripts/build_dev_snapshot.py`, `tests/test_dev_snapshot.py`, `docs/discovery-dev.md`

## 2026-12-26 — Candidate: read recent GAL files from the bucket, wait for a held database

**What** — The recent-slot scan reads slots under an hour old from
`storage.googleapis.com/data.gdeltproject.org/` over HTTPS and older ones from
`data.gdeltproject.org`, skips slots less than five minutes old, checks that a body from either is a
gzipped article file before keeping it and writes it atomically. Backfill is unchanged. The topic activity snapshot retries opening the database (up to
four attempts) when another process holds it.
**Why** — Dec 26: the usual address answered 404 with `max-age=3600` for the 20:46 file (age 1223 s)
and the 21:01 file (age 322 s) while the bucket already served both; the 21:01 file decoded to 3,196
records and the 19:46 bucket file was byte-identical to the one ingested. A request made before
publication can therefore hide a file for an hour. Logs also showed intermittent Windows
file-in-use errors at the topic snapshot step after tagging.
**How it was verified** — Candidate only, not deployed. `tests/test_gal_downloader.py`,
`test_topic_activity.py` and `test_loader_lock_retry.py` with stubbed requests; no live address was
contacted by the tests.
**Files** — `pipeline/gal_downloader.py`, `pipeline/topic_activity.py`,
`tests/test_gal_downloader.py`, `tests/test_topic_activity.py`
**Notes** — The usual address is a second route, not a guarantee: it can itself answer with a cached
404 or be unavailable, and a slot is not retried once it is past the two-hour window, so a file can
still need a backfill. One request per slot per cycle, as before:

    slot age   0 ..... 5 min ................ 60 min ................ 120 min
               not asked |  storage bucket        |  data.gdeltproject.org   |

Reading the bucket assumes GDELT keeps it publicly readable, which is not a documented interface. If
it stops, slots are tried at the usual address once they are an hour old, so expect news to be at
least that late. The five-minute wait is a margin, not a publication guarantee. Only the first record is checked.
The retry covers opening the database; a file-in-use error while replacing the snapshot file itself
is not retried.

## 2026-12-26 — Candidate: discovery keeps its own company registry current (opt-in)

**What** — `build_discovery.py --refresh-registry` derives `discovery-companies.duckdb` from the data
directory, validates it and replaces it atomically; the index prefers it over `entities.duckdb`. Once
it has been created by hand, ingest re-derives it when older than 24 hours, if at least 300 seconds of
the cycle remain (120-second limit). Registry writes are now one transaction of bulk column inserts,
the scan is capped at two threads and 1500 MB, a derivation with no ticker data is refused, and a
failed refresh waits an hour before the next attempt.
**Why** — Company suggestions came from a registry dated Aug 29 that nothing refreshed, and refreshing
the shared file would have changed it for its other consumers.
**How it was verified** — Candidate only, not deployed. `tests/test_discovery.py`,
`test_loader_lock_retry.py`, `test_fda_events.py` and `test_methodology_numbers.py` (isolated
fixtures) and `git diff --check`. On an isolated Windows copy with full row counts (a projected
offline snapshot read twice at the same data version): derivation 65.3 s, against 119.19 s for the
first version; index build 69.9 s; 328,105 URLs, 8,775 company ids, 590,889 name rows; 384 of 384
requests through a 4-thread waitress during a reload, median 83.8 ms, max 331.4 ms. Companies and
aliases were identical apart from timestamps. These are not figures from the development instance.
**Files** — `pipeline/entity_registry.py`, `scripts/build_discovery.py`,
`scripts/build_dev_snapshot.py`, `pipeline/gdelt_ingest.py`, `tests/test_discovery.py`,
`docs/discovery-dev.md`
**Notes** — Index format 5. `entities.duckdb` is never written by this path. The dev snapshot rebuild
also re-derives the private registry where both files already exist, and exits 4 if that fails. The date shown is the
derivation date, not how fresh the SEC and FDA inputs are. A derivation slower than 120 seconds would
keep failing hourly, so time it by hand before opting in. To roll back, move
`discovery-companies.duckdb` (and `discovery.sqlite3` to stop all refresh) aside.

## 2026-12-26 — Candidate: evidenced company suggestions and a 72-hour discovery index (dev only)

**What** — Discovery suggests a registry company for an exact ticker, name or alias, without changing
the search. Reporting ranks ahead of listings, quote pages and roundups; near-identical headlines show
once; an "Also mentioned" list shows names found at two or more outlets. A "person" that is or begins
with a registry company name is kept and labelled "Unverified name". Names differing only in
punctuation now match, short forms that GDELT also uses for an organization offer possible companies
and cast the same doubt, and "Person" is shown as an automated label. The index now covers 72 hours,
is replaced atomically, and is refreshed by ingest and the dev snapshot rebuild once a data directory
has one.
**Why** — A ticker or company name gave no company, product listings outranked reporting, a product was
listed as a person, and the index only changed when someone rebuilt it by hand. The rules apply to
every company and query; none names a particular one.
**How it was verified** — Candidate on the development instance only; production is unchanged.
`tests/test_discovery.py`, `test_loader_lock_retry.py`, `test_methodology_numbers.py` and
`test_fda_events.py` (isolated fixtures), `CHANNEL=chrome node tests/topics_viewport.mjs`,
`node --check` and `git diff --check`. On real development data (Dec 26, `eb4c059`): 322,365 URLs and
8,648 company ids in a 339,836,928-byte index; the refresh helper, run directly, rebuilt a changed
input in 67.53 s; 20 sequential requests took 52–133 ms, median 84 ms. Scheduled production ingest
has not run it. Details in `docs/discovery-dev.md`.
**Files** — `scripts/build_discovery.py`, `scripts/build_dev_snapshot.py`, `pipeline/gdelt_ingest.py`,
`dashboard/discovery.py`, `dashboard/static/js/dashboard.js`, `dashboard/static/sw.js`,
`dashboard/templates/index.html`, `dashboard/templates/methodology.html`, `tests/test_discovery.py`,
`tests/topics_viewport.mjs`, `docs/discovery-dev.md`, `README.md`
**Notes** — JS v57, shell v82, index format 4. No new service or schedule, and the live database is only read. Ingest
refreshes only a directory that already has an index: build one in the production data directory only
with explicit release approval.
The interpreter-selection code that lets a timeout stop a Windows worker is now shared with the FDA
events step. See `docs/discovery-dev.md`.

## 2026-12-26 — Candidate: name macOS lock holders, label archived signals, reconcile branches

**What** — On macOS the loader now reads a lock holder's command line with `ps`, and an archived
published signal says it shows saved reporting when live data is unavailable. Reconciles the branches:
GitHub main `eb82baf`, production `ca7b263` and dev `7cbd450` are all ancestors of merge `f9098db`,
which restores the two-hour GAL retry and its test and keeps the extra Mac tests.
**Why** — Two tests failed before this work: the loader looked for `/proc`, which macOS does not have,
and the archive page only had a badge to say the event was no longer live.
**How it was verified** — Candidate only, not deployed. `tests/test_loader_lock_retry.py`,
`tests/test_social.py` and `tests/test_gal_downloader.py`: 21 passed on macOS, including the two that
failed before, with no assertion changed. `git diff --check` passed. The full suite was not rerun.
**Files** — `pipeline/loader.py`, `dashboard/templates/event_detail.html`, `CHANGELOG.md`

## 2026-12-26 — Retry delayed GAL archives for two hours

**What** — Extend scheduled GAL ingestion from a 20-minute scan to a two-hour
window. Use four download workers with short, single attempts; the next
ingest cycle retries files that were unavailable.
**Why** — On Dec 26 the article feed went stale for six hours even though
other GDELT data kept loading. Earlier missing archives were subsequently
downloadable, but the scheduled task had stopped checking those slots.
**How it was verified** — 14 Windows pre-production tests passed, including
a simulated 404 followed by a successful retry outside the old window and
the existing ingest-cycle tests.
**Files** — `pipeline/gal_downloader.py`, `pipeline/gdelt_ingest.py`,
`tests/test_gal_downloader.py`.

## 2026-12-26 — Candidate: reader pages share the dashboard look, docs refreshed

**What** — `/daily`, the recap page, `/about` and `/methodology` get the dashboard masthead, palette
and Aa reading settings (now shared in `_reading_dialog.html`, `reading.js` and `reading.css`). The
archive has a topic selector, readable dates and collapsible topic recaps per day; About and
Methodology have on-page navigation and current wording. README and test docs drop stale counts and
cadence claims.
**Why** — The reader pages were narrow, unrelated to the dashboard and ignored reading settings; the
archive was a wall of links and unlabeled dates could open an arbitrary topic.
**How it was verified** — Candidate only, not deployed. Targeted pytest files and the full offline
suite, `tests/js/*.mjs`, `CHANNEL=chrome node tests/topics_viewport.mjs`, and a local render of the
four templates at 320, 390 and 1200px in three themes. The full suite still has two failures that
also occur on the base commit 182b5f0 (`test_loader_lock_retry`, `test_social`).
**Files** — `dashboard/templates/` (`_reader_header.html`, `_reading_dialog.html`, `index.html`,
`about.html`, `methodology.html`, `daily_archive.html`, `daily_recap.html`), `dashboard/routes/pages.py`,
`dashboard/static/` (`css/about.css`, `css/daily.css`, `css/dashboard.css`, `css/reading.css`,
`js/dashboard.js`, `js/reading.js`, `sw.js`), `README.md`, `tests/`
**Notes** — about.css v5, daily.css v2, dashboard.css v53, dashboard.js v55, shell v80. SEC pages and
base templates are unchanged. Also repairs two tests this branch had broken earlier:
`test_source_links` (its `matchMedia` stub lacked `addEventListener`) and the "Articles/hour" help text.

## 2026-12-26 — Candidate: search stories and names from Topics (dev only)

**What** — With three or more characters, the All tab also searches an offline index of the article
window: related topics by tag overlap on matching articles, FDA device-registry firm names, extracted
company/person/place names with their own document counts, and five recent stories. New
`GET /api/discovery`, `dashboard/discovery.py` and `scripts/build_discovery.py`. No model calls, no
alias expansion, literal phrase matching only.
**Why** — Searching a company found nothing unless it was in a topic name or a selected Now headline.
Most articles have no event cluster, so results say whether each is an article or an event.
**How it was verified** — Candidate only, not deployed or run on real data. `tests/test_discovery.py`,
`test_topic_activity.py` and `test_topic_previews.py` (isolated fixtures), `CHANNEL=chrome node
tests/topics_viewport.mjs`, `node tests/js/topic_activity.mjs`, `node --check` and `git diff --check`
passed. Index build time, size and query latency on the dev slice are not yet measured.
**Files** — `scripts/build_discovery.py`, `dashboard/discovery.py`, `dashboard/routes/api_feed.py`,
`dashboard/templates/index.html`, `dashboard/static/js/dashboard.js`,
`dashboard/static/css/dashboard.css`, `dashboard/static/sw.js`, `tests/test_discovery.py`,
`tests/topics_viewport.mjs`, `docs/discovery-dev.md`
**Notes** — CSS v52, JS v54, shell v79. Nothing schedules the build. Without an index the endpoint
returns 503 and the panel says search is unavailable while topic filtering keeps working, so do not
promote this to production without production index wiring. See `docs/discovery-dev.md`.

## 2026-12-26 — Candidate: say what the topic charts and search cover

**What** — A pinned "Articles per hour · last 24h" legend sits under the Topics tabs, shown only
while sparklines are drawn; each sparkline has a tooltip with its peak. The search field is now
"Topics or Now headlines", and its no-match text points to Source articles.
**Why** — The small charts had no visible time span once scrolled, and a company search finding
nothing did not say that only topic names and selected Now headlines are searched. Search behaviour
is unchanged.
**How it was verified** — Candidate only, not deployed. `CHANNEL=chrome node tests/topics_viewport.mjs`,
`node tests/js/topic_activity.mjs` and `git diff --check` passed.
**Files** — `dashboard/templates/index.html`, `dashboard/static/js/dashboard.js`,
`dashboard/static/css/dashboard.css`, `dashboard/static/sw.js`, `tests/topics_viewport.mjs`
**Notes** — CSS v51, JS v53, shell v78.

## 2026-12-26 — Candidate: Topics explorer and Aa reading settings

**What** — The Topics panel becomes an explorer: All / Following / Trending, a "Breaking out · 3h"
pair with its lead Now headline, 24-hour sparklines per topic, collapsible groups, headline search,
expandable previews with related topics, and Cmd/Ctrl+K. New read-only `GET /api/topic_previews`
serves headlines already chosen for cached public Now briefings (no model calls, no custom pills).
The header theme toggle becomes "Aa" reading settings: Paper / Sepia / Night, serif or sans reading
copy, three text sizes.
**Why** — The panel was a flat list: nothing showed what was moving or why without opening each topic,
and the only reading preference was dark mode.
**How it was verified** — Candidate only, not deployed. `CHANNEL=chrome node tests/topics_viewport.mjs`
(real templates, CSS and JS, stubbed activity and previews, including a frozen snapshot) passed at nine viewport sizes plus
explorer, stale/503 fallback and reading-settings runs at 1280x800, 961x480, 820x502, 390x844 and
320x480. `tests/test_topic_previews.py` and `tests/test_topic_activity.py` passed (16 tests, in-memory
or temporary fixtures), as did `tests/js/topics_layout.mjs`, `topic_activity.mjs`,
`topic_sparkline.mjs`, `node --check` (including `tests/e2e_smoke.mjs`, which was not run), `py_compile`
and `git diff --check`. Not tested against real
briefing data, on a physical touch device, or outside Chrome.
**Files** — `dashboard/routes/api_feed.py`, `dashboard/templates/index.html`,
`dashboard/static/js/dashboard.js`, `dashboard/static/css/dashboard.css`, `dashboard/static/sw.js`,
`tests/topics_viewport.mjs`, `tests/e2e_smoke.mjs`, `tests/js/topic_activity.mjs`,
`tests/test_topic_previews.py`
**Notes** — CSS v50, JS v52, shell v77. Briefing timestamps are naive UTC and are read as such.
Temporal codes map to New (`BROKE_IN_WINDOW`) and Developing (`ONGOING`, `MATERIAL_UPDATE`);
prior-event coverage gets no label. Trends are hidden once the activity snapshot is over 90 minutes
old, except for a snapshot that declares `frozen_preview: true` (static dev data): its windows are
anchored at `generated_at` and the panel labels it "Preview snapshot" with date and time. Previews
read only the public view list and refresh every 15 minutes. Sepia and reading font/size apply to the dashboard only; Night still sets `gdelt-dark` site-wide.

## 2026-12-26 — Candidate: compact Topics sheet stays in the viewport, with topic search

**What** — At widths up to 60rem the Topics sheet stays fixed and scrolls as a whole, with a pinned
"Find a topic" field and Close button. On screens up to 32rem tall it covers the masthead. Desktop
gains the same search field. Typing in it scrolls the list back to the first match. The resizer's
initial `aria-valuemin` now matches the 272px runtime minimum. The sheet now closes when keyboard focus leaves it, and the
"↑ Topics" / skip-to-topics links no longer close the sheet they just opened.
**Why** — On live at 820x502 and 820x512 the short-height rule made `#topics` static
(x=-286, y=1321) instead of fixed, so opening Topics showed nothing; 513px tall was fine.
**How it was verified** — Candidate only, not deployed. `CHANNEL=chrome node tests/topics_viewport.mjs`
(real templates, CSS and JS, all requests served locally or stubbed, 36 synthetic topics) passed at
820x502, 820x512, 820x513, 960x400, 390x844, 568x320 and 320x480, plus desktop 961x480 and 961x700.
`node --check dashboard/static/js/dashboard.js` and `git diff --check` passed.
`node tests/js/topics_layout.mjs` passed after updating its stale 240px minimum to the runtime
272px and covering snap-to-collapse (it failed on the base commit 182b5f0). Not tested on a physical touch device or with an on-screen keyboard.
**Files** — `dashboard/static/css/dashboard.css`, `dashboard/static/js/dashboard.js`,
`dashboard/templates/index.html`, `dashboard/static/sw.js`, `tests/topics_viewport.mjs`,
`tests/js/topics_layout.mjs`
**Notes** — CSS v49, JS v51, service-worker shell v76.

## 2026-12-26 — Story-aware Now briefings, connected `/event/` pages, roundup cleanup & full-width Radar

**What** — Implement Milestones B–D of the story-aware briefings architecture plus two
quality/layout polish fixes:
1. **Durable publication history (`pipeline/story_memory.py` → `data/story_memory.db`):**
   Separate versioned SQLite WAL store outside `graph_schema.replace_graph` indexing
   published Now + Daily editions (`editions`, `published_claims`, `evidence`, `connections`,
   `story_context_sidecar`). Works 100% press-only when `public_feeds.db` is absent, and
   `pipeline/graph_derive.py::build_graph` refuses to overwrite a valid graph with an empty
   build. Enforces strict `cutoff_at` freeze (zero lookahead), wire/syndication collapse,
   trailing publisher-chrome stripping, non-geographic subject anchor checks, identifier/title
   and geographic scope checks, and legal/diplomatic state preservation.
2. **Digest-gated story-aware `Now` enrichment (`dashboard/story_context.py`,
   `dashboard/routes/api_briefing.py`, `dashboard/routes/pages.py`):** Controlled by
   `GDELT_STORY_CONTEXT_MODE=off|shadow|on` (or `data/.story_context.json`, default `off`)
   and `GDELT_STORY_CONTEXT_VIEWS=global,public-health`. `briefing_cache.briefing` always
   preserves the plain baseline; validated enrichments live in `story_context_sidecar` keyed
   by `edition_digest` so disabling serves plain baseline immediately even on warm caches.
   Zero extra LLM calls by default (`GDELT_STORY_CONTEXT_LLM=0`).
3. **Connected `/event/<cluster_id>` pages (`dashboard/event_context.py`,
   `dashboard/templates/event_detail.html`, `dashboard/static/css/event_detail.css?v=4`):**
   Bounded read-only `load_related_events()` renders a compact bidirectional **Related events**
   section only when verified live/archived targets exist, preserving `?from=<view>`.
4. **Multi-topic roundup demotion & collapsed-sidebar Radar width:** Demotes multi-story
   digest articles (e.g. NPR *Up First* `. And, ` / `/up-first`) in
   `pipeline/build_clusters.py::rep_score`, `pipeline/event_timeline.py`, and `/event/`
   display titles; removes the `66ch` cap on `.radar-list`/`.radar-sub`/`.radar-foot`/
   `.radar-teaser` when Topics is collapsed (`dashboard.css?v=48`, `sw.js` `v75`).

**Why** — Readers needed direct in-sentence links from today's `Now` developments to
earlier coverage and bidirectional navigation between related `/event/` pages without
hallucinated links or warm-cache rollback risk; NPR *Up First* roundups were also leaking
unrelated stories (e.g., U.S. holiday travel) into single-event titles and day timelines,
and Under the Radar stayed narrow when the Topics sidebar was collapsed.

**How it was verified** — Added `tests/test_story_aware_briefings.py` covering graph-rebuild
survival, zero-lookahead cutoff, syndication collapse, negative controls (geo-only, outlet
chrome, S10462 title mismatch, FDA actions, stale 2022/2023 dates, self-links, dead targets),
shadow/on/off digest gating, strict validator rejection, byte-for-byte Python SSR vs
`markdown.js` parity, bidirectional `/event/` rendering, and roundup demotion (`153 passed`
across briefing/temporality/SSR/radar suites). Staged and visually verified on dev `:8016`
against 729 real historical editions (`$0` LLM cost), then promoted to prod `:8015` under
`deploy_guard.ps1`.

**Files** — `pipeline/story_memory.py`, `pipeline/graph_derive.py`,
`pipeline/build_clusters.py`, `pipeline/event_timeline.py`, `dashboard/story_context.py`,
`dashboard/event_context.py`, `dashboard/routes/api_briefing.py`,
`dashboard/routes/pages.py`, `dashboard/templates/index.html`,
`dashboard/templates/event_detail.html`, `dashboard/static/css/dashboard.css`,
`dashboard/static/css/event_detail.css`, `dashboard/static/sw.js`,
`tests/test_story_aware_briefings.py`, `CHANGELOG.md`.

**Notes** — Instant zero-restart rollback of inline story context on prod: remove
`data/.story_context.json` (or set `{"mode": "off"}`).

## 2026-12-26 — Deep-link Bluesky Under the Radar posts directly to `/?tab=radar`

**What** — Update `pipeline/radar_social.py::build_root_post` so both the rich-text facet
URI and the external preview card URI point to `https://gdeltmonitor.com/?tab=radar` (keeping
the visible `gdeltmonitor.com` label and per-reply evidence/source links unchanged), and add
first-paint SSR + client `?tab=radar` deep-link support across `dashboard/routes/pages.py`,
`dashboard/templates/index.html`, `dashboard/static/js/dashboard.js?v=50`, and
`dashboard/static/sw.js` (`gdelt-shell-v74`). Supports global (`/?tab=radar`) and curated
topics (`/?view=public-health&tab=radar`), preserves unrelated query params, hash, and
`history.state` on tab switches via `history.replaceState`, cleans unsupported/invalid `tab`
params back to Main Stories, keeps ordinary `/` visits on Main Stories, and avoids duplicate
`/api/radar` fetches on cold load and `popstate`.

**Why** — Bluesky Under the Radar root posts previously linked to `/`, dropping readers onto
Main Stories instead of the Under the Radar tab they clicked through to read.

**How it was verified** — Added failing-first regression assertions in
`tests/test_radar_social.py`, `tests/test_ssr_server.py`, `tests/js/offline_home.mjs`, and
new `tests/js/radar_deeplink.mjs` (4 failed before; 59/59 targeted pytest + all JS checks
green after), inspected fake Bluesky root facet + embed URIs offline (no live test post),
and verified cold load, topic deep link, ordinary `/`, empty/503/unsupported states,
keyboard nav, `popstate`, desktop `1440×900` and mobile `375×812` in Playwright against an
isolated local Flask server with synthetic fixtures.

**Files** — `pipeline/radar_social.py`, `dashboard/routes/pages.py`,
`dashboard/templates/index.html`, `dashboard/static/js/dashboard.js`,
`dashboard/static/sw.js`, `tests/test_radar_social.py`, `tests/test_ssr_server.py`,
`tests/test_briefing_decoupling.py`, `tests/js/offline_home.mjs`,
`tests/js/radar_deeplink.mjs`, `CHANGELOG.md`.

**Notes** — Historical Bluesky root posts carrying only `/` remain unchanged (ordinary `/`
visits are not redirected). Dashboard `?tab=radar` support is deployed before/with the
updated publisher; rollback reverts `pipeline/radar_social.py` first while keeping reader
`?tab=radar` support active.

## 2026-12-26 — Elevate Under the Radar to a sticky tab with live count & add Daily Recap date badge

**What** — Promote Under the Radar from a side pane/vertical rail to a peer tab inside the
sticky `#briefingTabs` bar (`Main Stories` | `Under the Radar · N` | `Daily Recap · Dec 25`
+ `Articles ↓`), giving desktop a clean 2-column Tufte layout (`66ch` reading column +
collapsible `Topics` sidebar) and making Under the Radar 1 tap away on mobile (`Radar · N`
/ `Recap · Dec 25` below `30rem` so all four controls fit on a single 45px row on 375px
screens). Adds a subtle 1-line discovery teaser at the bottom of `Main Stories` when niche
stories are present, preserves the active `Under the Radar` tab when hopping curated topics,
shows `Topics · <Active Topic>` on the mobile header button, and surfaces the latest
completed UTC Daily Recap date (`Dec 25`) via SSR (`pages._latest_daily_tab_date`) and
client topic switching (`dashboard.css?v=47`, `dashboard.js?v=49`, `sw.js` `v73`).

**Why** — A 3-column desktop squeeze (`Main Stories` + `Under the Radar` rail + `Topics`)
and mobile burial of Under the Radar below the briefing hurt readability and discovery, and
the `Daily Recap` tab needed an explicit date badge so readers immediately see it covers
the previous completed UTC day.

**How it was verified** — Updated `tests/test_ssr_server.py` and `tests/js/radar_pane.mjs`;
full offline pytest suite (`144 passed`) + `radar_pane.mjs` + `node --check` green;
Playwright visual and geometry checks on dev `:8016` at both `1440×900` and `375×812`
(single-line 45px mobile tab bar, 0px sticky header dock gap), then deployed and verified
live over HTTPS on `gdeltmonitor.com`.

**Files** — `dashboard/routes/pages.py`, `dashboard/templates/index.html`,
`dashboard/static/css/dashboard.css`, `dashboard/static/js/dashboard.js`,
`dashboard/static/sw.js`, `tests/test_ssr_server.py`, `tests/js/radar_pane.mjs`,
`CHANGELOG.md`.

## 2026-12-26 — Prominent live date/time dateline in sticky header

**What** — Add a live editorial date/time pill (`#headerClock` with semantic `<time>` +
secondary UTC/local reference) right inside the sticky dashboard `<header>`
(`dashboard/templates/index.html`, `dashboard/routes/pages.py`, `dashboard.css?v=46`,
`dashboard.js?v=48`, `sw.js` `v72`). Defaults to the reader's browser local timezone (or
saved `#clockTz`) with UTC shown alongside; clicking toggles primary display between local
time and UTC, and SSR seeds the current UTC dateline so there is zero layout shift. On
compact/mobile screens it docks neatly as a full-width dateline strip inside the sticky
header while `ResizeObserver` keeps the sticky tab bar flush underneath.

**Why** — Temporal badges (`NEW`, `ONGOING · SINCE MMM DD`) and UTC Daily Recaps are much
easier to orient against when the current date, local time, and UTC time stay visibly
anchored in the masthead.

**How it was verified** — Full offline pytest suite (`144 passed`), `tests/js/radar_pane.mjs`,
`node --check`, and live HTTPS verification on `gdeltmonitor.com`.

**Files** — `dashboard/routes/pages.py`, `dashboard/templates/index.html`,
`dashboard/static/css/dashboard.css`, `dashboard/static/js/dashboard.js`,
`dashboard/static/sw.js`, `CHANGELOG.md`.

## 2026-12-26 — Sticky Main Stories / Daily Recap tab bar

**What** — Make `.coverage-nav` (`Main Stories` / `Daily Recap` / `Articles ↓`) sticky
directly beneath the sticky `<header>` (`top: var(--header-h)`, `z-index: 40`), driven by a
`ResizeObserver`-synced `--header-h` / `--sticky-bar-h` measurement in `dashboard.js?v=47`
(`dashboard.css?v=45`, `sw.js` `v71`). Clicking `Main Stories` or `Daily Recap` while
scrolled down smoothly returns to the top of the briefing panel, and `.time-pills` /
collapsed `.radar-pane` dock cleanly below the combined sticky bar.

**Why** — Readers scrolling down a briefing or article list had to scroll back to the top
to switch between Main Stories and Daily Recap.

**How it was verified** — Full offline pytest suite (`144 passed`), `node --check`,
`tests/js/radar_pane.mjs`, and live HTTPS verification on `gdeltmonitor.com`.

**Files** — `dashboard/static/css/dashboard.css`, `dashboard/static/js/dashboard.js`,
`dashboard/templates/index.html`, `dashboard/static/sw.js`, `CHANGELOG.md`.

## 2026-12-26 — Viewport-centered site-wide loading indicator

**What** — Add a viewport-centered translucent Tufte loading pill (`#globalLoader` in
`dashboard/templates/base.html` and `dashboard/static/css/base.css?v=3`, `dashboard.js?v=46`,
`sw.js` `v70`) using a semantic native indeterminate `<progress class="loading-spinner">`
with a conic-gradient brand trail, `background-clip: border-area` + Firefox `mask-image`
fallback, `forced-colors` support, and `prefers-reduced-motion` pacing. Automatically
triggers after a short delay (120–220ms, avoiding flickers on instant loads) on same-origin
page navigations (e.g. clicking temporal badges to `/event/<id>`, `/daily/<date>`, or
`/sec-analysis`), form submits, and user-initiated dashboard article/Daily Recap fetches,
staying dead-center in the user's current viewport regardless of scroll position and
clearing cleanly on `pageshow` (bfcache).

**Why** — When DuckDB or server responses took 1–4 seconds after clicking a link or topic,
readers had no clear mid-viewport confirmation that their click registered.

**How it was verified** — Full offline pytest suite (`144 passed`), `node --check` on
`dashboard.js`/`markdown.js`/`sw.js`, `tests/js/radar_pane.mjs`, and live HTTPS check on
`/`, `/daily/2026-12-25`, `/static/css/base.css?v=3`, and `/sw.js`.

**Files** — `dashboard/static/css/base.css`, `dashboard/templates/base.html`,
`dashboard/static/js/dashboard.js`, `dashboard/templates/index.html`,
`dashboard/static/sw.js`, `CHANGELOG.md`.

## 2026-12-26 — Daily Recap New vs Still developing sections, carryover detection, and Radar Bluesky sys.path fix

**What** — Three reliability and editorial upgrades across Daily Recap and scheduled prewarm:
1. **Two-section Daily Recap layout (`dashboard/briefing_evidence.py::organize_daily_sections`,
   `dashboard/briefing.py::_build_daily_prompt`, `dashboard/routes/api_briefing.py`):**
   Pre-groups selected stories by server-owned temporality and deterministically organizes
   Daily Recaps into executive summary (+ optional grounded `**Desk note:**`),
   `### New on <MMM DD>`, `### Still developing`, and `**What to watch:**`, with a sharper
   dry-witted editorial register, anti-AI-filler bans, bold em-dash normalization
   (`- **Label** —`), and strengthened `not_news` filtering in `_select_events`.
2. **Zero-LLM prior-day carryover detection (`dashboard/briefing.py::_annotate_daily_carryover`,
   `_annotate_prev_weekday_carryover`):** Flags syndicated next-morning reprints using
   token novelty vs prior-day cluster members (strictly `<= end_ts`) plus a morning-after
   previous-weekday anchor check (e.g., catching Friday print editions leading with
   `"told NBC News on Thursday"`), preventing prior-day announcements from leading the next
   day's recap or fabricating fake "reiterations".
3. **Under the Radar Bluesky Task Scheduler fix (`pipeline/prewarm_briefings.py`):** Adds
   `_REPO_ROOT` to `sys.path` at import time alongside `_DASH_DIR` so scheduled runs no
   longer hit `No module named 'pipeline'` when importing `pipeline.radar_social`.

**Why** — Scheduled `03:17 EST` prewarm refreshed all 20 Radar views then silently skipped
Bluesky publishing due to missing repo root on `sys.path`; live Dec 25 Daily Recap testing
showed flat bullet walls were harder to scan and syndicated Dec 24 reprints could lead the
Dec 25 recap.

**How it was verified** — Full offline pytest suite (`144 passed`, including unit tests for
`organize_daily_sections`, `_annotate_daily_carryover`, `_annotate_prev_weekday_carryover`,
`_normalize_daily`, and `prewarm_briefings._REPO_ROOT`); verified real Dec 25 generation on
dev `:8016` (both Dec 24 export-control reprints flagged `carryover=True` and dropped);
deployed to prod `:8015` + dev `:8016`, backfilled recent cached Daily Recaps into two
sections at $0, and confirmed live Under the Radar Bluesky thread publication.

**Files** — `pipeline/prewarm_briefings.py`, `dashboard/briefing.py`,
`dashboard/briefing_evidence.py`, `dashboard/routes/api_briefing.py`,
`tests/test_temporality_and_graph.py`, `CHANGELOG.md`.

## 2026-12-26 — Archive-safe temporality badges and clickable /event/ links in Daily Recap

**What** — Add the same server-owned temporal terminology (`NEW`, `ONGOING`,
`ONGOING · SINCE MMM DD`, `REPORTED MMM DD`), clickable `/event/<cluster_id>` pills,
and plain-English hover cards to Daily Recap (both the Daily Recap tab on `/` and
standalone `/daily/<date>` archive pages) with zero extra LLM calls. Anchors all
Daily Recap temporal labels, hover cards, and `event_day_summaries` progressions
(`max_day=recap_date`) to the closed UTC day `recap_date` so archived recaps stay
accurate weeks later and never leak future developments or relative words like "today".
Moves `.temporal-badge` styles into `base.css?v=2` (`dashboard.css?v=44`, `sw.js` `v69`)
so standalone `/daily/<date>` pages render identical pills and below-pill hover cards.

**Why** — Daily Recap previously rendered bare bullets with external article links and no
distinction between stories that broke on that UTC day versus multi-day continuing events,
leaving a terminology and event-navigation gap between Main Stories and Daily Recap.

**How it was verified** — Added `test_daily_recap_temporality_badges_archive_safe_and_event_links`
in `tests/test_temporality_and_graph.py`; full offline pytest suite (`144 passed`) +
`tests/js/radar_pane.mjs` + `node --check` green; backfilled recent cached Daily Recaps
deterministically at $0 and verified live on `https://gdeltmonitor.com/api/daily` and
`/daily/<date>`.

**Files** — `dashboard/briefing_evidence.py`, `dashboard/routes/api_briefing.py`,
`pipeline/event_timeline.py`, `dashboard/static/css/base.css`,
`dashboard/static/css/dashboard.css`, `dashboard/templates/base.html`,
`dashboard/templates/index.html`, `dashboard/static/sw.js`,
`tests/test_temporality_and_graph.py`, `CHANGELOG.md`.

## 2026-12-26 — Graduate Under the Radar to all 20 curated views & add container-adaptive Topics sidebar

**What** — Expand `UNDER_THE_RADAR_VIEWS` and `prewarm_briefings.RADAR_VIEWS` from the
6-view pilot to all 20 curated views (`""` + all 19 `tag_match` views; ~\$0.016/day on
Venice Private `gpt-oss-120b`), remove the "Pilot" banner and per-topic `Pilot` badges,
and make the resizable Topics sidebar adapt cleanly via CSS container queries
(`container: topics / inline-size`), wrapping `.view-pill-name` cleanly without vertical
row overlap, raising the narrowest open width to `17rem`, and snapping to collapsed when
dragged past `13.5rem` (`dashboard.css?v=43`, `dashboard.js?v=45`, `sw.js` `v68`).

**Why** — Under the Radar proved useful enough across beats to graduate everywhere without
pilot chrome, and narrowing the Topics sidebar previously crushed `Pilot` vertically and
overlapped multi-line topic names.

**How it was verified** — Full offline pytest suite (`test_ssr_server.py`,
`test_radar_editorial.py`, `test_radar_social.py`, `test_event_timeline.py`,
`test_temporality_and_graph.py`, `test_briefing_evidence.py`, `test_briefing_now_routes.py`,
`test_daily_bounds.py`, `test_public_feeds.py`) + `tests/js/radar_pane.mjs` green, staged on
dev `:8016`, and deployed to prod `:8015`.

**Files** — `dashboard/views.py`, `pipeline/prewarm_briefings.py`, `dashboard/templates/index.html`,
`dashboard/static/css/dashboard.css`, `dashboard/static/js/dashboard.js`, `dashboard/static/sw.js`,
`tests/test_ssr_server.py`, `tests/test_radar_editorial.py`, `CHANGELOG.md`.

## 2026-12-26 — Four-timestamp temporality, upgraded /event/ page, two-tier day-by-day sequences, and sticky PWA header

**What** — Promoted four reader-facing upgrades to production (`:8015`, keeping the `/dossier`
KG debug page gated off behind `GDELT_ENABLE_DOSSIER=1`):
1. **Four-timestamp event temporality (`dashboard/briefing_evidence.py`, `dashboard/routes/api_briefing.py`,
   `dashboard/routes/pages.py`, `dashboard/static/js/markdown.js`):** Anchors consolidation to
   `CURRENT TIME` UTC plus per-article crawl dates and extracts `event_date`, `event_date_evidence`,
   and `coverage_role` inside the existing consolidation call (zero extra LLM calls). Adds
   server-owned `PRIOR_EVENT_COVERAGE`, strict 24h cap for `NEW` (even on widened 72h quiet
   views), future-date rejection, weekday-consistency validation, `first_seen` clamping on
   ongoing clusters, and honest `REPORTED MMM DD` badges for static singletons. Renders every
   temporal badge as a clickable pill linking to `/event/<cluster_id>` (or source article) with a
   clean below-pill Tufte hover card explaining what is happening on that specific story.
2. **Upgraded `/event/<cluster_id>` intelligence page (`dashboard/event_context.py`,
   `dashboard/routes/pages.py`, `dashboard/templates/event_detail.html`,
   `dashboard/static/css/event_detail.css`):** Moves the event page onto `base.html` (unified
   light/dark Tufte theme + smart back-link to originating topic), adds verified Summary from
   `briefing_cache`, optional Authoritative Official Record callout from `knowledge_graph.db`,
   clickable daily coverage bar chart, story milestones, outlet filter chips, chronological/latest
   sort toggle, keyword filter, and accessible native `<details>` day accordions with `gal_recent`
   excerpts.
3. **Two-tier "How It Unfolded" day-by-day sequence (`pipeline/event_timeline.py`,
   `dashboard/models.py::event_day_summaries`):** Tier 1 computes a deterministic novel-sentence
   highlight per day at \$0 for every multi-day event; Tier 2 stores frozen append-only 1-sentence
   AI progressions per `(cluster_id, day_iso)` in `users.db` (past days frozen forever and passed
   as context so later days state only what shifted or honestly mark `Continued`, ~\$0.05–\$0.10/mo).
   Latest AI progressions also feed straight back into briefing badge hover cards.
4. **Sticky header, mid-scroll Topics sheet, and PWA spacing (`dashboard/static/css/base.css`,
   `dashboard/static/css/dashboard.css`, `dashboard/static/js/dashboard.js`, `sw.js` `v66`):**
   Sticky masthead with extra `@media (display-mode: standalone)` + `env(safe-area-inset-top)`
   breathing room; mid-scroll `Topics` button opens a viewport-docked sheet directly below the
   sticky bar on compact/PWA viewports and keeps the desktop Topics rail/tab traveling with scroll.
5. **Derived knowledge graph prototype (`pipeline/graph_schema.py`, `pipeline/graph_derive.py`,
   `dashboard/routes/dossier.py`, `dashboard/templates/dossier.html`):** Joins `public_feeds.db`
   with GDELT press via deterministic exact-CVE links, topic-scoped local Ollama embeddings
   (`nomic-embed-text:v1.5`), and one batched Venice Private verifier call into
   `data/knowledge_graph.db` (dev read-only against prod 14d data: 5/5 converged storylines, 0 false
   positives, 18 uncovered primary actions in 35.8s), served read-only at `/dossier` and `/api/dossier`.

**Why** — Solve the recurring temporal mismatch (prior-day events and 65h widened-window stories
being stamped `NEW`), turn bare `/event/<id>` link lists into real chronological story dossiers
with day-by-day progression arcs, keep topic navigation accessible mid-scroll in PWA/mobile, and
validate cross-source primary+press linking before deciding what to promote to production.

**How it was verified** — `144/144` offline pytest tests pass (including `tests/test_temporality_and_graph.py`
and `tests/test_event_timeline.py`), JS syntax checks green (`dashboard.js`, `markdown.js`, `sw.js`),
and live dev `:8016` verification across 20 cached `Now` views, 12 multi-day AI timeline clusters
(46 frozen days), `/event/` SSR checks, and `/api/dossier` (prod `:8015` verified untouched at `200`).

**Files** — `pipeline/graph_schema.py`, `pipeline/graph_derive.py`, `pipeline/event_timeline.py`,
`dashboard/app.py`, `dashboard/models.py`, `dashboard/event_context.py`,
`dashboard/briefing_evidence.py`, `dashboard/briefing_entailment.py`,
`dashboard/routes/api_briefing.py`, `dashboard/routes/pages.py`, `dashboard/routes/dossier.py`,
`dashboard/templates/index.html`, `dashboard/templates/event_detail.html`,
`dashboard/templates/dossier.html`, `dashboard/static/css/base.css`,
`dashboard/static/css/dashboard.css`, `dashboard/static/css/event_detail.css`,
`dashboard/static/js/dashboard.js`, `dashboard/static/js/markdown.js`, `dashboard/static/sw.js`,
`tests/test_temporality_and_graph.py`, `tests/test_event_timeline.py`,
`docs/EVOLVING-INTELLIGENCE-GRAPH.md`, `CHANGELOG.md`.

## 2026-12-25 — Drop securityfocus.com stubs and tighten radar Bluesky cross-view dedup

**What** — Add `securityfocus.com` (`PSIRT.COM`) to `radar_discovery.STUB_DOMAINS`
so boilerplate CVE directory stubs are dropped deterministically, and switch
`radar_social._is_near_dup` to an overlap coefficient (`>= 0.65`, min 4 shared
tokens) so asymmetric-length headlines for the same event deduplicate across
views.

**Why** — The first live Under the Radar Bluesky thread surfaced one bare
`PSIRT.COM` CVE stub and two cross-view Kinshasa flood headlines whose length
difference kept Jaccard just under 0.65.

**How it was verified** — Regression tests added to `tests/test_daily_bounds.py`
and `tests/test_radar_social.py`; full focused radar/social/public-feeds pytest
suite green.

**Files** — `dashboard/radar_discovery.py`, `pipeline/radar_social.py`,
`tests/test_daily_bounds.py`, `tests/test_radar_social.py`, `CHANGELOG.md`.

## 2026-12-25 — Publish grouped Under the Radar Bluesky threads and document public feeds

**What** — Add `pipeline/radar_social.py` to publish one grouped Bluesky thread
per 6h Under the Radar editorial cycle (root post listing crisp one-line hooks
for top stories across specialist beats + `+N more in thread ↓`, followed by 1
reply per unique new editorial pick across the 6 pilot views, deduped across
views and against the trailing 72h in `data/social.db`, max 18 picks/thread and
3h cooldown), wired non-fatally into `pipeline/prewarm_briefings.py` (prod
`:8015` only). Also add `docs/PUBLIC-FEEDS.md` documenting the new 5-source
official public feeds sidecar (`data/public_feeds.db`) for future wiring.

**Why** — Posting every niche story individually would 3–4× `@gdeltmonitor.com`
volume and crowd out Main Stories; a single 6h thread surfaces every unique
niche pick cleanly in one feed entry with clickable facets and external cards.

**How it was verified** — Offline unit tests (`tests/test_radar_social.py`)
verifying UTF-8 facet byte offsets, 300-char limit, cross-view and repeat
dedup, and ATProto `reply.{root,parent}` chaining; plus full prewarm and public
feeds test suites.

**Files** — `pipeline/radar_social.py`, `pipeline/prewarm_briefings.py`,
`tests/test_radar_social.py`, `docs/PUBLIC-FEEDS.md`, `CHANGELOG.md`.

## 2026-12-25 — Add isolated 5-source official public feeds ingestion pipeline

**What** — Add an isolated SQLite sidecar (`data/public_feeds.db`, WAL mode) and
ingestion pipeline (`pipeline/public_feeds_schema.py`,
`pipeline/public_feeds_ingest.py`, `scripts/register_public_feeds_task.ps1`) for
five free, zero-auth official sources: CISA KEV, Federal Register (9 monitored
agencies, boilerplate PRA/meeting notices filtered), WHO Disease Outbreak News,
GitHub Security Advisories (reviewed high/critical), and CDC Health Alert
Network. Backend ingestion only — zero frontend, DuckDB, LLM, or Bluesky changes.

**Why** — GDELT GAL is a mainstream press crawler with structural blind spots in
primary regulatory notices, actively exploited vulnerabilities, and public
health alerts (e.g. `oss-vulnerabilities` averaged only 1–6 real GDELT articles
per day). Storing official records in an isolated sidecar like `sec.db` lets us
measure signal quality without touching `GDELT-Ingest` or DuckDB locks.

**How it was verified** — 7 offline unit tests (`tests/test_public_feeds.py`)
covering all 5 normalizers, curated topic mapping, HTTPS validation,
idempotent upserts (`first_seen_at` preserved), and per-source error isolation;
plus two-pass live ingestion against all 5 upstream APIs verifying idempotency
and cleaned summaries.

**Files** — `pipeline/public_feeds_schema.py`, `pipeline/public_feeds_ingest.py`,
`scripts/register_public_feeds_task.ps1`, `tests/test_public_feeds.py`,
`CHANGELOG.md`.

## 2026-12-25 — Polish Under the Radar pilot and add cached editorial stage

**What** — Fix non-pilot single-column grid layout when `#radarPane` is hidden,
add in-process discovery caching and Main Stories exclusion to `/api/radar`,
harden client fetch cancellation/URL validation/external links, update sidebar
copy to "Niche developments Main Stories may have missed", add a worker-only
editorial stage (`dashboard/radar_editorial.py` + SQLite `radar_cache` +
`POST /api/radar`), and wire the 6 pilot views into
`pipeline/prewarm_briefings.py` on the 6h cadence.

**Why** — Non-pilot views retained an empty second grid column; uncached
per-request DuckDB scans ran on every homepage load and could repeat Main
Stories; rapid topic switching had no request cancellation; and Sidd wanted to
compare editorialized 0-3 picks (with concrete "why" lines) against raw
discovery on dev before deciding on production rollout.

**How it was verified** — Offline pytest (`test_radar_editorial.py`,
`test_daily_bounds.py`, `test_ssr_server.py`), `node --check` on
`dashboard.js`/`sw.js`, and JS unit tests (`tests/js/radar_pane.mjs`,
`topics_layout.mjs`, `daily_tabs.mjs`).

**Files** — `dashboard/radar_editorial.py`, `dashboard/routes/api_radar.py`,
`pipeline/prewarm_briefings.py`, `dashboard/models.py`,
`dashboard/templates/index.html`, `dashboard/static/css/dashboard.css`,
`dashboard/static/js/dashboard.js`, `dashboard/static/sw.js`,
`tests/test_radar_editorial.py`, `tests/js/radar_pane.mjs`, `CHANGELOG.md`.

**Notes** — `GET /api/radar` never calls an LLM. It serves fresh cached
editorial picks from `radar_cache` (zero DuckDB work) or falls back to cached
discovery (`?mode=discovery` forces discovery for side-by-side review).
`POST /api/radar` requires `X-GDELT-Briefing-Token` and closes DuckDB before
the model call.

## 2026-12-25 — Add two-column Under the Radar pane beside Main Stories

**What** — Split the Now card into a two-column grid: the AI briefing blurb on
the left, an "Under the radar" pane on the right (pilot views only). The pane
collapses to its header (remembered via localStorage) and is served by a new
read-only `/api/radar` endpoint backed by deterministic discovery.

**Why** — The lane should surface niche developments beside — not hidden below —
the main briefing. The endpoint is read-only and deterministic, so a reader page
visit makes no model call; the editorial stage will later replace the top-N
discovery picks with curated 0–3 cards.

**How it was verified** — 57 offline tests pass (SSR pane gating for pilot and
non-pilot views, `/api/radar` 404 for non-pilot), plus node --check and the Daily
tabs / Topics layout JS checks.

**Files** — dashboard/templates/index.html, dashboard/static/css/dashboard.css,
dashboard/static/js/dashboard.js, dashboard/static/sw.js, dashboard/app.py,
dashboard/routes/api_radar.py, tests/test_ssr_server.py.

**Notes** — The pane shows top-3 discovery candidates, uncurated, until the
editorial stage lands; it can therefore overlap a Main Story for now. The topics
sidebar collapse (›/‹ + drag-resize + persistence) is unchanged.

## 2026-12-25 — Add near-duplicate dedup and junk filter to Under the Radar discovery

**What** — Collapse near-duplicate wire copies (title-token Jaccard) into one
representative, drop aggregator/hub pages and stale recrawls (>30-day
published/crawl gap), and exclude stories that match a chosen Main Story by
title. Adds `diagnose()` (kept + dropped with reasons) and records `published_at`.

**Why** — The first live replay returned 12 copies of the same "Trump chip bill"
story as separate unclustered singletons, plus recrawled tourism/evergreen junk
in Global. Paying the editorial stage to read 12 copies of one story would be
waste; the junk would crowd out real specialist developments.

**How it was verified** — 53 offline tests pass, including new cases for wire-copy
collapse, aggregator drop, stale recrawl, GDELT date-lag keep (10-day gap), and
Main-title exclusion. Live 24h replay across all six views: Global dropped 29
(22 stale, 3 aggregator, 4 covered), Semiconductors dropped 18 (13 same-as-Main).

**Files** — dashboard/radar_discovery.py, tests/test_daily_bounds.py.

**Notes** — `_same_report` (wire_fingerprint) is tuned for within-cluster members
(0.8 exact-title gate) and is too strict for cross-outlet headline variants, so
the candidate pool uses a lenient title-token Jaccard instead. GDELT's
`published_at` field lags real news by 1–2 weeks, so the stale threshold is 30
days, not 7. "Same event, different headline phrasing" (e.g. 8 phrasings of the
chip-export bill) still fragments — that is semantic event identity and belongs
to the editorial/model stage, not deterministic retrieval.

## 2026-12-25 — Mark Under the Radar pilot views and prepare discovery replay

**What** — Rename Latest to Main Stories and mark Global, Semiconductors,
Cybersecurity, Open Source Vulnerabilities, Public Health, and Supply Chain
Alerts as pilot views. Add read-only alternate discovery and history replay.

**Why** — An importance-ranked shortlist can omit worthwhile specialist or
local developments before the editor sees them.

**How it was verified** — 48 focused offline tests and the Daily tab and
Topics layout JavaScript checks passed. Fixtures cover all six initial
dashboard markers, a non-pilot view, topic filtering, time bounds, exclusion
of a Main Stories link, and history replay without future records.

**Notes** — The badge identifies the pilot scope. A reader-facing Under the
Radar tab and scheduled editorial generation require the replay quality gate.

## 2026-12-24 — Keep published Bluesky evidence links available

**What** — Use the saved publication's evidence when the live event lookup
cannot return it. If the event library is briefly unavailable and there is
no published evidence, return a retryable 503 instead of a false 404.

**Why** — Both posts published after the scanner fix had evidence links
that oscillated between 200 and 404 while the site remained online.

**How it was verified** — 69 focused offline tests passed. The route
fixture confirms that both a busy library and a missing live row can serve
the published snapshot, while a pending candidate is never exposed.

**Files** — `dashboard/routes/pages.py`, `dashboard/social_store.py`,
`dashboard/templates/event_detail.html`, `tests/test_social.py`, `CHANGELOG.md`.

## 2026-12-23 — Collapsible, resizable Topics sidebar

**What** — Add a collapse button to the Topics panel, a slim right-edge
Topics tab to reopen it, and a draggable divider between the main area and
Topics. Width and collapsed state persist in localStorage; desktop only.
When Topics is collapsed the page body expands to the full viewport width
and the main area — including briefing prose, no longer capped at 66ch —
fills it (only the top nav reserves room for the reveal tab).

**Why** — On desktop the Topics sidebar is fixed at 23rem; readers wanted
more reading width for briefings/articles and control over the split.

**How it was verified** — `tests/js/topics_layout.mjs` exercises initial
values, collapse/reveal focus and aria state, keyboard resize (arrows,
Home/End), pointer drag and clamping, double-click reset, narrow-container
clamping without losing preference, and stored-state restore. Browser checks
on desktop confirm drag/collapse/persist and unchanged mobile Topics menu.
Dashboard CSS v36, JS v39, service worker v60.

**Files** — `dashboard/templates/index.html`,
`dashboard/static/css/dashboard.css`, `dashboard/static/js/dashboard.js`,
`dashboard/static/sw.js`, `tests/js/topics_layout.mjs`.

**Notes** — Resizer is `role=separator` with keyboard support; width is
clamped to 15–34rem while leaving at least 28rem for the main column. Mobile
(<60rem) keeps its existing header Topics menu untouched.

## 2026-12-23 — Keep the latest available Daily Recap and show its next update

**What** — Keep the latest available global Daily Recap visible when the
previous UTC day is not ready yet, and show a pending notice with the next
scheduled prewarm time. `/api/daily` now returns `next_prewarm_at`; the Daily
tab adds a `dailyRecapNotice` line; dashboard JS is v38 and the service worker
v57.

**Why** — A failed global Daily generation on 2026-12-23 left global's newest
ready recap at 2026-12-22. The page fell to "no recap yet" instead of showing
that available day and telling readers when the next attempt runs.

**How it was verified** — `node tests/js/daily_tabs.mjs` asserts the pending
notice and reset clearing; `tests/test_daily_recap.py` checks the stamp length.
Offline pytest and JS suites run on the combined release candidate; browser
verification against prod checks fresh and returning contexts.

**Files** — `dashboard/routes/api_briefing.py`, `dashboard/static/js/dashboard.js`,
`dashboard/templates/index.html`, `dashboard/static/sw.js`,
`tests/js/daily_tabs.mjs`, `tests/test_daily_recap.py`.

**Notes** — Builds on the archive view filtering in the entry below.

## 2026-12-24 — Keep Bluesky publishing through a discovery failure

**What** — Scope the tag aggregation to recent active clusters, run approved
publication before discovery, and record the result of each stage even when
the other fails.

**Why** — Discovery exhausted its memory limit 173 times in 246 runs on
December 24 and prevented approved candidates from reaching publication.

**How it was verified** — 30 social tests passed on macOS and in an
isolated Windows checkout using the production interpreter, including
independent stage failures. On synthetic data with 300,000 clusters and 1.5 million
members, both queries returned the same rows with the default memory budget.
At 64 MB the old scan failed and the new query returned all 100 expected rows.

**Files** — `pipeline/social_publisher.py`, `tests/test_social.py`, `CHANGELOG.md`.

## 2026-12-23 — Correct reader guidance, global Daily Recap and offline Home

**What** — Explain briefing windows and schedules, topic review, measured
precision, ranking, search, custom topics, FDA records and reader privacy.
Show requested model names and use the article feed's own dates and domain
counts. Select available recaps by view before limiting dates. Cache only
clean Home navigations as the offline Home page.

**Why** — About supplied fixed scores when measurements were missing.
Briefing help described a single three-hour cadence, and the footer added
overlapping feeds. A newer topic-only date hid the latest global recap, and
visiting a topic could replace offline Home with that topic's HTML.

**How it was verified** — Both navigation failures reproduced in isolated
fixtures before the fixes. Tests now cover topic-only dates, missing cache
rows, archive pagination, filtered navigations, redirects and a late network
response. Offline pytest passed 629 tests with one skip and 36 deselected.
Ruff, JavaScript syntax checks and four focused Node scripts passed.

**Files** — Dashboard briefing and routes, reader templates, About CSS,
dashboard, markdown, portal and search scripts, service worker, Python and
Node regressions, CLAUDE.md and comments in pipeline/pill_eval.py and
pipeline/pill_judge.py.

**Notes** — An omitted archive view lists all topics. An empty view requests
global recaps. Ship dashboard code, templates and assets together and restart
the dashboard for Jinja. Roll back by restoring the previous bundle and
restarting. Gateway routing is configured separately.

## 2026-12-23 — Lead with Latest and Daily Recap on desktop and mobile

**What** — Put the latest briefing and a read-only Daily Recap tab directly
under a compact masthead. Move topics into a desktop sidebar and phone menu,
make charts optional, and open search through Articles. Use a shared globe
icon and lead each browser tab title with the topic or page.

**Why** — On the public dashboard the briefing began 569 px down on desktop
and 1,405 px down on a 390 px phone. The 19 charts added 133 Tab stops.
Selecting a day could leave results collapsed and show `NaNh` as the time
window. Each expanded chart now takes one Tab stop, and choosing a day opens
the matching articles with exact UTC bounds and retains the reader's filters.
Review caught two more access problems. The two Coverage lists could cover
each other, so each now expands in its own row. The mobile header keeps its
links visible until the menu handlers are ready.

**How it was verified** — On isolated fixtures with workers disabled, the
first news paragraph started at 229 px on 1280 × 841 and 197 px on 390 × 754.
Both opening paragraphs fit. Chrome passed all 13 deep-link and chart steps,
including the full Spanish headline at 320 × 754 after delayed briefing
growth. Prose contrast measured 15.79:1 in light mode and 14.10:1 in dark.
Both Coverage lists worked in either opening order at 1280, 390 and 320 px.
At both phone widths, Financials, About and Methodology opened with JavaScript
disabled and with only the dashboard script blocked. Normal reloads upgraded
cached candidates from v52 to v53 and v53 to v54. Playwright, JavaScript
syntax checks and Ruff passed. Offline pytest passed 622 tests with one skip.
Phone checks used Chrome touch emulation.

**Files** — `dashboard/routes/pages.py`, dashboard templates for the base,
index, About, Methodology, event and Daily pages, dashboard CSS, dashboard
and markdown scripts, favicon, app icons, manifest and service worker.
Updated the corresponding Python, Node, Playwright and browser checks in
`tests/`.

**Notes** — Promote the templates and static assets together and restart the
dashboard to invalidate Jinja's template cache. Verify a returning browser
and a fresh one. For rollback restore the complete prior dashboard bundle
and restart the dashboard. No data migration is required.

## 2026-12-23 — Contain the GDELT-Ingest FDA-events native crash

**What** — Run scheduled prune and topic activity refresh before polling
OpenFDA in a child process. The parent keeps the ingest lock, logs the start
and outcome in `ingest.log` and allows up to 180 seconds within the 540-second
cycle target. The child fetches before opening DuckDB, batches each endpoint
into one `MERGE` and lets DuckDB handle checkpointing on its usual schedule.

**Why** — During the 00/06/12/18 local hours on Windows, GDELT-Ingest
reported 3221226505 (`0xC0000409`) in `_duckdb.cp313-win_amd64.pyd`.
New rows and the data version landed, but logging stopped after Tagger. The
native exit bypassed Python exception handling and skipped the cycle tail.
The loaders, matcher and tagger normally close their connections. FDA then
held a separate writer (12 GB limit, two threads) across up to 15 HTTP
requests, ran up to 1,500 individual `INSERT OR REPLACE` operations on
`fda_regulatory_events` and forced a `CHECKPOINT`. Rewriting rows indexed by
ID, date and firm, then checkpointing, is a plausible source of pressure.
The exact Windows failure point is unknown.

**How it was verified** — On Linux with Python 3.13 and DuckDB 1.5.1, the
original writer blocked read-only opens during 15 of 15 mocked requests per
poll. The child’s fetch path blocked zero. Each identical replay changed
1,500 row IDs before the fix and zero after it. All 13 offline FDA tests
passed. An abrupt exit and a timeout during an uncommitted write both left
pruned data, a published topic snapshot, a completion log and a released PID
lock. The next poll succeeded in both cases. A mocked poll with 0, 100 and
200 records across the endpoints now reports zero errors instead of three.
The pager stops at the reported total and recognizes OpenFDA's specific
no-match response. Other HTTP errors still count as failures.

**Files** — pipeline/gdelt_ingest.py, pipeline/fda_events.py,
tests/test_fda_events.py, CHANGELOG.md. A test-only CI fix also updates
tests/test_admin_metrics.py, tests/test_pill_judge_resilience.py and
tests/test_social_digest.py.

**Notes** — Endpoints commit independently. A failed or skipped poll can
leave some FDA data stale until a later scheduled poll. Reverting this
change restores the in-process poll and its native crash risk.

## 2026-12-23 — Share SEC explanations with the dashboard (#32)

**What** — Load pipeline.sec_explain from the route and enforce a single source.

**Why** — A second dashboard copy could diverge from the tested rules.

**How it was verified** — 46 SEC tests passed. A clean interpreter in dashboard failed before the fix and now verifies identity for all three helpers.

**Files** — dashboard/_paths.py, dashboard/routes/sec_analysis.py, dashboard/sec_explain.py, pipeline/sec_copy_quality.py, tests/test_sec_explain.py, tests/test_sec_quality.py, CHANGELOG.md.

**Notes** — Ship pipeline with the dashboard and remove the obsolete copy.

## 2026-12-23 — Limit reader analytics to 100,000 rows and 30 days (#66)

**What** — Store route patterns and referring hosts, scope address hashes to
UTC days, count visitor-days and expire rows at startup and hourly.
Enforce the shared 100,000-row cap before each insert commits and during cleanup.

**Why** — Static hashes linked readers across days. Full URLs could retain
searches and a row cap left old activity indefinitely on quiet sites.
Age expiry alone allowed bursts of fresh beacons to grow the table without limit.

**How it was verified** — All four privacy fixtures failed on main and
passed after the change. The job removed two expired rows out of four,
retained the exact cutoff and removed zero on retry. Both cap regressions
failed before enforcement. All 16 privacy and admin metrics tests passed.
After 101,000 synthetic inserts, SQLite retained IDs 1,001 through 101,000
using a primary-key range delete.

**Files** — dashboard/{PAGEVIEWS.md,pageviews.py,serve.py,metrics.py},
dashboard/routes/api_briefing.py, dashboard/templates/{about,admin_metrics}.html,
tests/test_{pageview_privacy,admin_metrics}.py, CHANGELOG.md.

**Notes** — Existing rows age out. The local tunnel is the trusted peer.

## 2026-12-23 — Publish SEC derivations atomically (#39)

**What** — Stage derived and sector data in SQLite TEMP tables. Commit their contents, search rebuild and timestamp together.

**Why** — A second connection saw 2,000 of 2,001 rows before percentiles. A later failure left changes published.

**How it was verified** — Both regressions now pass with all 48 SEC tests. A synthetic comparison found zero differences across 20,000 derived, 560 sector and 1,000 search rows (0.81s baseline, 0.60s staged, one run each).

**Files** — pipeline/sec_derive.py, tests/test_sec_derive_atomic.py, CHANGELOG.md.

**Notes** — Avoid WAL sidecars for single-file snapshot copies. Final bulk publication can briefly block readers and needs scratch and journal space.

## 2026-12-23 — Keep event card fields with the linked article (#54)

**What** — Choose one usable member by non-aggregator status, authority and
newest crawl. Use its headline, outlet, description, photo and URL together.
Clustering and cards inherit authority across publisher subdomains. Daily
Recap combines in-day snapshot and database members by URL. Grouped date
feeds sort by the selected article's displayed crawl time before paging.

**Why** — A card could credit one outlet for another publisher's headline
and display a summary that contradicted the linked story.

**How it was verified** — Six of seven original fixture cases failed before
the change. Eight further regressions reproduced the three review findings.
All 15 pass, including both date directions and an original outside the
40 newest reports. The midnight tests pin the exact feed and Daily articles.
The focused suite passed 61 tests with one missing-export skip. Ruff passed.

**Files** — dashboard/articles.py, dashboard/briefing.py, pipeline/source_policy.py,
pipeline/build_clusters.py, eval/briefing_audit/checks.py, tests/test_event_card_fields.py,
tests/test_daily_bounds.py, tests/cic/event-card-canonical.md, CHANGELOG.md.

**Notes** — The shared aggregator list misses wire copies on unlisted hosts.

## 2026-12-23 — Show topic activity and remember starred pills (#15)

**What** — Ingest publishes cumulative counts by GAL batch timestamp. One private endpoint serves the reader's pills for the selected window. My topics defaults to the starred set stored in this browser.

**Why** — Topic names alone hid changes in coverage. Idle prefetch also requested each pill's feed on page load.

**How it was verified** — 69 focused tests passed. Four window counts matched ungrouped article queries. The all-topic endpoint took 0.49 ms on the fixture against a 100 ms budget. A separate 19-topic, 5,760-batch synthetic rollup read took 13.88 ms cold and 0.08 ms warm.

**Files** — pipeline/{gdelt_ingest,topic_activity}.py, dashboard/routes/api_feed.py, dashboard/templates/index.html, dashboard/static/{css/dashboard.css,js/dashboard.js,sw.js}, tests/test_topic_activity.py, tests/js/topic_activity.mjs.

**Notes** — Counts precede event grouping and search filters. The last three hours are compared with the prior 24 hours in three-hour units. The last complete snapshot survives refresh failure. Live browser and production ingest timing pending.

## 2026-12-23 — Group feed cards by local crawl time (#13)

**What** — Use local hours through 24h, then calendar dates. Keep first-seen group order and rank within each group. Share the clock selector with SSR via a preference cookie.

**Why** — Repeated relative crawl stamps obscured time boundaries in batched feeds.

**How it was verified** — Four failing SSR and Node parity cases now pass, including the repeated New York hour and a half-hour offset. 51 focused tests passed, including local regrouping with the network offline.

**Files** — dashboard/routes/pages.py, dashboard/static/css/dashboard.css, dashboard/static/js/dashboard.js, dashboard/static/sw.js, dashboard/templates/index.html, requirements.txt, tests/e2e_smoke.mjs, tests/test_ssr_server.py, CHANGELOG.md.

**Notes** — Windows needs tzdata. Shell v49. Live browser checks pending.

## 2026-12-23 — Restore feed filters from shared URLs and history (#5)

**What** — Parse feed controls on load and history traversal. Push user
changes, including debounced search, and keep explicit windows fixed.
Standalone date sorts select Everything and skip the ranked first paint.

**Why** — Shared searches opened empty. Back could leave the requested
topic because filter changes replaced the current history entry.

**How it was verified** — Offline Playwright reproduced an empty search
field, then passed deep links, control changes, Back, Forward and malformed
inputs with intercepted fixture responses. Both standalone date sorts
failed the SSR check before the change. All 46 focused tests passed.

**Files** — dashboard/routes/pages.py, dashboard/templates/index.html,
dashboard/static/{js/dashboard.js,sw.js}, tests/{test_ssr_server.py,
e2e_smoke.mjs,cic/004-deep-links.md}, CHANGELOG.md.

**Notes** — Reader CiC pending. The older sort=recent link selects newest.

## 2026-12-23 — Explore seven days of hourly topic volume (#18)

**What** — Slice the ingest snapshot into 168 hourly counts. Each chart has seven selectable 24-hour regions. Exact UTC bounds travel through the feed, shared URL and history.

**Why** — A single trend ratio conceals spikes and makes earlier coverage hard to locate.

**How it was verified** — Five new checks failed on the #15 branch. All 83 focused tests passed, including SSR, canvas and navigation fixtures, both feed orders and exact bucket boundaries. The all-topic fixture response took 1.12 ms against a 100 ms budget.

**Files** — pipeline/topic_activity.py, dashboard/{articles.py,routes/api_feed.py,templates/index.html,static/css/dashboard.css,static/js/dashboard.js,static/sw.js}, tests/{test_topic_activity.py,test_ssr_server.py,js/topic_sparkline.mjs,cic/topic-sparklines.md}.

**Notes** — Regions end at the most recent published snapshot. Each chart scales to its own peak. Live browser CiC pending.

## 2026-12-23 — Publish global and topic RSS (#16)

**What** — Serve ranked public feeds with XML escaping, topic discovery synchronized with navigation, stable event GUIDs, five-minute caching and conditional requests.

**Why** — Following one topic required loading the dashboard.

**How it was verified** — Three new tests returned 404 before implementation. All 38 RSS, SSR and source-link tests passed, including 2 global items, 1 topic item, empty, unknown and busy responses. Two review regressions failed before the fix and now cover representative changes and client-side topic selection, history and private pills.

**Files** — dashboard/app.py, dashboard/static/js/dashboard.js, dashboard/static/sw.js, dashboard/templates/index.html, dashboard/routes/rss.py, tests/test_rss.py, CHANGELOG.md.

**Notes** — Live W3C validation and browser checks pending.

## 2026-12-23 — Resolve backfill ranges in UTC (#46)

**What** — Both backfill CLIs sample UTC once for relative defaults and document
explicit dates as midnight UTC. The downloaders receive naive UTC timestamps.

**Why** — On a UTC−5 host, the v2 default end excluded the newest five hours.

**How it was verified** — With a frozen UTC−5 clock and stub downloads, the v2
range missed a one-hour-old slot before the fix. All four range cases now pass,
including explicit midnights for both CLIs. Checked both help screens and Ruff.

**Files** — pipeline/gdelt_backfill.py, pipeline/gdelt_gal_backfill.py,
tests/test_backfill_range.py, CHANGELOG.md.

**Notes** — Rollback is confined to argument handling.

## 2026-12-23 — Pair SEC financials with recent name matches (#34)

**What** — Use the feed q filter for five recent linked headlines after resolving the ticker, with separate unavailable and empty states.

**Why** — The news stub always returned zero. The feed can cover a rolling window even when the filing predates it.

**How it was verified** — Four new cases failed before the change. All 54 SEC tests passed including the synthetic request, actual DuckDB search, busy database and both detail modes. Two additional regressions failed before filtering early. Both cache orders now return the five newest usable stories behind 12 unusable matches.

**Files** — dashboard/articles.py, dashboard/routes/sec_analysis.py, dashboard/templates/sec_analysis.html, dashboard/webutil.py, tests/test_sec_history.py, CHANGELOG.md.

**Notes** — Seven days keeps the search within gal_recent. Name matches may be ambiguous.

## 2026-12-23 — Remove unused SEC rules from About styles (#37)

**What** — Remove 45 .sec-* rules and their comments from about.css.

**Why** — SEC financials loads its own stylesheet. About, Methodology
and both Daily templates still loaded 4,476 bytes of unused CSS.

**How it was verified** — The dead-selector test failed before removal.
All 48 focused tests passed afterward. Compared the surviving CSS against
main byte for byte, including the note form and td.up and td.down rules.

**Files** — dashboard/static/css/about.css, tests/test_about_css.py, CHANGELOG.md.

**Notes** — Visual checks on /about and /methodology are pending.

## 2026-12-23 — Estimate independent reports for event ranking (#53)

**What** — Show distinct outlets and estimated original reports on event cards and in briefing coverage. Use estimated reports for coverage (50%) and velocity (20%). Recency stays at 30%.

**Why** — A wire story repeated across twelve outlets could outrank three separate reports.

**How it was verified** — Seven new cases failed before the change. A non-transitive match also exposed URL-order dependence. All 97 focused tests passed, including both ambiguous orders and a Daily wire pair that counted twice until supplemental descriptions used the snapshot’s 300-character limit. Twelve wire copies counted as one, three write-ups counted as three, and similar summaries remained separate. Both renderers showed the same counts.

**Files** — dashboard/{articles,importance,wire_fingerprint,briefing,routes/api_briefing}.py, dashboard/static/js/dashboard.js, dashboard/templates/{index,methodology}.html, tests/test_{wire_fingerprint,importance,briefing_now_routes,daily_bounds}.py, tests/cic/independent-reports.md, CHANGELOG.md.

**Notes** — Estimates use headlines and GAL descriptions capped at 300 characters. Exact titles can mask distinct reporting and edits can hide copies. Short headlines, ambiguous assignments and incomplete snapshots retain legacy article-count scoring. Selected-event bodies from #55 could refine those events later, after feed ranking.

## 2026-12-23 — Require source wording for speculative consequences (#57)

**What** — Full-text writers must cite the complete modal claim. The validator checks the specific passage and counts rejected speculation in history.

**Why** — A model can add an unstated consequence to an otherwise supported fact.

**How it was verified** — All eight new tests failed on the citation branch. All 268 focused tests passed with mocked judgments, including a wrong subject, missing citation and a calendar date.

**Files** — dashboard/{briefing,briefing_evidence,briefing_entailment,fulltext_fetch}.py, tests/test_no_speculation.py.

**Notes** — Conservative matching can remove valid paraphrases. Revert this prompt and validator change independently of #56.

## 2026-12-23 — Explain Top stories and offer the full article feed (#12)

**What** — Show the existing coverage, velocity and recency contributions on
hover or expansion. Everything lists individual articles by crawl time.

**Why** — Readers could see a ranking without knowing which signals drove it.

**How it was verified** — Both new tests failed on missing explanation data.
All 24 importance, day-boundary and briefing decoupling cases now pass,
including rendered HTML, client markup and request parameters.

**Files** — dashboard/importance.py, dashboard/articles.py, dashboard/routes/pages.py,
dashboard/templates/index.html, dashboard/static/css/dashboard.css,
dashboard/static/js/dashboard.js, dashboard/static/sw.js, tests/test_importance.py,
tests/cic/008-importance-why.md, CHANGELOG.md.

**Notes** — Coverage uses cluster size. The score is relative to the candidate
window. Search and article filters use date order.

## 2026-12-23 — Verify briefing sentences against stored passages (#56)

**What** — Full-text Now and Daily check each claim against cited reports before publication. Readers can open the supporting extracts. History retains the draft, passage IDs and removal count.

**Why** — A valid story number alone could accompany an unsupported sentence.

**How it was verified** — Seven new cases failed before the gate. All 260 focused tests passed offline with mock verdicts, including both history paths and Python and JS rendering.

**Files** — dashboard/briefing_entailment.py, fulltext_fetch.py, routes/{api_briefing,pages}.py, static/{css/base.css,js/markdown.js,sw.js}, templates/{index,methodology}.html, tests/test_{briefing_entailment,briefing_now_routes,daily_recap}.py, tests/cic/briefing-citations.md.

**Notes** — One extra judge call per full-text draft. Disable GDELT_BRIEFING_FULLTEXT for future generations. Live citation checks pending.

## 2026-12-23 — Capture full text for editor-selected briefing events (#55)

**What** — With GDELT_BRIEFING_FULLTEXT=1, Now consolidation and the Daily writer require two distinct usable article bodies per editor pick. Store the bodies, URLs, per-event results and prompts in cache and history metadata. Hide publisher copies and prompts containing them from public metadata.

**Why** — Headlines and short descriptions omit names and facts that the writer needs to support a briefing.

**How it was verified** — Three initial regressions reproduced ranked fallbacks and missing failure details. All 183 focused tests passed offline. Twelve of 24 new scope cases failed before the fix. Gate checks stay within article and main content, isolate controls from adjacent benefits and resolve split comment targets before rejecting previews. Generic sign-ins now recognize comment instructions on either side, while all four subscription forms and explicit article gates with discussion benefits are rejected. Regression cases cover linked notices, standalone and split subscription notices, implicit list endings, gated comments, hidden controls, sidebar cards, optional paragraph ends, Windows-1252 punctuation, subscription controls outside paragraphs, duplicate prompt excerpts, private writer prompts and a slow worker exceeding its deadline. Fixtures covered article prose, paywall and script-only stubs, a one-body rejection, two successful bodies, UTC day boundaries and replay from both SQLite records. A failed refresh kept the prior briefing.

**Files** — dashboard/{fulltext_fetch,briefing,briefing_evidence,routes/api_briefing}.py, dashboard/templates/methodology.html, requirements.txt, tests/test_{fulltext_fetch,briefing_evidence,briefing_now_routes,daily_recap}.py, tests/fixtures/fulltext/, CHANGELOG.md.

**Notes** — Off by default. Unset the flag and restart to roll back. Each event tries at most four URLs with a five-second deadline per worker and a 60-second fetch budget per briefing. Static HTML extraction accepts 80+ words with 35 distinct words and at most 24,000 characters, with the first 6,000 characters per body used in prompts. Identical bodies or prompt excerpts count once. Rewritten wire copies can still pass. Live extraction rates, latency and model costs are unmeasured.

## 2026-12-23 — Cache-bust the dashboard security release

**What** — Bump the service-worker shell cache (`gdelt-shell-v45`) and the script
query versions for `dashboard.js` (v28), `markdown.js` (v36) and `portal.js` (v2).

**Why** — Returning visitors must fetch the hardened scripts rather than the
cached pre-release copies; the service worker serves static assets stale-while-
revalidate and `portal.js` had no query version.

**How it was verified** — Static inspection of the shipped templates and worker;
the full offline suite passes with the new versions.

**Files** — dashboard/static/sw.js, dashboard/templates/index.html,
dashboard/templates/portal.html, CHANGELOG.md.

## 2026-12-23 — Expand distinct publisher domains on feed cards (#10)

**What** — Multi-article events show a count, an inline list of distinct
domains and a link to the event. Normalize case and leading www.

**Why** — Cluster size counts articles, so repeated coverage by a single
publisher inflated the label. Some cards expanded to an empty list.

**How it was verified** — All five new fixture cases failed before the fix.
36 focused cases pass, including DuckDB rollups, truncated snapshots,
singleton rendering and both server and client markup.

**Files** — dashboard/articles.py, dashboard/routes/pages.py,
dashboard/templates/index.html, dashboard/static/css/dashboard.css,
dashboard/static/js/dashboard.js, dashboard/static/sw.js,
tests/test_cluster_coverage.py, tests/cic/007-cluster-coverage.md, CHANGELOG.md.

**Notes** — Live golden query and browser CiC pending. An incomplete
member snapshot yields a lower bound when the URL index is unavailable.

## 2026-12-23 — Look ahead to the next Now slot for each view (#75)

**What** — The Now endpoint, prewarm plan and reader countdown use the next
strictly future trigger for the view's 3h or 6h schedule.

**Why** — At exactly noon, the planner counted noon again and skipped a
09:10 cache that would expire at 12:10. The endpoint also used 3h for every view.

**How it was verified** — Reproduced the skip with a fixed UTC clock.
175 focused tests passed with one existing skip, including the noon boundary,
secondary parity, simulated worker requests and the expiry invariant for skips.

**Files** — pipeline/prewarm_briefings.py, dashboard/routes/api_briefing.py,
dashboard/templates/methodology.html, tests/test_prewarm_lookahead.py,
tests/test_briefing_now_routes.py, tests/test_briefing_cadence.py,
tests/cic/briefing-freshness.md, CHANGELOG.md.

**Notes** — Measure maximum age by view, skip rate and cost over 24h after release.

## 2026-12-23 — Validate briefing source-list links

**What** — Reuse the inline citation URL allowlist and href escaping for
coverage popovers and editorial candidate rows.

**Why** — Invalid destinations should display as plain source text.

**How it was verified** — Offline source-list contracts using the shipped
dashboard scripts, plus citation, SSR and briefing regression tests.

**Files** — dashboard/static/js/dashboard.js, tests/js/source_links.mjs,
tests/test_source_links.py.

## 2026-12-23 — Derive revenue growth from adjacent fiscal quarters (#36)

**What** — Look up the previous quarter by fiscal period and year. Leave
revenue_qoq empty for annual rows and missing quarterly predecessors.

**Why** — Comparing Q1 revenue of 100 with annual revenue of 400 produced
a spurious 75% decline. FY and Q4 can also share an end date.

**How it was verified** — Both regressions failed before the fix. All 44 SEC
tests and Ruff passed afterward. Q1 of 125 against Q4 of 100 now yields
25% growth in either ordering of the two year-end rows.

**Files** — pipeline/sec_derive.py, tests/test_sec_explain.py, CHANGELOG.md.

**Notes** — Existing derived rows pick up the correction when recomputed.

## 2026-12-23 — Validate briefing citation destinations

**What** — Apply the same URL allowlist and attribute escaping to server- and
client-rendered inline citations. Pin Werkzeug to 3.1.9.

**Why** — Invalid destinations should leave a plain citation marker, not become
clickable links. The Werkzeug update addresses GHSA-g6x2-hccm-hh4m.

**How it was verified** — Offline citation parity checks against the shipped
JavaScript and server renderer, plus existing SSR and briefing regressions.

**Files** — dashboard/routes/pages.py, dashboard/static/js/markdown.js,
tests/test_citation_links.py, tests/js/citation_links.mjs, requirements.txt.

## 2026-12-23 — Match SEC History to the filer's metric cards (#38)

**What** — The Research table uses the same ordered metrics, labels and
formatting as the cards. Each period supplies its own values.

**Why** — Bank histories showed operating-company columns even when the cards
highlighted returns, assets and equity. Older filings can also carry values
that the latest filing lacks.

**How it was verified** — Bank and operating-company Flask renders failed
on the old headings. All 44 SEC tests and Ruff passed after the fix. The two
renders check zeros, missing values, per-share dollars, percentages and counts.

**Files** — dashboard/routes/sec_analysis.py, dashboard/templates/sec_analysis.html,
tests/test_sec_history.py, CHANGELOG.md.

**Notes** — The dashboard caches the template and needs a restart on release.

## 2026-12-23 — Harden dashboard identity and browser writes

**What** — Require CSRF tokens for signed-in writes, make logout POST-only, bound
failed-login attempts, version login credentials, and require explicit admin bootstrap.

**Why** — An active browser session should not authorize unsolicited writes, old
credentials should not survive a password change, and public registration should
not grant operator privileges by default.

**How it was verified** — Offline auth and pill route contracts with synthetic users.

**Files** — Dashboard auth/models, account/admin/social/pill routes and browser
controls; auth and pill route tests.

**Notes** — Existing unversioned sign-ins must log in again. Set
`GDELT_COOKIE_SECURE=0` only for local HTTP development; HTTPS is the default.
Login and registration forms remain outside the CSRF check.

## 2026-12-23 — Isolate custom-pill feeds and validate pill creation

**What** — Custom-pill feeds bypass the shared cache. Pill creation rejects malformed
input and returns a generic response when embedding is unavailable.

**Why** — Custom feeds depend on the current user's ownership, and API errors should
not expose backend diagnostics.

**How it was verified** — Offline route tests with synthetic SQLite users, a stubbed
feed query, and a stubbed embedder.

**Files** — `dashboard/routes/api_feed.py`, `dashboard/routes/api_pills.py`,
`tests/test_pill_isolation.py`, `CHANGELOG.md`.

**Notes** — Curated-view caching and its warm refresh are unchanged.
## 2026-11-30 — More evidence per story, and a lead that follows consequence

**What** — The consolidation stage now sees up to 8 member articles per story at 600 characters each
(was 4 x 300). Stories are ordered by salience before the writer sees them, the highest-salience one
is marked `[LEAD CANDIDATE]`, and validation fails a briefing whose lead cites none of the three most
salient stories.

**Why** — A force refresh of all 20 views made the briefings 19% shorter on average, and a controlled
A/B on three views found the cause was not the padding fix alone: the editor picked 9 stories for
geopolitics at 14:20 and 4 at 16:19 from the same 40 candidates, so length tracked one model's mood.
Two levers were tested on identical snapshots. (1) Temperature 0 on selection and consolidation:
**rejected — it made selection less repeatable** (7 stories one run, 11 the next, Jaccard 0.64 against
0.71 at 0.1). gpt-oss-120b is a reasoning model; its variability is in the reasoning path, not
sampling, so this lever does not exist. (2) More evidence per story: **adopted** — +15 to +55% length,
more stories, and 50-65% more concrete figures across geopolitics, asia and ai-regulation, with zero
validation problems. The extra stories are substantive (India's IPO market, Duterte's ICC trial, CAFTA
3.0, von der Leyen on tech sovereignty), not filler.

**How it was verified** — The A/B ran 12 generations across three views including deliberate repeats
of each arm. Deeper evidence was adopted on those numbers. The extra volume then exposed a lead
problem — with ten stories the Asia briefing opened on a returning astronaut while a bus crash that
killed 24 students sat fifth — so ordering and the lead check were added and re-run on the same three
views. Deterministic tests cover salience ordering, the tie-break on coverage, the lead rule in both
directions, and that the writer receives the ordered list with the marker.

The re-run is only a partial win and should be read as such. All three views produced zero validation
problems and every lead opened on a salience-4 story (Israel's stabilisation force, Kim Jong-un's China
visit, New York's chatbot-toy ban), so ordering and the lead rule work. But length did not improve
consistently: geopolitics went 2,894/3,279 -> 3,281, 3,973 and 4,527 chars with 12 -> 19-27 figures,
while asia (2,919 -> 2,640 and 3,120) and ai-regulation (2,948 -> 2,245) came in at or below baseline.
**Run-to-run variance still dominates the evidence lever**, so "more detailed" is NOT established by
this change; only "better ordered, better led, and no worse on validation".

**Files** — `dashboard/briefing_evidence.py`, `tests/test_briefing_evidence.py`, this file.

**Notes** — Do not retry temperature 0 as a stability fix; it is measured and it does not work on this
model. Selection remains genuinely variable between runs, which is why the significance floor and the
ordering are deterministic in code rather than asked for in a prompt. Cost delta is about
+$0.0004/briefing on the consolidation call.
## 2026-11-30 — Stop the briefing describing its own thinness

**What** — Four changes to the evidence-first pipeline. (1) The significance floor no longer holds
a minimum story count: it keeps stories at salience >= 3 and, if none clear the bar, exactly one. (2)
The editor sees a `[HEADLINE ONLY - no description]` marker and is told to reject such candidates
unless they are sole coverage of a major event. (3) The writer is told to omit any story whose facts
do not support a substantive sentence, never to describe the absence of detail, and big_picture may
cite only stories it also lists in what_matters_now. (4) `validate` fails a briefing that cites an
off-list story in the lead or describes its own missing detail, and no longer treats "24 hours" as an
unsourced number.

**Why** — The Europe briefing read: "...claims of Russian air attacks on Ukrainian energy sites, a
statement by President Trump to Poland, and a rise in European stocks ... but these stories provided
no verifiable factual details." The cause was the floor's `FLOOR_MIN_KEPT = 6`: Europe had one real
story at salience 4 and three salience-1 singletons with 62-125 character descriptions, so the floor
re-admitted exactly the junk it had just rejected, and the writer — correctly refusing to assert
anything — described the emptiness instead. That is the failure mode this redesign exists to prevent,
reintroduced through a quota. One occurrence in the previous 85 briefings, so rare, but structurally
reproducible on any quiet feed.

**How it was verified** — New tests: floor does not pad (1 real + 3 empty -> 1), fallback picks one
story not three, lead citing an unlisted story is rejected, self-describing thinness is rejected,
"police provided no further details" stays allowed, and "24 hours" is not flagged as a number. Full
suite 309 passed / 1 skipped / 0 failed. Live: Europe regenerated from 1,168 chars to 2,128 with four
substantiated stories (Russian energy strikes with six regions and nine injured, Sarkozy conviction
upheld, Kristersson's second term) and no meta-commentary.

**Files** — `dashboard/briefing_evidence.py`, `tests/test_briefing_evidence.py`, this file.

**Notes** — A short briefing is now the correct output for a quiet feed; do not "fix" that with a
minimum count again. The same run also exposed a separate bug: a gateway 429 raised through
`_chat` and became a 500 on the page, so `_chat` now retries 429/5xx three times honouring
Retry-After, and `_generate_now` converts any remaining unexpected error into a recorded pipeline
failure that keeps the previous briefing. That is in `dashboard/briefing.py`,
`dashboard/routes/api_briefing.py` and `tests/test_briefing_evidence.py`.
## 2026-11-29 — Replace the per-candidate Bluesky ask with a weekly digest

**What** — `GET /api/social/digest?days=N` (token-gated like `/api/social/pending`) returns an
aggregate of the review workload plus a deterministic one-message rendering
(`social_store.weekly_digest` / `format_digest`). The per-candidate notifier
(`gdelt-social-notify.timer` on snambiar-linux) is disabled; a weekly
`gdelt-social-digest.timer` posts one `system_alert`/`normal` inbox item, which beardy's triage lanes
as "held" so it lands in the normal digest instead of paging.

**Why** — Fourteen days of data: 82 published by auto mode, **123 candidates expired unreviewed**,
and **8 human decisions**. The asks were 94% unanswered, and candidates expire six hours after
queueing, so a DM that arrived overnight was worthless before it was read. Of the 123 blocks, 65 were
the explainer falling back to the `facts` template (a formatting gate, not a safety one) and 25 the
shadow approver also said stop — nothing to review. The one useful signal is that the production gate
refused 85 items the shadow would have posted, which is a calibration question answered by a rate,
not by approving an individual item. The digest answers that question once a week.

**How it was verified** — `tests/test_social_digest.py` (5 deterministic tests, in-memory SQLite:
window boundaries, reason split, topic ranking, publications in window, one-message length). Full
suite 303 passed / 1 skipped / 0 failed. Live: `/api/social/digest?days=7` returns
`published 50, blocked 68, stricter_than_shadow 47` and the endpoint refuses a request with no token
(403). The digest service ran end-to-end and wrote inbox row 1013 with the rendered text intact.

**Files** — `dashboard/social_store.py`, `dashboard/routes/social.py`,
`tests/test_social_digest.py`, this file. On snambiar-linux: `beardy-core/scripts/gdelt_social_digest.py`
and the `gdelt-social-digest.{service,timer}` units.

**Notes** — Notifications stay available on demand via `/admin/social` and the `gdelt-social-review`
skill; nothing about reviewing changed. The pipeline host must be reachable for the digest to fetch,
and a failed fetch logs and exits without paging anyone — a weekly informational message should never
become its own alert.
## 2026-11-29 — Put the article filter under the briefing; harden quiet feeds and writer failures

**What** — The feed's time pills (3h/6h/24h/3d/7d/30d, plus English-only) moved from above the
briefing to directly above the article list, the label is now "Articles — coverage seen in the last",
and the caption apologising that the Now briefing was unaffected is gone. The briefing header reads
"✦ Now — last 24 hours". The feed's default window is 24h instead of 3h, server-side and client-side.
Service worker `gdelt-shell-v44`, `dashboard.js?v=27`.

**Why** — A control that does nothing to the most prominent element beneath it needs a disclaimer,
and a disclaimer is a symptom of misplaced UI. The pills sit with the list they filter now. The
default 3h feed was also the opposite of the 24h briefing, so the page described stories the article
list was hiding.

**How it was verified** — Live page: `Now — last 24 hours` present, `Now — what changed` absent,
`Articles — coverage seen in the last` appears after the briefing in document order, old caption
absent, 24h pill active, and the server-rendered briefing is present in the raw HTML. `node --check`
on `dashboard.js`. Full suite 298 passed / 1 skipped / 0 failed, including the two SSR feed-URL
assertions updated to `hours=24` for the new default.

**Files** — `dashboard/templates/index.html`, `dashboard/static/js/dashboard.js`,
`dashboard/static/sw.js`, `dashboard/routes/pages.py`, `tests/test_ssr_server.py`, this file.

**Notes** — The curated-topic pills did not move: they genuinely change the briefing, because a
briefing is generated per view. `_briefing_html()` in `pages.py` is a legacy window renderer with no
callers; the panel is served by `_now_html()`.

## 2026-11-29 — Stop a quiet feed or a strict validator from erasing a briefing

**What** — Three fixes found by bootstrapping all 20 views: (1) a feed with no candidate coverage
inside the 24h window now widens once to 72h and the heading states the window actually used;
(2) the "uncertainty not reflected in the wording" check is an advisory flag instead of a hard
failure; (3) `event_query_failed` joins `db_busy` as a retryable failure in the prewarm loop.

**Why** — The bootstrap produced 12 briefings and 4 failures, each for a different real reason.
`nih-news` and `va-news` legitimately had no coverage in 24h, and failing left the reader with a
permanent 503. `supply-chain-alerts` lost the entire briefing twice because one story's attribution
used "notes that" instead of a word on the validator's list. `fda-agency` hit a DuckDB out-of-memory
(`failed to pin block of 256.0 KiB (1.3 GiB/1.3 GiB used)`) while ingest was writing.

**How it was verified** — Re-ran the four failures with the fixes: all four succeeded (fda-agency
1,539 chars, nih-news 1,325, va-news 1,348, supply-chain-alerts 3,203). All 20 views now have a Now
briefing; 16 skipped as fresh, 0 failed. New tests: the widen path asserts `hours` reaches the
pipeline as 72, and the attribution check asserts no blocking problem. Full suite 298 passed.

**Files** — `dashboard/routes/api_briefing.py`, `dashboard/briefing_evidence.py`,
`pipeline/prewarm_briefings.py`, `tests/test_briefing_evidence.py`,
`tests/test_briefing_now_routes.py`, this file.

**Notes** — Widening is one step, not a loop: a 72h "Now" is honest but already stretching the
product's name, and a feed that has nothing in 72h is genuinely quiet.
## 2026-11-29 — Now briefing rebuilt as an evidence-first pipeline

**What** — The Now product is generated by a new module, `dashboard/briefing_evidence.py`, in six
stages: discovery (existing GDELT clusters), editorial selection over the raw candidates,
consolidation of the selected stories into facts / attributed claims / uncertainty / salience /
material change / explicitly-supported relationships, deterministic temporal labels owned by the
server, a writer that returns JSON instead of markdown, and deterministic validation before code
renders the briefing. Each view now has a 24-hour window. Prewarming is tiered: priority views
(global, US, geopolitics, AI sector) keep the 3-hour cadence, the other sixteen refresh every
second slot, and the reader's countdown is computed from that schedule.

**Why** — The 25 Nov Now product replaced the window briefings with a delta-only feed and lost the
briefing. Measured over the 82 briefings it generated on 25 Nov: 41% were empty placeholders, 74%
were under 1,000 characters, and the average was 750 characters against 4,911 for the retired
window product. Three separate causes, only one of them a prompt problem: (1) it reported only
what changed since the previous run, drawn from an importance-ranked 72-hour pool in which
newly-first-seen clusters rarely appear, so most runs genuinely found nothing; (2) the writer gave
at most three stories an analytical card and reduced the rest to one-line source bullets; (3) the
card contract demanded 120-180 words of cited analysis from about 240 characters of description,
which is roughly four times more than the evidence supports, so every richer attempt either
invented or went thin and both failed closed. That is why prompt tweaks could not fix it. The
evaluation on 29 Nov separated discovery, significance and synthesis, and this change implements
that separation: the editor decides what exists, consolidation decides what is established, the
server decides what is new, and the writer only writes.

**How it was verified** — `tests/test_briefing_evidence.py` (32 deterministic tests, no model
calls: stage contracts, the significance floor, server-owned labels, citation and entity
validation, the one bounded correction, the freshness policy), `tests/test_briefing_cadence.py`
(7, tiering and countdown), `tests/test_briefing_now_routes.py` (8, request-level contracts:
cross-view isolation, stale-baseline refusal, window filtering, failure keeps the previous text),
plus `tests/test_article_freshness.py`. Full suite on the production venv: **295 passed, 1
skipped, 0 failed** (the two previously red freshness tests were failing on the base commit from
a Windows `%Z` long-name difference and are now platform-faithful). Live two-pass proof against
production data, read-only: pass 1 with no baseline printed "first briefing after a gap" and no
manufactured change; pass 2, given the headlines of a briefing 40 minutes earlier, produced one
genuine new development and no invented ones. Eleven evaluation runs on real snapshots produced
the comparison page; total spend about $0.09.

**Files** — `dashboard/briefing_evidence.py` (new), `dashboard/article_freshness.py` (new, ported
from the undeployed `e5638f4`), `dashboard/routes/api_briefing.py`, `dashboard/briefing.py`
(retired sectioning generator marked in place; still used by `replay.py --preflight-now`),
`pipeline/prewarm_briefings.py`, `tests/test_briefing_evidence.py`,
`tests/test_briefing_cadence.py`, `tests/test_briefing_now_routes.py`,
`tests/test_article_freshness.py`, `tests/test_briefing_access.py`,
`tests/test_briefing_freshness.py`, this file.

**Notes** — Retired with this change: `tests/test_briefing_now.py`, which pinned the sectioning
editor's quiet-state and temporal-gate behaviour. The legacy generator stays in `briefing.py`
because the offline preflight audits rows it wrote; delete both together. Cost per briefing is
about $0.004 against $0.0009 for the single-call product, which is why prewarm is tiered — 20
views at the old cadence would have been about $14/month against a $30/month fleet ceiling. The
change section needs a briefing inside the window to compare against; after a multi-day outage the
first run correctly reports that it has no baseline.

## 2026-11-25 — Preserve rich-card paragraphs and avoid instruction echoes

**What** — Citation cleanup now preserves paragraph boundaries in both Python and the browser renderer, the Now
writer receives each candidate and its newest supporting coverage only once, and repeated temporal section
headings fail validation instead of silently merging. The writer prompt has a single explicit input end.
Service worker cache advances to `gdelt-shell-v43`; the index requests `markdown.js?v=35`.

**Why** — Whitespace around trailing citations was being swallowed, merging all analytical cards into one block
and hiding substantive-analysis errors. At the same time, the model was repeating duplicated candidate and
instruction material. The latest actual response contained three grounded, substantive cards plus an echoed
Continuing block: the cards now parse correctly, the echo is a hard error rather than a merged section, and the
input duplication that invited it is gone.

**How it was verified** — Tests pin paragraph preservation, duplicate temporal headings, supplied-title checks
and substantive cards. The actual latest cards pass every structure/title/analysis rule when the accidental
instruction echo is removed; the complete response is rejected. The full suite passed 278 with only the same
six environmental failures; snapshot, drawer, syntax and diff checks passed. No additional writer run is claimed
in this entry.

**Files** — `dashboard/briefing.py`, `dashboard/static/{js/markdown.js,sw.js}`,
`dashboard/templates/index.html`, `tests/test_briefing_now.py`, this file.

**Notes** — This does not silently delete an echo or rewrite model prose to make it pass. Invalid output still
preserves the previous cache and prewarm remains disabled until a clean generation exists.


## 2026-11-25 — New-format Now must contain substantive cards, not source bullets

**What** — The prompt now requires substantive analysis for each of the first three priority stories. New-format
briefings fail validation if a required story lacks a supplied rich-card title or at least 40 words of cited
analysis beyond that title. Legacy stored rows remain governed by the existing citation/classification checks.

**Why** — The corrected writer stayed on-topic but returned a one-line candidate listing that technically passed
citation and title checks. That was still not the useful landing-page briefing Sidd approved, so prewarm cannot be
reenabled on structural validity alone. The minimum is deliberately about useful content, not semantic
entailment or an endorsement of padding.

**How it was verified** — The actual thin response is now rejected as `missing a supplied rich-card title and
substantive analysis`. Scripted worker/API fixtures validate rich output and the complete suite passed 276 with
only the same six environmental failures. Snapshot, drawer, syntax and diff checks passed. No additional writer
run is claimed in this entry.

**Files** — `dashboard/briefing.py`, `dashboard/templates/methodology.html`,
`tests/{test_briefing_access,test_briefing_now}.py`, this file.

**Notes** — The thin card remains a cached Now row until a subsequent fully validated rich generation replaces
it; it was on-topic and did not contain the earlier invented stories. Prewarm remains disabled while that final
proof is pending.


## 2026-11-25 — Rich Now titles must name a supplied story

**What** — Rich-card titles now must be verbatim from the cluster's representative title or one of its three
newest supplied member headlines. The prompt also forbids unsupported actors, dates, numbers and operational
claims, and the output validator rejects mismatched titles in both separate-paragraph and hard-broken layouts.
Preflight reconstructs the same member-title evidence.

**Why** — The first capped live writer probe invented unrelated stories beneath valid cluster citations and
then echoed uncited source input. Both writer attempts failed closed, preserving the previous Global card.
Headline matching is the deterministic check that stops this specific laundering of a different story through
an apparently valid [n]; the narrower prompt prevents the failure from being invited in the first place.

**How it was verified** — Synthetic tests accept exact member headlines and reject unrelated titles, including
hard-broken title/body markup. The actual rejected probe response was replayed locally and now fails the title
guard as well as citation checks. The full suite passed 275 with only the same six environmental failures;
snapshot, drawer, syntax and diff checks passed. The editor and two writer attempts cost $0.00105383 in observed
Langfuse charges; no writer rerun is claimed in this entry.

**Files** — `dashboard/briefing.py`, `dashboard/templates/methodology.html`,
`eval/briefing_audit/replay.py`, `tests/{test_briefing_now,test_briefing_preflight}.py`, this file.

**Notes** — This is a topic identity check, not semantic entailment verification. Prewarm stayed disabled and
the rejected text never reached cache/history. Production reads remained available throughout.


## 2026-11-25 — Now pairs verified changes with rich situational cards

**What** — Now now separates a deterministic **What changed** summary from **Situation now**, a 72-hour coverage
frame that explains significant ongoing stories even on quiet updates. Up to three priority stories receive
roughly 120–180-word analytical cards using the existing description and up to three newest member
headlines/descriptions as background. Quiet updates with ongoing stories use the same single bounded writer as
non-quiet updates; only an empty quiet state remains writer-free.

**Why** — Sidd reviewed the first quiet refinement and found that titles, one-line summaries and ages still did
not provide useful detail on the landing page. A richer mock-up with independent titles, current state, explicit
change status, relevance, coverage metadata and inspectable reporting was preferred. The product also needed a
clear distinction between a multi-day situational frame and the narrower previous-update delta.

**How it was verified** — Deterministic and scripted-writer tests cover rich quiet generation, exactly one writer
call, empty quiet with no writer, latest-background versus Material-evidence separation, as-of honesty,
paragraph-level citations, duplicate framing rejection, legacy Continuing rows, new-format preflight and bounded
correction, and latest-member coverage links. The full suite passed 274 with only the same six environmental
failures; Daily drawer, snapshot key, JavaScript syntax and `git diff --check` checks passed. A separate
read-only production-candidate inspection found three known stories with three newest member descriptions each,
without invoking either editor or writer. No paid model calls were used.

**Files** — `dashboard/{briefing,routes/api_briefing}.py`, `dashboard/static/{css/dashboard.css,js/dashboard.js,sw.js}`,
`dashboard/templates/{index,methodology}.html`,
`tests/{test_briefing_decoupling,test_briefing_now,test_briefing_preflight}.py`, this file.

**Notes** — Selection, temporal classification, not-news exclusion and output validation remain deterministic and
unchanged in scope. Newest background coverage is still not Material evidence by itself. Service worker cache
advances to `gdelt-shell-v42`; the index requests `dashboard.js?v=26`. Prewarm remains disabled and no live
generation or deployment is claimed.


## 2026-11-25 — Inline Daily Recap drawer and precise quiet/preflight behavior

**What** — Daily Recap moves out of the modal and into a collapsed, accessible inline drawer immediately below
Now, with read-only latest-recap loading, per-view caching, full-page/archive links, UTC coverage and local-time
generation display. Quiet Now adds existing candidate descriptions to its deterministic ongoing items and a
compact Daily-link fallback when none are suitable. Preflight now requires old-event framing only when a Newly
discovered section exists, while retaining the no-promotion and stored-body checks for every populated row.

**Why** — Sidd wanted Daily Recap integrated into the reading flow rather than another page or a heavy overlay.
The prior quiet card omitted useful existing source context, duplicated its “no material changes” label in UI
chrome, and could show an editor-focused coverage label for deterministic items. A real Continuing-only quiet
row also failed preflight for a writer-prompt rule that is irrelevant when no newly discovered story exists.

**How it was verified** — New deterministic tests cover a real-shaped Continuing-only preflight row, preservation
of old-new framing and no-promotion failures, quiet title/description/age/citation output, not-news exclusion,
no writer call or raw UTC body timestamp, the compact empty-quiet fallback, and the rendered Daily link. A Node
harness executes the shipped drawer code through two GETs, citation/local-time rendering, cache reuse, view-switch
cleanup, no-recap and error states. Static checks pin accessibility, no modal, and feed-window independence.
The full suite passed 266 with only the same six documented environmental failures; snapshot keys and
`git diff --check` passed. No network or paid model calls were used.

**Files** — `dashboard/{briefing,routes/api_briefing,routes/pages}.py`,
`dashboard/static/{css/dashboard.css,js/dashboard.js,js/markdown.js,sw.js}`,
`dashboard/templates/{index,methodology}.html`, `eval/briefing_audit/replay.py`,
`tests/{test_briefing_decoupling,test_briefing_freshness,test_briefing_now,test_briefing_preflight}.py`,
`tests/js/daily_drawer.mjs`, this file.

**Notes** — This supersedes the modal interaction, not the dated full page or archive. Daily remains collapsed
by default and only expands for its current view. UTC remains canonical for storage, scheduling, recap identity
and coverage; browser-local time is display-only. Service worker cache advances to `gdelt-shell-v41` and the
index requests `dashboard.js?v=25`. Prewarm remains disabled; no deployment or production validation is claimed.


## 2026-11-25 — Daily Recap modal and useful quiet Now updates

**What** — Daily Recap now opens in a read-only, keyboard-accessible modal on the dashboard, with a full-page
permalink and the existing archive preserved. A quiet Now update now shows up to three known ongoing stories
for context instead of a large empty card; these are selected deterministically and never require a writer call.

**Why** — Sidd expected Daily Recap to be a popup rather than a separate page, and found the quiet Global Now
card empty and unhelpful. The modal keeps the current view in place while the dated page remains shareable.
Quiet updates still must not invent developments, but ongoing context is useful when clearly labelled.

**How it was verified** — Quiet tests prove no writer call, no raw UTC body timestamp, not-news exclusion and a
cited Continuing item; modal contract tests pin read-only archive/daily GETs, markdown/citation rendering,
full-page fallback and close behavior. The full suite was run without network or paid calls. Service worker
cache advances to `gdelt-shell-v40`.

**Files** — `dashboard/{briefing,routes/api_briefing}.py`, `dashboard/static/{js/dashboard.js,sw.js}`,
`dashboard/templates/{index,methodology}.html`, `tests/{test_briefing_now,test_briefing_decoupling}.py`, this file.

**Notes** — Quiet remains `quiet=true` and never triggers thread updates. Ongoing stories are not promoted to
New or Material and the same output validator applies. The modal performs no generation and closes on Escape,
backdrop click or view switch.

## 2026-11-25 — Show briefing generation times in the reader’s local timezone

**What** — The Now freshness bar converts server UTC stamps to the browser’s local timezone and includes the
zone abbreviation for generation, candidate cut-off and next scheduled run. Daily Recap generation time gets
the same treatment with a no-JavaScript UTC fallback. Recap dates, coverage boundaries, storage and schedules
remain explicitly UTC. Service worker cache advances to `gdelt-shell-v39`.

**Why** — Sidd asked for the reader’s browser timezone rather than requiring a mental UTC conversion. The
Daily Recap’s date is a UTC archival key and must not shift, but a generation timestamp is presentation and
should follow the reader.

**How it was verified** — Freshness tests render the shipped JavaScript and compare local clock + zone output;
Daily template tests pin the UTC fallback and local-conversion script. The full suite was run without network
or paid calls. No backend/API contract changed.

**Files** — `dashboard/static/js/markdown.js`, `dashboard/static/sw.js`,
`dashboard/templates/{index,daily_recap,methodology}.html`,
`tests/{test_briefing_freshness,test_daily_recap}.py`, this file.

**Notes** — This is display-only. Do not localize the Daily `recap_date`, `daily_bounds`, `candidate_observed_at`
or prewarm schedule; those remain UTC to keep continuity and archive identity stable.

## 2026-11-25 — Now writer uses only nonempty sections and gets one bounded correction

**What** — The Now writer prompt now renders only sections that actually contain selected stories,
explicitly bans placeholder sections and thread-derived bullets, and lists the allowed citation IDs per
section. If deterministic output validation fails, the writer gets one correction request containing the
original prompt plus the validation errors; a second invalid response still fails without touching the cache.

**Why** — The first capped live Now probe failed validation after the writer emitted an uncited “No material
developments” placeholder and invented eight unselected Continuing stories. The all-sections “exactly this
shape” template encouraged that behavior. The validator correctly prevented publication, but a healthy
first generation needed a clearer contract and one bounded recovery path. The Daily probe succeeded and a
duplicate Daily request was read-only; prewarm stayed disabled throughout.

**How it was verified** — New deterministic tests prove empty section templates are absent, one invalid
response followed by a valid correction succeeds with `writer_retries=1`, and two invalid responses stop at
exactly two writer calls while preserving the previous cache. The full targeted and legacy suites were run
without network or paid calls; the live correction probe is recorded separately before scheduler re-enablement.

**Files** — `dashboard/briefing.py`, `dashboard/routes/api_briefing.py`,
`dashboard/templates/methodology.html`, `tests/test_briefing_now.py`, this file.

**Notes** — This supersedes the earlier no-retry note. The hard citation/section and temporal-language gates
are unchanged; prose is never silently rewritten. No correction is attempted for an editor failure or a
structurally empty writer response.

## 2026-11-25 — Per-view Daily archive applies its view filter to the rows too

**What** — `daily_archive_page()` filtered the DISTINCT date list by `view_id` but fetched every view's
recap rows for those dates. A request for `view=europe` therefore returned `_all`, `asia` and `europe`
rows on a shared date. The recap-row query now carries the same `s.view_id = ?` predicate.

**Why** — A per-view archive showed other views' recaps, and the HTML/API surfaces linked them as if they
belonged to the requested view. The date pagination and the unfiltered all-view archive were already
correct and are unchanged.

**How it was verified** — Helper, HTML and API regression tests seed the same date for `_all`, `europe`
and `asia`: the per-view page/API returns only `europe`, while the unfiltered archive still returns all
three. Daily/archive tests passed 19; the full suite passed 256 with the same six documented environmental
failures. No network or paid model calls.

**Files** — `dashboard/briefing.py`, `tests/test_daily_recap.py`, `CHANGELOG.md`.

**Notes** — `daily_archive_page('europe', 90)` is the direct reproduction. The route's `?view=europe`,
`/api/daily_archive?view=europe` and `/daily/date?view=europe` all use the same predicate.

## 2026-11-25 — Close the Now baseline gap, bound Daily to real days, validate writer sections

**What** — Independent review found four deployment blockers in the staged Now/Daily redesign, all fixed
here: (1) the next Now baseline is the previous update's candidate cut-off, persisted as
`candidate_observed_at`, not its completion time; (2) Daily selects clusters whose MEMBER coverage falls
inside the UTC day, and builds the representative and temporal fields from in-day members only, for global
and topic views, without changing feed SQL when `end=None`; (3) normalized Now output is validated against
the editor's section assignment before any cache/history write, including citations in the lead and
multiline bullets and freshening language on old newly-discovered stories, and preflight now validates the
stored body and exits non-zero on problems; (4) a `ready` Daily claim re-reads the cache before deciding the
body is missing, so a stale pre-claim snapshot can no longer flip a healthy recap to failed.

**Why** — Each was a data-loss or correctness bug: coverage arriving during a writer call could vanish;
a story continuing after midnight disappeared from both the cluster list and the singleton list, and
after-midnight text could leak into the recap; a writer could move a known story into Newly discovered and
have it cached; and a concurrent request could mark a real recap failed. Two smaller fixes: the editor now
sees bounded evidence descriptions when asked to state a new fact, and the all-view archive paginates by
dates and links every view's recap.

**How it was verified** — Deterministic tests only (fake gateway, temp SQLite, synthetic DuckDB): baseline
with coverage arriving during the previous write; global and topic day bounds including cross-midnight,
before/after-only, singleton exclusion and after-midnight prompt leakage; writer promotion, demotion,
unselected citations, unknown sections, lead/continuation freshening; ready-claim re-read interleaving;
archive topic links and 20-views-one-date pagination; preflight detects a seeded bad stored body and exits 1.
The targeted suite passed 129 tests; the full suite passed 256 with the same six documented environmental
failures as pristine HEAD. No network or paid model calls.

**Files** — `dashboard/{briefing,articles,metrics,routes/api_briefing,routes/pages}.py`,
`dashboard/static/js/{dashboard,markdown}.js`, `dashboard/templates/{methodology,daily_archive}.html`,
`dashboard/static/css/daily.css`, `eval/briefing_audit/replay.py`, tests, this file.

**Notes** — The validator never rewrites prose and makes no extra model call: invalid output fails the
generation and the previous cache is kept. The Daily target remains the last completed day; outage backfill
and weekly/monthly recaps are still deliberately out of scope. A cluster whose only in-day evidence is
missing from its 400-member snapshot falls back to a bounded `cluster_members` + GAL lookup.

## 2026-11-25 — Now and Daily Recap replace window briefings (STAGED, NOT DEPLOYED)

**What** — The briefing product is split into two: a per-view **Now** briefing refreshed on the ~3h
cadence, answering "what changed since the previous successful Now for this view", and one canonical
**Daily Recap** per view per completed UTC day at `/daily/YYYY-MM-DD`. 6h/72h/168h/720h generation is
retired (old caches and history stay readable). The feed's time pills now filter only the article feed.

**Why** — `hours` was a GDELT coverage-discovery window, so a 3h briefing could lead with a days-old
story revived by syndication. The prompt warned about it after selection, which is too late; each
view×hours had its own cache and continuity chain, fragmenting the product. Selection now decides:
`first_seen` versus the previous successful Now baseline splits newly discovered from known, and an
existing story can only reach Material developments with a stated new fact plus evidence IDs from
coverage newer than that baseline. The server validates every returned ID and cannot be talked into a
fresher category; an editor failure falls back to deterministically new stories only.

**How it was verified** — 15 deterministic Now tests, 8 Daily tests, 6 feed/briefing decoupling tests
(no network; `_chat` scripted or failing, temp SQLite, synthetic DuckDB for the candidate/evidence
SQL). The synthetic end-to-end run suppresses a 3× syndicated recirculation from Material while
including a genuine signed-agreement development with its new source. Full legacy suite: 256 passed,
with the same 6 environmental failures as the pristine tree (`test_queries.py` excluded as known-rot).
`replay.py --preflight-now` is added for free structural checks of stored Now rows; no paid replay was
run.

**Files** — `dashboard/{briefing,articles,models,metrics}.py`,
`dashboard/routes/{api_briefing,pages}.py`, `pipeline/prewarm_briefings.py`,
`dashboard/static/js/{dashboard,markdown}.js`, `dashboard/static/{sw.js,css/dashboard.css,css/daily.css}`,
`dashboard/templates/{index,methodology,about,admin_metrics,daily_recap,daily_archive}.html`,
`eval/briefing_audit/{parse,replay}.py`, tests, README, this file.

**Notes** — Storage is additive: `product`/`recap_date` columns default existing rows to `'window'`,
plus `briefing_now_state`, `daily_recap_state` and a partial unique index on
`briefing_history(view_id, recap_date) WHERE product='daily'`. Nothing migrates or deletes history.
The Daily claim is a single conditional UPDATE, so duplicate scheduled runs read the canonical recap.
Now's internal 72h candidate lookback is never shown as a user-facing window. Writer wording that
calls an older-than-24h newly-discovered event "today" is flagged in the ⓘ panel rather than rewritten.

## 2026-11-24 — Bring the README's architecture claims up to date

**What** — README removes retired model/provider names and the hardcoded corpus count, points to
`/methodology` for current architecture and measured retention, and corrects scheduled briefings
and sampled grounding-audit claims. A guard test rejects retired names and exact article counts.

**Why** — The public front door advertised a retired stack, roughly half the actual corpus,
on-demand generation that no longer exists, and universal claim verification that the system does
not perform. Those are product claims a reader can falsify.

**How it was verified** — The new test fails against the old README's retired names and `~22M`
figure and passes after the edit; focused methodology tests still pass. Documentation only, so no
runtime restart or smoke claim is needed.

**Files** — `README.md`, `tests/test_readme_claims.py`, `CHANGELOG.md`.

**Notes** — Model/provider details deliberately have one public source of truth: the live
methodology page. No code, configuration, data or runtime behavior changed.

## 2026-11-24 — Compute methodology measurements instead of quoting prose

**What** — `/methodology` now uses the newest evaluation report per pill, renders each pill's
precision, sample size and measurement date, publishes the briefing audit's 30-day supported rate,
and derives its storage span from the same GKG timestamps as `/api/stats`. Recall is explicitly
unmeasured where no recall evaluation exists.

**Why** — Reading only the newest report file produced “98% across 1 pill” beside contradictory
hardcoded weakest-pill percentages; the page also claimed a fixed 60-day window while the corpus
span was 67 days. Stale precision is worse than an unavailable measurement.

**How it was verified** — Fixture reports prove that a newer one-pill report cannot hide older
pills; rendered-template assertions compare figures, n and dates with their source values and fail
when perturbed. Production values and smoke are recorded in issue #58. No new evaluation or LLM
spend was incurred.

**Files** — `dashboard/routes/pages.py`, `dashboard/templates/methodology.html`,
`tests/test_methodology_numbers.py`, `CHANGELOG.md`.

**Notes** — Briefing support uses factual, judged sentences in the current audit version over 30
days; analysis-only sentences stay out of the denominator, matching `eval/briefing_audit`. Missing
measurements render as unavailable, never template defaults. No schema or data writes.

## 2026-11-24 — Bound and diagnose the full-corpus facet scans

**What** — `/api/gal_facets` raises only its own DuckDB connection from the global 1500 MB cap to
4 GB, leaving every feed request unchanged. The two scans move into a testable helper and failures
write their traceback to the dashboard request log instead of disappearing with the task's stderr.

**Why** — The endpoint intermittently returned 500 after 8–17s, then answered from its ten-minute
cache. A fresh process at 1500 MB completed the real language and outlet scans in 0.267s and
0.378s, so an always-too-small query is not the explanation; cold/load-dependent peaks need
headroom, and future failures need their actual exception preserved.

**How it was verified** — Baseline fresh-process timings above; focused fixture tests cover the
result shape and a mid-scan memory failure returning no partial facets. Production uncached and
Mac smoke results are recorded in issue #73; the seven-day zero-500 observation is not claimed at
deploy time.

**Files** — `dashboard/routes/api_feed.py`, `tests/test_gal_facets.py`, `CHANGELOG.md`.

**Notes** — This deliberately does not raise `db.CONN_MEMORY_LIMIT` globally and does not change
facet semantics or retention. Rollback restores the previous route; no data changes.

## 2026-11-24 — Reduce Bluesky volume and drop misleading topic labels

**What** — The publication cap falls from 10 to 6 posts per trailing 24h, and every topic's cap is
2 (regions no longer get 5). Post text and link-card descriptions omit the topic name while keeping
source count, coverage span, explanation and evidence URL.

**Why** — The owner wants less volume. Broad regional pills are not reliable post classifications:
a Ukraine story appeared under United States and a Tyson Fury story under Europe. Removing the
label is more honest than presenting that weak signal as a topic.

**How it was verified** — Deterministic tests assert the 6/2 caps and that topic names are absent
from both rendered surfaces while the evidence payload remains. No real Bluesky post or LLM call
is made during verification.

**Files** — `pipeline/social_publisher.py`, `tests/test_social.py`, `CHANGELOG.md`.

**Notes** — Manual review still bypasses only the per-topic cap, never the total cap. No schema,
review-queue or candidate-selection change. Rollback reverts the publisher file.

## 2026-11-24 — Point the freshness countdown at the actual next prewarm

**What** — `next_eligible_at` is now the next scheduled run after the request, not the first run
after `generated_at + TTL`.

**Why** — Look-ahead intentionally refreshes before TTL expiry. The old countdown told readers
08:00 after the 02:00:51 global generation even though the new planner will regenerate at 05:00.

**How it was verified** — A regression test proves the schedule callback receives the current time,
not the later TTL boundary; focused briefing suites and the production timestamp are checked.

**Files** — `dashboard/routes/api_briefing.py`, `tests/test_briefing_freshness.py`, `CHANGELOG.md`.

**Notes** — Label-only follow-up to #75; generation behavior is unchanged.

## 2026-11-24 — Repair the gal_recent ART indexes and prune

**What** — Drop `idx_gal_recent_crawled` and `idx_gal_recent_url`, delete rows beyond the live
8-day retention cutoff, recreate both indexes, and checkpoint with dashboard and pipeline writers
quiesced. The exact index SQL is captured before deletion.

**Why** — Force-killed writers corrupted the ART indexes; every prune failed non-fatally. Preflight
measured **3,334,057 rows**, **511,902 older than 8 days**, spanning 2026-11-13 12:46 to
2026-11-24 01:47 UTC. The issue's 7-day wording was wrong: production deliberately retains 8 days
so the dashboard's 7-day table is a strict superset.

**How it was verified** — Before/after row counts, minimum/maximum timestamps and index definitions
are recorded in issue #43. Post-restart smoke and subsequent ingest prune results are reported there
rather than assumed. Owner approved the maintenance window before any writer was stopped.

**Files** — `data/gdelt.duckdb` (`gal_recent` only), `CHANGELOG.md`. Index definitions and repair
output are preserved under `data/repair_gal_recent_20261124/`.

**Notes** — Deleted mirror rows remain in `gal`; rollback for either index is its captured CREATE
INDEX statement. No retention policy or application code change. The 48-hour no-failure observation
remains outstanding at deploy time.

## 2026-11-24 — Prewarm looks ahead to the next scheduled run

**What** — Authenticated prewarm requests regenerate a cached briefing when it will expire before
the next eligible run, rather than checking only its age now. Refresh intervals are aligned to the
schedule: 3h/24h use 3h/9h TTLs on the three-hour grid; 6h/72h use 12h; 168h/720h use 24h.
`cache_plan()` and the server now use the same TTL table.

**Why** — At the 23:00 UTC run on 2026-11-23, global 3h was 2h58m02s old, so the server recorded
`skipped_fresh`; its next run was 02:00 UTC and it therefore reached readers 5h58m02s old. Look-ahead
alone cannot fix an 8h TTL on a 3h grid or a 4h TTL on a 12h schedule: those definitions guarantee
an overdue interval even when every generation succeeds.

**How it was verified** — Live reproduction above; **56 passed** across the new look-ahead tests,
briefing freshness/access and prewarm concurrency suites. Cases cover the 2h50m boundary, a genuine
30m-old 24h skip, the next-run invariant and all six refresh schedules. Production verification and
the required 24-hour max-age/spend measurement are recorded in issue #75, not assumed here.

**Files** — `pipeline/prewarm_briefings.py`, `dashboard/briefing.py`,
`dashboard/routes/api_briefing.py`, `tests/test_prewarm_lookahead.py`,
`tests/test_briefing_freshness.py`, `CHANGELOG.md`.

**Notes** — The 24h TTL moves 8h to 9h and 6h moves 4h to 12h to match when those caches can
actually be refreshed; their real prewarm slots do not change. Public `stale` still describes the
cache's age now, while look-ahead applies only to authenticated `prewarm=1` requests. No DuckDB
writes or schema changes. Rollback restores the backed-up planner/route files; no data rollback.

## 2026-11-23 — Raise the loader's DuckDB memory limit after checkpoint OOMs

**What** — `loader.DUCKDB_MEMORY_LIMIT` goes 8 GB to 12 GB, and the connection sets
`preserve_insertion_order = false`.

**Why** — Every ingest cycle on 2026-11-23 loaded rows and then failed FDA matching (38 times),
tagging (21) and the `gal_recent` prune (51) with `Failed to create checkpoint ... Out of Memory
(7.4 GiB/7.4 GiB used)`. All were swallowed as non-fatal, so `Ingest failed` was **0** and no monitor
saw it. The cost is invisible but real: tags are not written, which starves the pills, and FDA
matches stop.

**How it was verified** — `preserve_insertion_order = false` alone did **not** fix it: the 16:13
cycle still OOM'd at the tagger's `CHECKPOINT`, which is why the limit was raised as well. With
12 GB, the 16:16 cycle (no new files) and the 16:28 cycle (1,130 events) both completed FDA matching
and tagging with no error. **Neither carried a gkg+GAL load**, so this is promising but unproven —
the next cycles with `gkg` decide. The failing 16:13 cycle did carry gkg 1,586, so the comparison is
like-for-like only once one lands.

**Files** — `pipeline/loader.py`, `CHANGELOG.md`.

**Notes** — 12 GB on a 47 GB host; the ingest is the only writer, and readers use `db.py`'s separate
connection. If a full cycle still OOMs, the next levers are `SET threads = 1` and dropping the
explicit post-load `CHECKPOINT`s in `tagger.py` and `fda_matcher.py` — DuckDB checkpoints on its own
WAL threshold, so those calls buy little and fail at the ceiling. Tracked as gdelt-events#74.

## 2026-11-23 — Prewarm warms combos on a pool sized to the server's cap

**What** — `pipeline/prewarm_briefings.py` no longer waits for each combo in turn. A thread pool sized
to `dashboard/routes/api_briefing.py::REGEN_MAX_CONCURRENT` (2) warms the queue; each combo's outcome
is classified from the `last_attempt_outcome` the worker response already carries (`ok` /
`skipped_fresh` / `failed:<code>`); a combo told `failed:busy` is **deferred and retried once**, not
recorded as a failure; so is `failed:db_busy`, which the first pooled run proved is a transient lock
rather than a broken combo; a client timeout is reported as that combo's timeout. `warm()` returns an
`Outcome` instead of `True`/`False`/`None`, and the run summary now separates generated, still-fresh,
busy-skipped, failed and timed-out.

**Why** — Generation measured 238 s and 276 s end to end on 2026-11-23. A run has 34-40 combos, so a
serial loop needs ~2.5 h against a 3 h cadence and any slower generation pushes it over. The 07:00 run
that day logged `3 successful, 77 failed of 80 combos in 542.9s`: one generation outlived prewarm's
client timeout, kept holding a slot, and every following combo was refused in ~2 s. #6294add fixed the
slot (per cache key, cap 2); this fixes the loop that made the cap unreachable, because a serial
client can only ever have one generation in flight.

**How it was verified** — `tests/test_prewarm_concurrency.py` (10 tests, new) runs a real HTTP stub
that behaves like the route: one combo sleeps 10x the others and they still complete and *overlap*
with it; 8 simultaneous slow combos show the stub never seeing more than 2 in flight; a combo that
outlives the client timeout is recorded as `fail/timeout` while the other four return `ok` (no
cascade); a busy slot and a DuckDB lock are deferred, retried, and end `ok` with zero failures, while a
persistent provider failure stays a failure; every combo ends with an outcome both in the report and
in the stub's attempt record. The pool size is read from the server constant, not hardcoded, and a
test asserts the two agree. 25 tests pass in that file plus `tests/test_briefing_access.py` on the
Windows venv (`bee44b0`).

Measured live on the first pooled run, the **12:00 run on 2026-11-23** (80 combos: the widened 00/12
window set, and a catch-up queue because four days of runs had been cascading):

```
[13:19:32] done: 60 successful, 6 still fresh, 0 busy-skipped, 14 failed (0 timeout)
           of 80 combos in 4770.7s (2 workers, max in flight 2)
```

**79.5 min of wall time for 60 real generations** (per generation: min 33.8 s, median 160.1 s, max
282.2 s), against a 90 min target and a 3 h cadence; those 60 generations account for **155.1 min** of
generation time, so the pool ran at **1.95x** (serial would have been ~2.6 h and would have overrun
the cadence). **Zero `failed:busy` and zero timeouts**
— the two things the issue was about — and the run's own in-flight high-water mark was 2, i.e. exactly
the server cap. The skip lines landed inside the run (`6 still fresh`, logged while other combos were
still generating) instead of after a 20-minute wait. A deliberate two-combo forced run through the
same pool measured **231.1 s wall for 225.1 s + 230.6 s of generation** (max in flight 2, both `ok` in
`briefing_attempt_state` 5 s apart), which is the concurrency proof outside the scheduler.

The 14 failures were 3 × `failed:insufficient_articles` (`nih-news`, `va-news`,
`oss-vulnerabilities` — structural, they have no articles in a 3h window) and **11 × `failed:db_busy`**
in two clusters (`12:29:19`-`12:29:46`, 4-5 s each) — GDELT-Ingest holds the DuckDB write lock for
~30 s every 15 min and these combos hit it. That is what made them deferrable: they now retry once
after the queue drains, when the lock is gone.

**Files** — `pipeline/prewarm_briefings.py`, `tests/test_prewarm_concurrency.py`,
`tests/test_briefing_access.py` (two assertions updated for the new `warm()` contract and for
#6294add's per-key cap), `CHANGELOG.md`.

**Notes** — The 202/poll design from the issue was **rejected**: the synchronous POST response is
already the completion signal and already carries the attempt outcome, so polling
`briefing_attempt_state` would add a round-trip, a new endpoint contract, and a correlation race (the
state is keyed on `(view, hours)` with no run id, so one attempt cannot be told from another). The pool
alone removes the serialisation. `--force` was parsed but never used; it is now wired to `refresh=1`
(the scheduled task never passes it). Niche views (`va-news`, `oss-vulnerabilities`) still fail every
run with `failed:insufficient_articles` — structural, unchanged, and the summary now names it instead
of the generic "scheduled request failed". The measurement run's two forced `europe:24h`/`asia:24h`
regenerations were taken early (refresh, not prewarm) and wrote `trigger='prewarm'` history rows like
any other manual force; that is 2 rows of ~1400. The pool's high-water mark is the server's own cap:
a bigger pool cannot help, because `_try_start_regen` refuses the third request.

## 2026-11-23 — Prewarm waits 420 s, above the measured generation time

**What** — `warm()`'s client timeout goes 240 s to 420 s.

**Why** — Forced regenerations on 2026-11-23 took **238 s** and **276 s** end to end. At 240 s a
combo that succeeds server-side still records `failed:timeout`, so the new freshness line would read
"last attempt failed" for a briefing that had in fact just updated. 420 s is 1.5x the observed
maximum.

**How it was verified** — Measured from the forced `?refresh=1` responses for `europe` 3h and 24h
(276 s and 238 s). Constant change, compile-checked; the next scheduled run is the observation.

**Files** — `pipeline/prewarm_briefings.py`, `CHANGELOG.md`.

**Notes** — Still a stopgap. Generation latency (~4.5 min) makes a 3 h cadence over ~34 combos
arithmetically impossible sequentially (~2.5 h per run); #72's async request-and-poll is the fix.

## 2026-11-23 — Regeneration slots per key; threads cannot leak stale timing

**What** — Two fixes. (1) `_try_start_regen` refuses only the SAME cache key and allows up to two
concurrent generations, instead of one global slot. (2) The writer prompt's thread block now renders
each thread's age and forbids copying temporal or political claims out of a thread.

**Why** — Europe briefings were one to two days old. The 07:00 prewarm run logged
`3 successful, 77 failed of 80 combos`: a generation that outlived prewarm's client timeout kept the
single global slot, so every following combo was refused with `failed:busy` within seconds. The same
day's briefing also carried "secured at least 258 House seats ... tightening their margin ahead of the
2026 elections", traced to a thread created 2026-11-11 ("...aggressive agenda ahead of 2026
midterms") copied into a results sentence whose citation did not support it. CURRENT TIME
(November 23, 2026) and first/last-seen ages were both in the prompt; the writer ignored them because
thread text carried neither an age nor a prohibition.

**How it was verified** — Europe forced to regenerate: 3h -> `ok`, generated 2026-11-23 15:56:16,
8 articles, 276 s; 24h -> `ok`, 16:00:14, 12 articles, 238 s. Both had been 2026-11-21 20:2x. The
writer prompt built directly with a synthetic thread renders
`(tracking since 2026-11-11, 12d old)` and contains the new instruction next to CURRENT TIME.
Dashboard restarted to load both modules (PIDs 14068/25148 -> 27968/30468), healthy.

**Files** — `dashboard/routes/api_briefing.py`, `dashboard/briefing.py`, `CHANGELOG.md`.

**Notes** — Generation latency is now the binding constraint, and it is measured: 238-276 s per
briefing against a 240 s prewarm client timeout and a 3h cadence over ~20 views x 2 windows. At
~4.5 min each, 34 combos is ~2.5 h per run, so the cadence cannot hold sequentially no matter how
long the client waits. #72 (request without blocking, then poll `briefing_attempt_state`) is required;
a longer timeout only buys one more combo per run.

## 2026-11-23 — Prewarm waits long enough for a generation to finish

**What** — `warm()`'s client timeout goes 120 s to 240 s.

**Why** — `a9550ef` raised the briefing budget to 180 s per model call. A full generation measured
about 180 s end to end, so prewarm aborted at 120 s while the server kept generating; regeneration
holds a single global slot, so every following combo failed instantly with `failed:busy`. That is
the mechanism behind the ~92% prewarm failure rate, and it was introduced by the timeout raise, not
by the provider.

**How it was verified** — Constant change, compile-checked. The 12:00 run is the first to use it;
the skip rate and failure count for that run are the observation, recorded on #71/#72. Prior
evidence: one slow generation produced 77 failures in 9 minutes.

**Files** — `pipeline/prewarm_briefings.py`, `CHANGELOG.md`.

**Notes** — Stopgap. The real fix is for prewarm to stop waiting synchronously and poll
`briefing_attempt_state`, which #71 now writes, so one slow combo cannot block the rest.

## 2026-11-23 — Briefing freshness reports attempts, not promises (#71)

**What** — Three linked changes.

1. Every briefing generation attempt is now recorded per (view, window) in a new
   `briefing_attempt_state` table in `users.db`: `last_attempt_at`, `last_attempt_outcome`
   (`ok` / `failed:<code>` / `skipped_fresh`), `last_attempt_trigger`, `last_attempt_detail`,
   `last_success_at`, `consecutive_failures`, `attempt_count`, `failure_count`. A success resets
   the failure counter; a skip leaves it alone (a skip says nothing about the provider).
   `_generate_briefing` raises `BriefingGenerationError(code)` instead of returning `None`, so the
   code survives the call; `classify_generation_error` maps timeouts, gateway 429/5xx
   (`provider_unavailable`), other HTTP codes, a missing key and empty output onto the codes the
   reader sees.
2. `GET /api/briefing` (JSON and SSE) returns `last_attempt_at`, `last_attempt_outcome`,
   `consecutive_failures` and `next_eligible_at`, where `next_eligible_at` is the next
   **scheduled** prewarm run that may refresh the combo — not `generated_at + ttl`.
   `_fetch_briefing_events` no longer swallows a null connection or a query exception into an
   empty list: those now record `failed:db_busy` / `failed:event_query_failed`, so a database
   problem is not reported to the reader as "insufficient articles".
3. `updateFreshnessBar` (`dashboard/static/js/markdown.js`) renders observations only: while
   fresh, `Updated 12m ago · next ~15:00`; past the TTL, either
   `Updated 5h ago · last attempt 4m ago failed (provider_unavailable)` or
   `Updated 5h ago · update overdue`. The `any moment` branch is deleted, not special-cased.
   `GDELT-BriefingPrewarm` now repeats every 3 hours (8/day) instead of five fixed daily
   triggers, and `static/sw.js` CACHE is bumped to `gdelt-shell-v37`.

**Why** — Three definitions of "fresh" disagreed, and the visible one could only promise.
The 3h window's bar printed "Next update in any moment" for the whole band where a 3h briefing
was 3h-6h old (observed 2026-11-22 at 5h), because it computed `generated_at + ttl` client-side
and knew nothing about the schedule: prewarm ran 5x/day at 23/07/11/15/19 local — an **8h
overnight gap** (04:00→12:00 UTC) — against a **3h TTL**. Nothing recorded whether an attempt
succeeded, so the failure half was invisible.

Measured before the change (`data/logs/prewarm.log`, last 5 completed runs, 320 combos):
**skip rate 7.8%** and **fail rate 91.6%** (27 ok / 293 failed / 25 skipped); last 10 runs 8.3%
and 84.7%. So the promise was broken twice over. The dominant failure mode found while
measuring: one slow generation (observed **124 s** and **225 s** against the 180 s writer
timeout) outlives the prewarm client's own **120 s** timeout, and the server's single global
regeneration slot (`_regen_in_flight`) then answers every following combo with the stale cached
copy in ~0.01 s — logged as FAIL. 77 of 80 combos "failed" in 9 minutes this way on 2026-11-23
07:00 local. **That generation path is not changed here**; recording outcomes is what makes it
visible instead of invisible.

**How it was verified** — `tests/test_briefing_freshness.py` **16 passed** (the 15 new checks plus
`test_a_first_ever_skip_is_not_a_failure`, added after the live probe found that bug); the
pre-existing briefing suites still pass (`test_briefing_access`, `test_briefing_prompt`,
`test_briefing_threads`, `test_admin_metrics` → **29 passed**). The render assertions run the
shipped `markdown.js` in Node, not a Python copy of its strings.

Live, on rainbow-boi: task trigger read back as **one `MSFT_TaskTimeTrigger`, `Repetition.Interval
= PT3H`**, next run **12:00 local** (was `NextRunTime 11:00` under five daily triggers), action and
S4U principal unchanged. Dashboard restarted via the scheduled task; serving PIDs went
`27196/3376` (created 2026-11-22 19:44) → `30708/32184` (2026-11-23 10:14:01), `/api/stats` 200
with `latest 27m ago`.

Real payloads from the live API, rendered by the shipped bar:

| combo | payload | bar |
| --- | --- | --- |
| global 3h | `generated_at 14:45:20`, `next_eligible_at 20:00:00`, `skipped_fresh`, 0 failures | `Updated 31m ago · next ~15:00 · From 12 articles` |
| global 24h | `generated_at 12:01:45`, `next_eligible_at 23:00:00`, `skipped_fresh` | `Updated 3h ago · next ~18:00` |
| va-news 24h | `generated_at 2026-11-20 16:17:05`, `failed:insufficient_articles`, 1 failure | `Updated 2d ago · last attempt 1m ago failed (insufficient_articles)` |
| europe 3h | `generated_at 2026-11-21 20:21:28`, no attempt recorded | `Updated 1d ago · update overdue` |

A forced `?prewarm=1` on `va-news:24` wrote the failure row from the real code path (the view has
11 articles and cannot refresh), and a forced `?prewarm=1` on global 3h/24h wrote
`skipped_fresh`; the first-ever skip initially recorded `consecutive_failures=1`, which is why the
insert path now treats a skip as zero failures (bug fixed, row corrected, test added).

A forced `?refresh=1` on global 3h then reported `failed:insufficient_articles` in **3.9 s** while
the identical query in a fresh process returned **40 events** — the event fetch was swallowing a
null connection / query error into an empty list. It now raises `BriefingGenerationError` and the
attempt is recorded as `failed:db_busy` / `failed:event_query_failed`, pinned by two tests, so an
unreadable window is no longer labelled a quiet one. After that fix the forced refresh returned
**`ok`** (`cached: false`, `last_attempt_at == generated_at`, `consecutive_failures` back to 0,
178.7 s) and the live bar read `Updated 4s ago · next ~15:00`.
`tests/smoke.sh` from the Mac against :8015: **18/20**, both failures on `/api/gal_facets`
(HTTP 500 after 8-9 s), which also failed at 08:52 and 05:01 the same morning **before this
deploy** and is unrelated to the briefing path — see Notes.

**Files** — `dashboard/briefing.py`, `dashboard/routes/api_briefing.py`,
`pipeline/prewarm_briefings.py`, `dashboard/static/js/markdown.js`, `dashboard/static/sw.js`,
`dashboard/templates/index.html` (markdown.js `?v=32`), `deploy/tasks/GDELT-BriefingPrewarm.xml`,
`tests/test_briefing_freshness.py`, `tests/js/freshness_bar.mjs`, `tests/cic/briefing-freshness.md`,
`CHANGELOG.md`.

**Notes** — The attempt state is a state table, not a second history log: `briefing_history` is
the append-only archive of *successful* generations with a `NOT NULL` briefing body and is read by
the Bluesky publisher, so failed attempts (no body) do not belong there, and "last attempt /
consecutive failures" is one row per combo by definition. It lives in SQLite beside
`briefing_cache`; the article DB is DuckDB single-writer and a status row must not contend with
ingest.

`pipeline/prewarm_briefings.py::scheduled_hours` now keys on **local** hours, not UTC. The trigger
is a local-clock repetition, so a UTC test made the widened 6h/72h/168h/720h windows depend on the
DST offset — at UTC-4 no run lands on hour 0 or 12 and they would have stopped refreshing for
eight months a year. Behaviour in EST is unchanged (00 local still carries 6h/72h/168h/720h).

Rollback: revert the commit (payload additions are additive and an old client ignores them); drop
`briefing_attempt_state`; restore the five daily triggers recorded in the deployment report
(`23:00`, `07:00`, `11:00`, `15:00`, `19:00` local, `MSFT_TaskDailyTrigger`, `DaysInterval=1`).
`scripts/set_prewarm_cadence.ps1 -Hours <n>` re-applies a cadence and `-DryRun` prints the current
one; Windows rejects an *indefinite* repetition duration through the object model ("Duration
P99999999DT23H59M59S ... out of range"), so the repetition carries `P3650D` and would stop in
2036 if it is never revisited.

**Outstanding** — the skip-rate claim is a 24-hour observation and is **not** claimed here. The
baseline measured before this change was 7.8% skip / 91.6% fail over the last 5 prewarm runs; the
3h cadence against a 3h TTL should lift the skip rate above 20% while the deep failures behind the
`failed:busy` cascade are worked separately. Also unrelated but observed while verifying:
`/api/gal_facets` intermittently 500s after 8-17 s on its full-`gal` `GROUP BY` (05:01, 08:52,
10:17 on 2026-11-23, i.e. before and after this deploy); it needs its own issue.

## 2026-11-22 — Judge and briefing timeouts raised; judge latency published

**What** — `pipeline/pill_eval.py` gains `JUDGE_HTTP_TIMEOUT_S = 180` (was a hardcoded 90),
shared by the production judge (`pill_judge` imports `_judge_call` from it) and the eval
harness. `dashboard/briefing.py` raises its model-call timeout from 90 s and 120 s to 180 s.
Every judge HTTP attempt is now timed and published as `judge_latency` (n / p50 / p95 / max) in
`data/pill_judge_health.json`, alongside the `db_hold_s` / `judge_s` fields added by #70.

**Why** — Judging and briefing generation were failing continuously, not occasionally. A
judge-sized call (20 candidates, max_tokens 6000) measured **95.9 s** and **71.5 s** on
2026-11-22 against a 90 s client cap, so any call landing in the slow tail became
`provider_unavailable after 3 attempts`, opened the circuit, and halted the whole judging
cycle. The same cap took the briefings with it: prewarm runs that day succeeded on 25/120,
15/80, 4/40, 4/40 and 15/120 combos. 1,143 such timeouts are in the log since September.

This is throughput, not availability: idle 5-token probes return in **1.3 s**, every call
answers 200 with correct output, and the gateway shows no 5xx. At 442 output tokens in 95 s
(~5 tokens/s) the bottleneck is provider-side queueing under load. The judge alias resolves to
Venice Private with no gateway fallback, yet some responses arrive as `e2ee-gpt-oss-120b-p` —
that substitution is Venice-side and is the slower path (95.9 s vs 71.5 s).

**How it was verified** — After deploying, four consecutive pill-category runs logged
`3/3`, `3/3`, `2/2`, `3/3 batches (100%), failures=0` where the two cycles before the change
had halted with `halted_on_judge_failure`. The scorer still closes its read connection first
(`read connection held 7.6 s and closed before judging`). 18/18 pill tests pass. Dashboard
restarted to pick up `briefing.py` (PIDs 30620/30256 -> 3376/27196, healthy in 14 s), then
`/api/stats` and `/` returned 200.

**Files** — `pipeline/pill_eval.py`, `pipeline/pill_scorer.py`, `dashboard/briefing.py`,
`CHANGELOG.md`.

**Notes** — The `judge_latency` field appears in the receipt at the end of the next completed
cycle; the deploy landed mid-cycle, so the first receipt after it was still the old shape.
A judge cycle now runs longer, and one was still working when the following scheduled run
began — the task's instance policy and the 15-minute cadence both need checking before this is
called settled (a duplicate run would re-judge and re-pay). If p95 stays near the new ceiling,
the next lever is `reasoning_effort: "low"` for judge calls, which changes judgement behaviour
and must be A/B'd against the existing verdict corpus and the `pill_eval` precision harness —
not switched blind. Max tokens and batch size were deliberately left alone: at 442 tokens the
response is already lean, so the cost is throughput, not volume.

## 2026-11-22 — Pill scorer closes its read connection before judging

**What** — `pipeline/pill_scorer.py` splits `score_new`'s per-chunk work into `plan_batch` (the
read-only pass: candidate selection, `_existing_tags`, `_judged_tags`, `_fda_candidates`,
`crawled_at`, titles, cosine scores) and `judge_plan` (the LLM loop, which needs no database at
all). The read-only connection is opened once, closed as soon as every chunk is staged, and not
reopened until the existing single write burst. The staging lookups were also collapsed — see
Notes; they are the part of the hold that did not move by closing the connection alone.
`stage_batch` remains as the plan+judge
combination for callers that already hold a connection, documented as the pattern not to use
across judge calls. The scorer now records `db_hold_s` (read-connection lifetime) and `judge_s`
in its summary line and in `data/pill_judge_health.json`, and logs the hold the moment it ends
rather than at the end of the run.

**Why** — DuckDB allows many readers *or* one writer, never both. `score_new` held its read-only
connection across `pill_judge.judge(...)` — minutes of gateway round-trips — so the ingest's
writer could not open `gdelt.duckdb` for the whole judging loop. Measured from
`data/logs/embed_new.log` (runs since 2026-11-20, n=199; `elapsed_s` is an upper bound on the
hold because the connection was open for essentially the whole run): **median 306 s, p95 1041 s,
max 1760 s**. The ingest's log for 11-22 shows **24 `Ingest failed`** lines and **3 `Ingest
deferred`** lines, all three deferrals naming `embed_new_articles.py` (and therefore
`pill_scorer`) as the competing holder. `bb98352` stopped the data loss by queueing and then deferring by name, but
with a 240 s wait ceiling and a 306 s median hold most contended cycles still deferred. This
removes the cause rather than paying for it.

**How it was verified** — `tests/test_pill_scorer_connection.py`, **4 tests, all passing** on the
host venv (`.venv\Scripts\python.exe -m pytest tests\test_pill_scorer_connection.py -v`).
`test_judge_is_called_with_the_read_connection_closed` wraps the scorer's connection and asserts
inside the monkeypatched judge that it is already closed — mutating `score_new` to keep the
connection open fails that test plus both equivalence tests. A companion test pins exactly one
read open and one write open, in that order, and a third drives a judge failure (`judge() -> None`)
to prove the failure path also closes first, writes nothing and holds the watermark. The
equivalence tests compare a fixture database
against `tests/fixtures/pill_scorer_golden.json`, which was generated by running that same
fixture through the **pre-change `stage_batch` at `bb98352`**: judged count 6, judge calls and
per-category URL order (`ai_general`: u1,u2,u3; `supply_chain`: u10,u4; `meddev`: u9), 4 inserts,
2 demotions, and the final `article_tags` contents are identical. The fixture covers a keyword
row replaced by a judge row, a keyword row demoted, a semantic-net candidate, a strict pill
rejecting `borderline`, an already-judged skip, a candidate with no usable title, the
`gal_recent` → `gal` fallback, a custom pill (pure cosine, no judge) both tagged and skipped, an
FDA match candidate, and an approved article with no `crawled_at` (no insert, keyword row kept).
Mutation-checked by relaxing the demotion predicate: both equivalence tests fail.
`tests/test_pill_judge_resilience.py`: **13/13 passing**; only its two scorer monkeypatch targets
moved from `stage_batch` to the new pair, assertions unchanged. Live, first cycle on the split
(18:07): the read connection was held **11.9 s** and the judge ran for 276 s with it closed. That
11.9 s was still the wrong shape, so the lookup queries were collapsed as well (see Notes):
timed on the live URL set (9,181 URLs, 19 pills), `plan_batch` now stages in **3.5 s cold / 1.7 s
warm** and the 18:22 cycle logged `read connection held 8.3s and closed before judging` against a
**306 s median / 1041 s p95 / 1760 s max** before; the next cycle held **7.2 s**. The ingest side
moved with it: the 18:28:46 cycle ran *inside* the scorer's judging window and opened the writer
immediately — `Fetching latest GDELT files...` → `Loaded events/mentions/gkg` → `GAL loaded:
2,619 articles` with no `DB lock conflict` line. Before the change, the same overlap at 17:28:52
logged `DB lock conflict … waiting up to 240s` against the embedder and then deferred at
17:32:53.

**Files** — `pipeline/pill_scorer.py`, `tests/test_pill_scorer_connection.py` (new),
`tests/fixtures/pill_scorer_golden.json` (new), `tests/test_pill_judge_resilience.py`,
`CHANGELOG.md`.

**Notes** — The first live cycle on the split still held the connection for 11.9 s, all of it in
the staging lookups: `_existing_tags`/`_judged_tags` queried `article_tags` once per 400-URL chunk
per pill — 19 pills × 2 queries × ~20 chunks — and each chunk made DuckDB scan the category's
index range again. Measured on the live URL set: 41.24 s for the tag lookups. Two changes: the
URL set now goes to DuckDB as one `IN (SELECT unnest(?))` list parameter per category (41.24 s →
4.32 s, identical result sets checked on the live category counts), and `plan_batch` groups all
pill categories into one query for existing tags and one for judged tags (38 scans → 2 queries).
`gal`/`gal_recent` keep their two-step ≤400-URL shape deliberately (the 25M-row point-lookup
gotcha). Rejected: judging one chunk at a time and reopening the connection between chunks —
the acceptance criterion is no reopen before the write burst, and at the default 50,000-row
chunk with the 50,000-row backlog guard there is normally exactly one chunk. Rejected: a second
short read connection just before writing to re-fetch `crawled_at` — the staging pass already
has it. `db_hold_s` excludes the wait to *acquire* the connection (that is the ingest's budget,
issue #44, and untouched here); it is measured from the moment `_open_read()` returns to the
`close()`. The judge itself is untouched: model, intents, `BATCH`, `ACCEPT`, strictness, caps,
`JUDGE_WORKERS`, `SEM_NET` and `SUFFIX` are all as before, and no backfill was run.
`rescore_pills.py` already judged with no connection open and is unchanged. The plan assets for
multiple chunks are held in memory until judging ends — bounded by the `MAX_LAG_ROWS` guard
(≤ ~52k URLs), so a cycle at the guard's edge plans 2 chunks, not an unbounded backlog.
**Residual / unverified at commit time:** the 7-day deferral rate belongs to #44; and the
gateway was returning `provider_unavailable` on several pills during this work, so the live
cycle cannot demonstrate a fully clean judgement — the hold, which is what this change moves,
is independent of judging.

## 2026-11-22 — Ingest queues behind the DuckDB reader, then defers by name

**What** — `pipeline/loader.py::_open_connection` now waits on a time budget instead of 20
retries with backoff (~82 s), logs how long it waited and who released the file, and on
exhaustion raises `DbLockTimeout` carrying the competing process's **PID, executable and
command line** (or `holder unknown`). The ingest computes its wait *per cycle* from the
scheduled task's own `ExecutionTimeLimit` (`ingest_lock_budget`: 240 s wait ceiling, 240 s
reserved for the work that follows, 540 s cycle target inside the 600 s hard limit), and
turns a timeout into a first-class **deferral**: one `Ingest deferred (database held): …`
WARNING naming the holder, `exit 3` (non-zero, so it never looks like success — issue #42),
and the next cycle re-reads the trailing two-hour window from `5920e81`. Backfills keep a
1800 s budget, short-lived writers inside a cycle keep 90 s.

**Why** — Cycles were dying with `_duckdb.IOException: IO Error: Cannot open file
"...gdelt.duckdb": The process cannot access the file because it is being used by another
process`, and the log never said who held it. Measured across the four rotated
`data/logs/ingest.log*` files (2026-05-28 → 11-22): **159 `Ingest failed` lines, 155 of them
this lock error**; 699 contention episodes, of which **151 gave up**. The rate is worse than
the 4% the issue recorded — 15 failures on 11-20, 33 on 11-21, 26 on 11-22, out of 96
cycles/day (16–34%) — because ingestion only started running normally again on 11-19.

**Who actually holds the file** — The DuckDB message names the holder in 155 of the 159
give-ups, and every named holder is a Python process; the one behind the 16:00:14 failure on
11-22 was PID 7864, a child of 29632, both `pipeline/embed_new_articles.py`. The long-lived
reader is `pill_scorer.score_new`: it opens a read-only connection and holds it across the
LLM judging loop (`stage_batch` → `pill_judge.judge`). That connection lifetime was measured
from `data/logs/embed_new.log` (`elapsed_s`) over the previous three days, 195 runs: **median
302 s, p95 1041 s, max 1760 s** (all-time max 8931 s on 09-26, a hung judge).

**Why the wait is 240 s and not 1800 s** — The first design sized the wait to cover the
longest measured hold (1800 s). Checking the task before deploying showed
`ExecutionTimeLimit PT10M` on `GDELT-Ingest`: Task Scheduler kills the process at ten
minutes, so a 30-minute wait would be **killed mid-wait — no load, no `Ingest failed` line, a
terminated task result**, which is the exact silent-failure shape issue #42 exists to
eliminate. Covering a 1760 s reader hold is therefore impossible without changing the task
definition (out of scope for this issue), so the fix queues for what the window can afford
and defers the rest by name. Measured cycle work since 11-20 (n=256): median 79 s, p99
152 s, max 386 s — hence the 240 s reserve. The live run at 16:13:46 that cycle day made
the point: it waited **445 s** and then loaded 1,813 events / 7,130 mentions / 4,107 gkg and
3,719 GAL articles, finishing 491 s after it started — a recovered cycle, but only 109 s
short of being killed.

**How it was verified** — `tests/test_loader_lock_retry.py`, **6 tests, all passing** on the
host venv (`.venv\Scripts\python.exe -m pytest tests\test_loader_lock_retry.py -v`), using a
real second interpreter that holds the write lock: a 4 s hold is waited out and the open
succeeds (`opened after waiting`); a 1.5 s budget raises `DbLockTimeout` naming the holder's
PID and its **resolved command line**; an uncontended open returns in under 5 s; and the
budget arithmetic is pinned so `elapsed + wait + reserve` can never reach the task limit.
Mutation-checked by reintroducing six behaviours one at a time — the old 82 s budget, giving
up on the first conflict, dropping the holder from the log, dropping the command line,
raising the raw error untyped, and exiting 0 on a deferral — **each mutation failed exactly
one test**. The parsing test pins the exact production message text from `ingest.log`.

**Files** — `pipeline/loader.py`, `pipeline/gal_loader.py`, `pipeline/gdelt_ingest.py`,
`tests/test_loader_lock_retry.py`, `CHANGELOG.md`.

**Notes** — Rejected: a 1800 s wait (killed by the task limit, above). Rejected: a cooperative
reader/writer lock file — the readers are 15+ processes including the live dashboard, and
making readers queue turns a one-writer problem into a site-wide one. **Residual:** holds
longer than ~4 minutes now defer instead of loading; the slot is picked up by the next cycle
(15 min later, `MultipleInstancesPolicy=IgnoreNew` so triggers do not pile up) and the 2-hour
lookback means no data is lost. **Root cause left in place:** `pill_scorer` holding a
read-only connection through minutes of LLM calls is the actual defect (the same anti-pattern
the DuckDB rules forbid for writes); shrinking that hold is the follow-up that would make
this budget unnecessary and would let the wait shrink again. **Unverified:** acceptance
criterion "7 consecutive days with zero `Ingest failed`" needs its observation window, which
starts at this deploy; it is measured by counting that line per day plus the existing
freshness gate (`GDELT-PipelineCheck`, which returns a non-zero task result and posts to the
news feed), and by counting `Ingest deferred` lines, which must stay rare and name a holder.
Finally, the venv `python.exe` re-execs the base interpreter, so one scheduled run is two
PIDs with identical command lines — that is why `embed_new.log` carries every summary twice,
why DuckDB names the interpreter child rather than the launcher, and why the new test
identifies the holder by self-reported PID instead of the `Popen` handle.

## 2026-11-22 — Freshness gate: make the failure actually surface

**What** — Three follow-ups to the gate in the entry below. (1) Failures and recoveries
post one line to the fleet news feed on snambiar-linux over the existing ssh key,
throttled to the first failure and every 12th (~3h) after, so a long outage neither goes
silent nor spams. (2) The `GDELT-PipelineCheck` wrapper now waits for python and returns
its exit code (`WScript.Quit rc`), so a failing check reaches `LastTaskResult`. (3)
`_post_news` passes `ssh -n` and `stdin=DEVNULL`; without them the child inherited the
caller's stdin and blocked until the 25s timeout.

**Why** — The gate could see a stall but nothing was told. The wrapper was
`WScript.Shell.Run cmd, 0, False`, so every failing run reported 0 and the record was a
log nobody reads — the same shape as the 69-hour outage. Confirmed live at 19:18Z: the
log said FAIL while `LastTaskResult` said 0.

**How it was verified** — Wrapper: a throwaway task running the check against a
deliberately stale fixture DB returned last-task-result **1** (0 before the change), and a
synthetic wrapper whose command exits 7 yielded ERRORLEVEL 7. Delivery: the same drill
under the S4U principal logged `news delivered=True` and wrote `delivered: true` to the
alert record, in about a second. Transport from an S4U task to snambiar-linux confirmed
independently (ssh echo returned rc 0; key present; OpenSSH on PATH). Tests: 9/9, with
delivery suppressed by `GDELT_FRESHNESS_NO_DELIVER` so stale fixtures cannot announce a
fake outage. The production task needed no re-registration — its action already pointed at
the wrapper, so replacing the file was enough.

**Files** — `pipeline/pipeline_health.py`, `tests/test_freshness_gate.py`,
`scripts/register_pipeline_check.ps1`, `CHANGELOG.md`, and on the host (outside the repo)
`C:\Users\siddh\bin\gdelt_pipeline_check_hidden.vbs`.

**Notes** — A console-less Python (e.g. running the module from an ssh session) still
blocks on ssh until the timeout; under the real task the wrapper supplies a console and it
works in about a second, so the timeout stays as the guard rather than the path. The news
feed was chosen over beardy's Matrix credentials and over beardy's private SQLite inbox:
no new credential, and it lands where the whole fleet already looks. The 60-minute
threshold is a single constant; raise it if slow upstream periods start producing false
FAILs.

## 2026-11-22 — A freshness gate: the check the 69-hour stall needed

**What** — `pipeline.pipeline_health` gains a `freshness` check. It reads
`SELECT max(gal.crawled_at)` on a read-only connection and reports **FAIL** when the newest
row in the corpus is more than 60 minutes old. A failure is logged at ERROR and written to
`data/alerts/freshness.json` (state, measured age, limit, first failure, consecutive count);
the next healthy cycle rewrites that record to `state: recovered` instead of deleting it.
`pipeline/gdelt_ingest.py::run_ingest` now logs the lock holder at ERROR and **exits 2**
instead of returning 0 when `acquire_lock()` declines to run. `--only` and `--db` were added
to the health check so the gate can be pointed at a fixture instead of the live corpus.

**Why** — Ingestion was dead from 2026-11-16 18:45 EST to 2026-11-19 15:28 EST — 69 hours —
and every automated check reported success the whole time. `GDELT-Ingest` exited 0 on ~277
cycles with `Another ingest is running, exiting.`, `GDELT-PipelineCheck` recorded
LastTaskResult 0, and `/api/stats` returned 200 with `latest_ago: "2d 20h ago"`. The existing
checks assert on file mtimes and HTTP bodies; none of them can see a corpus that stopped
growing, and an ingest that declines to run was indistinguishable from one that succeeded.
Commit 5920e81 removed the specific trigger (a zombie PID) but not the blind spot.

**How it was verified** —
- `tests/test_freshness_gate.py`: **9 passed** against the repo venv, including two that run
  the real `check_freshness()` against a DuckDB fixture (3 h stale, 10 min fresh).
- Mutation test, real module, stale fixture: `--only freshness --db stale.duckdb` printed
  `FAIL freshness newest article 180 min old (limit 60); last row 2026-11-22 16:14:14Z` and
  **exit code 1**. Same command against a 10-minute fixture printed `HEALTHY: 1/1` and
  **exit code 0**.
- Mutation of the rule itself (threshold 60 → 600 minutes): **4 of 9 tests fail**; restoring
  the rule returns 9/9. The suite has teeth.
- Lock-decline path, with a live PID in a copy of the tree: exit **2** and
  `ERROR gdelt_ingest: Another ingest is running: ...\.ingest.lock held by PID 14664.
  Declining to run; exiting 2.` in both stdout and `ingest.log`.
- Live corpus, read-only, 2026-11-22 19:14:52Z: `newest article 103 min old (limit 60);
  last row 2026-11-22 17:32:00Z` — FAIL, exit 1. Cross-checked independently:
  `max(crawled_at) = 20261122173200` against 19:14:52Z. (Ingestion was in fact stalled at the
  time — issue #44's DuckDB lock contention — so the gate's first real verdict was correct.)
- Cost of the new check: `max(gal.crawled_at)` measured **132 / 138 / 148 ms** on the 40 GB
  live DB (3 runs). No writes to the database.

**Files** — `pipeline/pipeline_health.py`, `pipeline/gdelt_ingest.py`,
`tests/test_freshness_gate.py` (new), `CHANGELOG.md`.

**Notes** —
- **No alert channel was wired, deliberately.** There is no channel in this repo that this
  host can reach without inventing a credential. `social_store.list_pending_notify()` is
  Bluesky-candidate specific and is polled by beardy (writing a fake candidate would corrupt
  it); beardy/Matrix has no HTTP ingress and its credentials live on snambiar-linux, not on
  rainbow-boi; the `~/news` feed on snambiar-linux *is* reachable from rainbow-boi with the
  existing ssh key (BatchMode verified) but it is a pull-based change log, not a push alert.
  So delivery is one function, `notify_freshness_unhealthy()`, which logs ERROR and writes
  the JSON record, and returns False because nothing was delivered. The record is shaped like
  a sender's payload so a channel can be added without re-deriving the facts.
- **The scheduled-task result is still 0 even when the check fails.** The task action is
  `wscript.exe gdelt_pipeline_check_hidden.vbs`, and the wrapper launches the check with
  `WScript.Shell.Run cmd, 0, False` — fire-and-forget, so `wscript` exits 0 immediately and
  the python exit code is discarded. Observed on 2026-11-22: the log carried
  `FAIL ingest` + `PROBLEMS: 4/5` at 18:18, 18:33, 18:48 and 19:03Z while
  `LastTaskResult` stayed 0. Fixing it means editing the wrapper **and** re-running
  `scripts/register_pipeline_check.ps1` (a task re-registration), which issue #42's scope
  forbids. Until then the log is the record.
- `data/.freshness_pause` (first line = reason) downgrades the check to WARN during
  deliberate stops such as `prep_rebuild.ps1`, so planned maintenance is visible rather than
  either alarming or silently passing.
- A database held by the ingest writer is normal, so the check retries 3× then reports WARN
  `skipped:` — it can never turn a busy DB into a false freshness alarm. `check_ingest`
  (data_version.txt age) is what covers a writer that is stuck rather than busy.
- The module docstring claimed Task Scheduler records the exit code in `LastTaskResult`; that
  was wrong and is corrected in place.

## 2026-11-19 — Ingest wedge: zombie PID lock + gkg publication lag

**What** — Two ingest fixes. (1) `_pid_alive()` now asks `GetExitCodeProcess`
whether the process is `STILL_ACTIVE` instead of trusting `OpenProcess()` to
succeed. (2) `run_ingest()` uses a new `fetch_recent_slots()` that re-checks the
trailing 8 fifteen-minute slots (2 hours) across export/mentions/gkg instead of
only the newest slot, and loads every file in that window rather than only the
ones downloaded this cycle. `load_file()`/`load_gal_file()` still skip anything
already in `_ingest_log`/`_gal_ingest_log`, so both halves are idempotent.

**Why** — Ingestion had been dead for 69 hours (2026-11-16 18:45 EST →
2026-11-19 15:28 EST) and nothing alerted. A run crashed with exit code
`0xC0000409` after its Tagger stage, leaving `data/.ingest.lock` holding PID
30660. That PID was gone from the process table but Windows kept a terminated
process object alive, and `OpenProcess()` succeeds on that object — so the lock
called a long-dead ingest "alive" and every 15-minute cycle logged `Another
ingest is running, exiting.` and exited 0. The site looked up: `/api/stats`
returned 200 with `latest_ago: 2d 20h ago`, `/api/articles` returned 0 for 3h,
6h and 24h and 80 for 72h, and the front page silently auto-widened every time
window 3h → 6h → 24h → 72h (reproduced in a browser: clicking 6h printed
`No articles in the last 6h — showing the last 3 days` and moved the pill to
72h). Every topic pill also forces its own `default_hours: 24`, so the two
together read as "it keeps going back to 24h" — but the cause was zero data,
not a default.

Separately, GKG had been frozen at 1,035,490 rows since the same moment.
Upstream GDELT publishes `gkg.csv.zip` roughly 45-60 minutes *after* the
matching export file. Because the fetcher asked only for the newest slot, it
404'd on gkg every single cycle and never looked back — a permanent, silent
loss of one of the two corpora.

**How it was verified** — Lock: `_pid_alive(os.getpid())` True, and
`_pid_alive(30660)`/`_pid_alive(999999)`/`_pid_alive(0)` all False, where the
old code returned True for 30660. GKG: the 15:58 cycle logged
`Recent-slot scan: 8 slots -> 19 files (16 to fetch, 3 already on disk)` and
`Loaded — events: 8892, mentions: 29481, gkg: 6466`, after three days of
`gkg: 0`; `gkg_articles` moved off 1,035,490 and `/api/stats` `latest` now
agrees with `latest_display`. Self-healing: the 75-minute maintenance window
taken for the backfill was absorbed automatically by the 17:28 cycle
(`GAL loaded: 4498`, gkg scanned 13,539) with no manual catch-up.
Gap restoral: 911 event/gkg files (1.5 GB) and 735 GAL files downloaded in
4.5 min with the site up, then loaded as 441,196 events / 1,028,892 mentions /
372,966 gkg and 1,404,170 GAL rows, 0 errors (172 GAL files skipped as already
loaded — idempotency working after the first failed attempt). `gal` is
now 38,084,330 rows with Nov 16-19 at 452,999 / 465,764 / 483,931 / 417,072
per day (no hole). `tests/smoke.sh` 20/20 against prod. Raw feed totals with
`order=date`: 3h 15,928, 24h 441,987, 168h 2,364,861.

**Files** — `pipeline/downloader.py`, `pipeline/gdelt_ingest.py`,
`CHANGELOG.md`. Prod backups in `_backup_20261119_155018/`.

**Notes** — The backfill hit DuckDB's checkpoint OOM twice (`memory_limit=8GB`,
`7.4 GiB/7.4 GiB used`) because the three `gal` indexes were live during a
735-file bulk insert. The loader's own docstring prescribes drop-load-recreate;
doing that with `memory_limit=20GB` worked (index recreate 43s / 74s / ~7 min
on 36.7M rows). Anyone doing another bulk GAL load should drop
`idx_gal_crawled/domain/url` first.

**Known limitation, not fixed here**: the 69-hour gap has no embeddings and no
clusters. `embed_new_articles.py` only scans the trailing 2 hours, so the
backfilled articles will never be picked up by the incremental pass, and
`build_clusters.py` ages out unembedded articles beyond `STALE_MINUTES`. The
date-ordered feed, briefings and pills on recent windows are unaffected; the
importance-ranked feed and semantic search will be thin for Nov 17-19.
Closing it needs `backfill_embeddings.py --hours 72` (~1.4M articles at the
measured 57/sec ≈ 7 hours of GPU), then a cluster pass.

Also worth a ticket: `gdelt_backfill.py` and `gdelt_gal_backfill.py` filter UTC
file timestamps against naive `datetime.now()` / `datetime.now(tz=None)`, which
silently drops the last ~5 hours of every backfill in EST. This session passed
explicit UTC datetimes to work around it.

## 2026-11-14 — Repo hygiene pass 4: task snapshots, stale references, lint gate

**What** — No application behaviour changed. Four things. (1) `deploy/tasks/`
is now generated output: `deploy/export_tasks.ps1` re-exports the live scheduled
tasks, and the checked-in XML was regenerated from the host (17 files, up from
15). (2) Seven documents/scripts/comments that pointed at paths that no longer
exist were corrected. (3) A ruff lint job was added to CI. (4) The T-004
worktree was audited and found superseded — report only, nothing changed.

**Why** — The XML directory was hand-maintained and had drifted: it described a
15-minute python ingest as "wscript, hourly" until `9ee40ee`, claimed the embed
watchdog was enabled, and omitted two live tasks entirely. A snapshot nobody
re-derives is worse than no snapshot, because it reads as authoritative.
Separately, the root entrypoint move into `pipeline/`/`scripts/` left four
documents describing the old layout, two scripts referencing helper files that
do not exist, and no automated check that caught any of it.

**How it was verified** — Live export differenced against the checked-in copy
task by task: 8 tasks were registered `LogonType S4U` while the file said
`InteractiveToken`; `GDELT-Ingest` gained a `WorkingDirectory` and a re-dated
`StartBoundary`; `GDELT-SocialPublisher` and a second `OllamaServe` task were
missing from the repo; `GDELT-BriefingAudit.xml` was stored as UTF-16, i.e. an
undiffable binary blob. `GDELT-Ingest`'s action runs python directly, not
through a VBS shim, which the deploy note in the flat-root entry denied — that
note was corrected. Regenerated by running `deploy/export_tasks.ps1` on the
host into a temp directory and copying the result back, so the committed bytes
are exactly what the script produces. Lint gate starts at zero violations and
exits 1 when an undefined name is injected. `pytest -m "not live"` → **130
passed, 1 skipped** before and after every commit.

**Files** — `deploy/export_tasks.ps1`, `deploy/tasks/*` (+2, +README),
`gdelt-api-reference.md`, `scripts/rebuild_dev_slice.ps1`,
`pipeline/build_gal_recent.py`, `pipeline/gdelt_status.py`, `pipeline/schema.py`,
`.github/ISSUE_TEMPLATE/task.yml`, `.github/workflows/tests.yml`, `ruff.toml`,
`requirements-lint.txt`, `requirements-dev.txt`, `README.md`, `CLAUDE.md`.

**Notes** — Live state worth acting on separately, recorded here because the
snapshot now proves it: `GDELT-EmbedWatchdog` is **disabled** on the host; two
tasks serve Ollama (`Ollama-Serve`, registered by the repo, and `OllamaServe`,
registered by nothing in the repo). The lint gate deliberately
excludes the default `E4/E7/E9/F` set (170 violations: `E402` 44, `F401` 33),
`E501` (943) and import sorting (74), because enabling them means a code change,
not a config change. Eleven tasks still have no registration script; that is
what keeps `deploy/tasks/` alive.

## 2026-11-14 — Repo hygiene: collectable tests, CI, licence, screenshots

**What** — No application behaviour changed. The test suite runs end to end:
`test_social_title.py` is collectable, the social review test asserts the
post-`d4a20ca` TID record key, and the live-network SSR module is marked `live`.
Added a GitHub Actions workflow, an MIT `LICENSE`, README screenshots, and repo
topics/homepage.

**Why** — `python -m pytest tests/ -m "not live"` died with INTERNALERROR:
`tests/test_social_title.py` had a module-level `sys.exit()`, so pytest aborted
during collection and none of its 18 checks ran. `test_social.py` still asserted
`publisher._record_key`, deleted in `d4a20ca` when bsky.social began rejecting
non-TID record keys — a permanently failing test. With no CI, none of this
showed up on push, and the repo presented as unmaintained.

**How it was verified** — `python -m pytest tests/ -m "not live"` →
**125 passed, 1 skipped, 36 deselected** (was: collection crash). Same result in
a clean Python 3.13 venv built from `requirements.txt` + `requirements-dev.txt`.
First Actions run (43616780395) green with the same 125 passed. Deliberately
corrupting the persisted record key makes the social test fail, so the rewritten
assertion is not vacuous.

**Files** — `tests/test_social_title.py`, `tests/test_social.py`,
`tests/test_ssr.py`, `.github/workflows/tests.yml`, `README.md`, `LICENSE`,
`docs/assets/home.png`, `docs/assets/curated-view.png`, `docs/assets/event.png`.

**Notes** — `test_ssr.py` fetches gdeltmonitor.com and needs a warm SSR cache;
it was never marked `live`, although `tests/README.md` and `pytest.ini` both say
the default offline profile excludes the live layers. The marker is a
classification fix, not a weakened assertion: it still runs under `-m live`.
Separately, several curated views (e.g. `geopolitics-conflict`) served **0**
rendered articles from production while this was checked — worth its own look.

---

## 2026-11-12 — Pre-warm the region feeds (and why the pills looked cold)

**What** — `pipeline/warm_feed.py` gains `europe`, `asia`, `us` in `PILL_COMBOS`,
and a `--force` flag that bypasses the data-version/process-identity guard.

**Why** — Adding a view to `dashboard/views.py` and `CURATED_VIEWS` does not put
it in the feed pre-warmer: `warm_feed.PILL_COMBOS` is a second, hardcoded list.
The three region pills were therefore never warmed, so each first visitor paid
the cold query (measured 3.7-4.7 s) and the server-rendered first paint for those
views stayed empty until someone loaded them. Briefings were already covered
(the prewarm log shows `OK us:3h`, `OK europe:3h`, `SKIP ...:24h` when fresh) —
this was only the feed cache.

**How it was verified** — `warm_feed.py --force` warmed all 19 pills + both
globals; region feeds then served in **0.05-0.08 s** against 4.42/4.70/3.72 s
cold. `/api/warmstate` reports 256 cached entries.

**Files** — `pipeline/warm_feed.py`.

**Notes** — This is the third hand-maintained list a new view must be added to
(`views.py`, `prewarm_briefings.CURATED_VIEWS`, `warm_feed.PILL_COMBOS`). The
first two are already duplicated; a single registry would remove the class of
bug. Tracked here rather than fixed now.

---

## 2026-11-11 — United States pill, region briefings, and judge concurrency in the scorer

**What** — Three follow-ups to the region pills. (1) A third region pill,
**United States** (111 keywords, 0 shadowed by existing categories), in the same
`Regions` group at 24h. (2) `europe`, `asia`, `us` added to `CURATED_VIEWS` —
the generation allow-list that gates both the prewarm schedule and the worker
POST in `routes/api_briefing.py`. (3) `pill_scorer` now judges each pill with
`workers=4` (`JUDGE_WORKERS`) instead of serially.

**Why** — Sidd opened Europe and saw no AI briefing: `CURATED_VIEWS` had never
been extended, so neither prewarm nor the worker endpoint would generate for the
new views — the pills were fully live but permanently briefing-less. The US pill
was an explicit request. The scorer change is a consequence of all three: the
region pills add ~600-800 candidates per 15-min cycle, which is 30-40 batches ≈
15-20 min *serial* — longer than the interval itself, at which point the judge
queue only grows and pills quietly fall back to keyword membership (the 2026-07
failure mode, and the reason `GDELT-EmbedWatchdog` looked healthy for 11 days).

**How it was verified**
- Eval `--pills us --n 50 --days 14 --label geo-us`: **us 0.98** (49 rel / 0 bord
  / 1 irr). Asia 0.88 and europe 0.94 unchanged.
- Backfill: 51,512 approved of 66,960 candidates (77%), 8 workers, 2 h 12 m,
  0 batch failures. Flip `20261112023303` (replace, scoped to `us`): 79,846
  in-window rows replaced by 51,512 judged; 592 out-of-window rows untouched.
- Briefings forced and read back: europe 5,661 chars, asia 5,937, us 3h 4,664,
  us 24h 5,140 — all cached and served.
- Concurrency in the live path: 19:08/19:10 embed cycles log
  `pill judge: N/N batches (100%), failures=0`, and the 18:29 cycle judged 213
  items in one pass; `pill_judge_health.json` reports `status: ok`.
- Live: `/api/views` = 19 views, `Regions` = {europe, asia, us}; US renders
  "United States · 366 articles" with the pill active; `tests/smoke.sh` 20/20;
  non-geo pill counts all grew against the 08:56 baseline.

**Files** — `pipeline/tagger.py`, `pipeline/pill_eval.py`,
`pipeline/prewarm_briefings.py`, `pipeline/pill_scorer.py`, `dashboard/views.py`.

**Notes**
- **Billing correction.** The judge/briefing alias
  `accounts/fireworks/models/gpt-oss-120b` was repointed on **2026-11-09** to
  **Venice Private `openai-gpt-oss-120b`** ($0.07 / $0.30 per 1M) because the
  Fireworks account was suspended. Any note quoting Fireworks $0.15/$0.60 or
  ~$0.000026/article is stale: observed now is **~$0.000012 per audited
  article**, so the 14-day US backfill cost ~$0.95, not the ~$2.07 first
  estimated. **Top up Venice, not Fireworks** — the account balance (USD) is the
  only fleet-wide cap; per-key caps are not set.
- Near-duplicate syndication inflates row-level eval precision, but on these
  pills it turned out not to be the explanation (Asia: 0.551 row-level vs 0.542
  event-level). Compute both before accepting a low number.
- The frontend needed no change for a third group member, but note the SSR first
  paint is global: reading `#resultsMeta` immediately after navigation shows
  "All topics" until the view fetch resolves. Not a bug — I chased it once.
- Judged history for `us` is 14 days (`flip_id=20261112023303`); 592
  out-of-window rows remain keyword-only, same as the other region pills.

---

## 2026-11-11 — Region pills (Europe, Asia) + concurrent judge backfill

**What** — Two geographic pills, gated by the same LLM judge as every other
curated pill: `tagger.CATEGORIES` gains `europe` (81 keywords) and `asia` (71),
`pill_eval.PILL_INTENTS` gains both intents, `dashboard/views.py` gains both
views under a new `Regions` group at the end of `GROUP_ORDER`. Separately,
`pill_judge.judge()` takes `workers=N` and `rescore_pills` takes `--workers`
(same batches, same prompts, N in flight; serial stays the default).

**Why** — Readers want "what happened in a region", not only "what happened in
a topic". Structured geography cannot gate these pills: `events.ActionGeo`
joins GAL on SOURCEURL for 0.6% of articles and `gkg.V1LOCATIONS` for 10.6%,
so title+description text plus the judge is the only viable signal.
The judge concurrency is not cosmetic: a serial backfill measures **1.5 s/item**
(one 20-article batch = 30 s), so 58,870 candidates = **~24.6 h** of wall clock,
and `rescore_pills` writes nothing until every batch finishes — an execution
timeout would have paid for the entire run and written zero rows. That exact
thing was started and stopped before this change.

**How it was verified**
- Parallel path: 80 items serial 185.9 s vs 4 workers 23.2 s (**8.0x**),
  80/80 identical verdicts. Full run at 8 workers: 09:34 → 11:53 (**2 h 19 m**),
  2,952 batches, 0 batch failures.
- Backfill (`flip_id=20261111170351`): europe 12,279 approved of 22,296 keyword
  candidates (55%), asia 19,294 of 36,744 (52.5%); 31,573 rows written in one burst.
- Flip, replace mode, scoped to those two keys: europe 22,256 in-window rows
  replaced by 12,279 judged; asia 36,661 by 19,294; 384 / 441 out-of-window rows
  untouched; 6.9 s. Nothing else in `article_tags` changed.
- Eval `--n 50 --days 14 --label geo-v2`: **europe 0.94** (47 rel / 0 bord / 3 irr),
  **asia 0.88** (44 rel / 0 bord / 6 irr). Gate was 0.70.
- Live: `/api/views` = 18 views with `Regions` = {Europe, Asia}, 24 h default;
  UI renders "Europe · 350 articles" and "Asia · 375 articles" with no console
  errors. `tests/smoke.sh` 20/20.
- Non-geo regression check against 08:56 baselines: all 16 other pills grew
  (+1 … +431), none dropped.
- Spend: gdelt app $1.01 over the 12 h covering backfill + eval + probes
  (budget for the project was $3).

**Files** — `pipeline/tagger.py`, `pipeline/pill_eval.py`,
`pipeline/pill_judge.py`, `pipeline/rescore_pills.py`, `dashboard/views.py`.

**Notes**
- Region decisions: Russia and Turkey → Europe; Israel/Palestine → Asia (Middle
  East); Georgia/Armenia/Azerbaijan → Europe; UK nations are keywords inside
  Europe rather than separate pills.
- `nato` is already a keyword on `geopolitics_conflict` and
  `_build_combined_automaton` is first-category-wins, so Europe does not get it.
  Deliberate: making the automaton multi-valued would either take `nato` away
  from geopolitics_conflict or duplicate its tags into it.
- The first measurement of these pills (semantic-net candidates only, because
  no keyword tags existed yet) was europe 0.93 / asia 0.55. Asia's 0.55 looked
  like a syndication artifact — 12 of 17 "irrelevant" verdicts were one
  Traveloka travel-PR story — so distinct-event precision was computed too:
  **0.542**, i.e. syndication was NOT the explanation. The noise was real
  (travel PR, "how a Middle East crisis affects Asia" analysis, tag-index
  pages), which is what the tightened `neg_description` and the full keyword
  backfill addressed.
- `neg_description` is never read by the judge (`pill_judge` passes only the
  intent); it only shapes the semantic-net anti-query. An A/B over the live
  rows confirmed tightening the intent sentence alone changes nothing — the
  candidate pool is what moves precision.
- The judge is now the pipeline's throughput ceiling. Steady state is fine
  (~171 new candidates per 15-min cycle ≈ 4.5 min of judging), but any future
  multi-week backfill should use `--workers` from the start.

---

## 2026-11-14 — One Ollama task, and a real monitor in place of the watchdog

**What** — (1) `Ollama-Serve` is now the only Ollama task, registered with
`OLLAMA_HOST=0.0.0.0` through a cmd wrapper; the out-of-repo `OllamaServe` duplicate was
removed. The registration script warns if a second task is present and documents the
no-space-before-`&&` trap. (2) `GDELT-EmbedWatchdog` retired: it watched the one-off
`bulk_embed.py` backfill and **disabled itself** when that job finished, so "disabled" was
its terminal state rather than a fault — nothing was watching the incremental pipeline.
Replaced by `pipeline/pipeline_health.py` + `GDELT-PipelineCheck` (every 15 min, :18), which
asserts content: Ollama serving a model list, the dashboard rendering ≥1 article card, a
completed ingest cycle inside 20 min, an embed run inside 45 min, and an embedding backlog
that is draining.
**Why** — The serving Ollama was the task nothing in the repo creates, and the repo's
version bound loopback only while the LiteLLM gateway reaches it at `100.x.x.x:11434`;
running the repo script would have broken every `ollama/*` alias with no obvious cause.
The watchdog is the 2026-07 failure mode in miniature: the check that was meant to catch a
dead embedder had itself been dead for months.
**How it was verified** — Cold restart of the task returns 12 models on both localhost and
the Tailscale address; the embed cycle ran after the change (650 embedded) and the pill
scorer completed. The new check reports HEALTHY 5/5 on the host and exits non-zero on a
simulated failure. First live run also caught a flaw in itself: an absolute backlog
threshold fired at 201 unembedded, which is normal between 15-minute drains, so the check
now compares consecutive samples at a stable phase and fires on sustained growth.
**Files** — scripts/register_ollama_task.ps1, pipeline/pipeline_health.py,
scripts/register_pipeline_check.ps1, pipeline/embed_watchdog.ps1 (marked obsolete),
deploy/tasks/ snapshot.

## 2026-11-14 — SSR: serve the previous payload across the ingest gap

**What** — `_ssr_feed` falls back to the last cached payload for the same query when the
current `data_version` key is cold, bounded to one ingest cycle (`_SSR_STALE_MAX_S`, 900s).
The SSR path still never opens DuckDB.
**Why** — The feed cache key carries `data_version`, so each 15-minute ingest invalidates
every entry at once and `warm_feed` refills them on its next 2-minute run. Sampling
production every 8s put the window at **14 consecutive zero-article samples, 18:14:49 →
18:16:35 UTC**, immediately after the 18:13:54 ingest; warm either side. Cold responses are
not slower (0.11s vs 0.13s warm) — the shell simply has no content, so the real paint waits
for the client fetch.
**How it was verified** — Two regression tests, both failing against the previous code (the
gap test because nothing renders). Post-deploy sampling across a later ingest boundary is
the production check.
**Note** — a dashboard *restart* still starts cold, because the cache is empty and there is
no previous payload to serve; `warm_feed` covers that within ~2 minutes.
**Files** — dashboard/routes/pages.py, tests/test_ssr_server.py.

## 2026-11-14 — Fix the deploy-guard scripts under PS 5.1

**What** — `deploy_guard.ps1`, `test_deploy_guard.ps1` and `deploy/export_tasks.ps1` all
computed a path from `$PSScriptRoot` inside a **parameter default**, which PowerShell 5.1
evaluates before the variable is populated. Every documented invocation threw
`Split-Path: empty string`. All three now resolve the default after binding.
**Why** — Found while deploying: `powershell -File scripts\deploy_guard.ps1 claim ...` failed
before it could take the lock, so the release-guard path was unusable as documented.
**How it was verified** — The no-argument forms now run on the host; `test_deploy_guard.ps1`
runs its contract tests (mismatched tokens, malformed locks, lease lifetime) for the first
time since it was written.
**Files** — scripts/deploy_guard.ps1, scripts/test_deploy_guard.ps1, deploy/export_tasks.ps1.

## 2026-11-14 — Repo hygiene pass 3: generic host names

**What** — Replaced the fleet-specific names in the prose, changelog, docs, code comments
and docstrings with generic ones (`gpu-host`, `pipeline-host`, `llm.internal`,
`langfuse.internal`), and pointed the tuning tool's default dashboard URL at the current
domain instead of an old subdomain.
**Why** — This started as a personal tool and kept growing into something worth showing
people; the machine names read as noise to anyone else opening the repo. They remain in git
history and are not secret.
**Deliberately unchanged** — the LLM gateway URL constants, the Ollama host default in
`tests/llm_validate.py`, and the `.mailmap` address. Those are functional values the running
system (or git) reads; renaming them here would require env plumbing on the host in the same
change.
**Files** — 18 files, comments and docs only (plus one SEC User-Agent string).

---

## 2026-11-14 — Repo hygiene pass 2: SSR tests, flat-root cleanup, branches

**What** — (1) `tests/test_ssr_server.py`: offline SSR contract tests covering
article markup, per-view canonical/og:url, the non-SSR shell fallback, and the
server-rendered briefing. Both data hooks are injected, so it runs in 0.1s with
no network and no DuckDB; verified it fails when the feed hook returns nothing.
(2) Twelve loose root entrypoints moved: eleven into `pipeline/` (they already
imported `pipeline.*`) and `search.py` into `scripts/`, each with a `sys.path`
bootstrap so it still runs as a plain script from any cwd. `requirements-dev`
gains `rich` — `search.py`'s console dependency, previously undeclared. (3)
`.mailmap` collapses three display names into one identity across 173 commits.
(4) Deleted 11 remote branches, all fully contained in `main`.
**Why** — CI lost the SSR/meta/sitemap coverage when `test_ssr.py` became a live
test; the repo root held 12 scripts that belong with the pipeline; and the
public repo read as "grew organically" rather than designed.
**Deploy note** — the Ingest task runs `pipeline\gdelt_ingest.py` under the
repo's venv Python, with no VBS shim in between. After pulling on the
production host, re-run `deploy/register_task.ps1` (it re-registers the action
against the new path), then verify with
`Start-ScheduledTask -TaskName GDELT-Ingest`.
**Files** — tests/test_ssr_server.py, .mailmap, pipeline/ (+11), scripts/search.py,
deploy/{install.sh,register_task.ps1}, scripts/sync_dev.ps1, README.md,
requirements-dev.txt.

---

## 2026-11-14 — Social: repair pass for wording rejections, 5-source region pills

**What** — two changes. (1) `grounded_explanation` now retries once when the
model returns no JSON object, and when the deterministic grounding check
rejects the *wording* it issues one repair call ("same facts, past/present
tense, no significance verbs, name the subject, no leading pronouns") and
re-checks; a deterministic salvage keeps the first sentence when that fails.
`grounding.repaired` records which path produced a post. (2) Region pills
(`us`, `europe`, `asia`) now need 5 distinct sources, both at scan time
(`REGION_MIN_SOURCES`) and in `auto_thresholds`; topical pills keep 3. Region
pills also get 5 posts/day each (`TOPIC_POST_CAPS`) instead of 3 — a flat 3 made
a queue holding only `us` items go silent for hours. One stale pre-gate item
(the K-pop residency, 3 sources) was rejected.
**Why** — 3-4 candidates a day were reaching Sidd because the gate objected to
phrasing rather than facts ("predictive, advisory, or causal language" on the
Alaska governor and Cambodia summit items; a malformed JSON answer on the
monsoons piece). Separately the `us` pill was filling its 3/day cap with
travel delays and a K-pop residency sourced from 3 outlets.
**How it was verified** — replayed both rejected candidates through the real
gateway: Alaska now returns generated + judge-supported ("All claims directly
cited") with a clean card title; Cambodia still falls back to facts, correctly,
because its framing really is speculative. `scan_candidates` dropped 7 -> 3
candidates, all at 5+ sources. Live run printed the new
`publish skipped: all 3 approved candidates are at the 3/topic cap (us)` line
instead of a silent 0.
**Files** — pipeline/social_publisher.py (+ auto_thresholds setting).

---

## 2026-11-14 — Social: fix the 17h silent stall behind one capped topic

**What** — `publish_one` now walks the whole approved queue instead of testing
only the head. It skips topics that are at the 3/24h cap and publishes the best
candidate that still has room; a cap-blocked head (usually `us`, the broadest
pill) no longer stops every other topic. Candidates Sidd approved by hand
bypass the per-topic cap (the 10/day total still binds). Skips are logged
instead of returning a silent 0. New `approved_queue()` /
`publication_topic_counts()` in social_store.
**Why** — Between 2026-11-13 21:25 and 2026-11-14 15:26 the feed posted
nothing. Runs reported `ok` with `published=0` every 5 minutes because the
head of the queue was a `us` item and `us` already had 3 posts in 24h, so the
function returned 0 without ever looking at the Asia/Europe/Supply-Chain
items behind it. Sidd's own manual approvals (10:23) hit the same wall.
**How it was verified** — dry run picked the Asia tanker story off the queue
(us skipped at 3/3); real run published it at 15:26. Probe shows the queue
walking us(auto, capped) -> supply-chain next.
**Files** — pipeline/social_publisher.py, dashboard/social_store.py.

---

## 2026-11-13 — Social: all 19 topics, faster publish cadence

**What** — PILOT_TOPICS now covers every curated category (was 9): adds
europe, asia, us, medical_devices, ai_defense, ai_sector_impact,
oss_vulnerabilities, nih_news, cms_news, va_news. Caps raised:
MAX_POSTS_24H 5→10, MAX_TOPIC_POSTS_24H 2→3, MIN_POST_GAP_MIN 90→45,
MAX_QUEUE_PER_DAY 10→20, MIN_POST_GAP_MIN 45→5 and the task cadence
15→5 min (register_social_task.ps1) — the post-gap setting can never be
lower than the task interval, since publish_one posts at most once per
run. auto_thresholds written for all 19 topic ids.
**Why** — Sidd wants big events posted in real time without waiting for him.
Auto mode was already live (11 auto-posts since 11-06; an earlier "0 auto"
reading was a bad query — auto rows carry no review_decision). The real
limiter was the caps: 4/4/5 posts/day hit the ceiling and 9 auto-approved
candidates expired unpublished, never attempted. Region pills arrived 11-11
(other agents) and weren't reaching the bot.
**How it was verified** — manual run: scanned=9, queued=6, 4 auto-approved
(Pakistan raids, Iran radar, Microsoft outage x2) with reviewed_by NULL.
**Files** — pipeline/social_publisher.py (+ auto_thresholds setting).

---

## 2026-11-09 — Briefing staleness: honest UI, wider prewarm, purge the museum

**What** — Three parts. (1) The freshness bar (markdown.js) now says
"Stale — refresh overdue" when a briefing is >max(1h, TTL) past due, instead
of promising "Next update in any moment" on a month-old briefing; age shows
days past 24h. (2) prewarm_briefings.py warms the 6h/3d windows on the 00 and
12 UTC runs and 7d/30d on the 00 UTC run (was: only 3h/24h, 5x/day), so all
six UI windows refresh on a schedule; fresh_s() still gates actual LLM calls.
(3) One-time purge of briefing_cache rows older than 4 weeks (69 rows).
**Why** — Sidd opened the site on the 6h window and saw "Generated 732h ago ·
Next update in any moment": 4 of 6 windows never refreshed after the Oct-12
auth change made generation POST-only, and 69/103 cached briefings were >4
weeks old.
**How it was verified** — schedule simulated for all five task hours
(34/34/68/34/34 combos); purge counted; next 00 UTC prewarm watched.
**Files** — pipeline/prewarm_briefings.py, dashboard/static/js/markdown.js,
dashboard/static/sw.js (v36 for the js change),
dashboard/routes/api_briefing.py (worker POST gate widened from (3,24) to all
six UI windows — found when the first slow-window warm failed 68/68),
users.db one-time purge (scripts not kept; inline).
**Notes** — Extra cost is bounded by fresh_s(): slow windows only regenerate
when due (~$1-2/mo at Venice prices). User-triggered refresh remains off
(POST+token since Oct-12) deliberately.

---

## 2026-11-06 — Auto mode ON, gated by grounding + shadow approver

**What** — mode flipped to 'auto' with floor thresholds (min_sources=3,
min_score=0 for all 9 topics). A candidate now posts without human review
only when ALL of: per-topic threshold, generated (non-fallback) explanation
with joint title+body grounding verification, and a shadow would_post
verdict (`_auto_ok`). Everything else stays pending for human review.
Shadow verdict computation moved before the status decision so it can gate.
**Why** — Sidd relaxed the review gate after 11 decisions. The evidence:
shadow agreed 6/7 with his approvals (1 would_block he overrode); all posts
so far grounded clean. Accepted risk: ~half his decisions included a wording
edit, so auto ships the unedited draft; and the one documented automated miss
(Binance attribution overstatement) would have posted — both gates passed it.
**How it was verified** — agreement audit of 11 decisions; dry-run shows
[approved]/[pending] status per candidate; live run watched.
**Files** — pipeline/social_publisher.py, social_settings rows
(mode, auto_thresholds, auto_ready).
**Notes** — Publish caps unchanged (5/day, 2/topic/day, 90-min gap), so worst
case is bounded. Flip back anytime: UPDATE social_settings SET value='review'
WHERE key='mode'. Calibration (--calibrate) is now moot for the gate itself;
decisions still accumulate as quality signal.

---

## 2026-11-05 — Approved candidates publish past review expiry (24h horizon)

**What** — `next_approved()` and `expire_stale()` now treat expires_at as a
REVIEW deadline only: approved candidates stay publishable for 24h after the
review decision (auto-approved rows: 24h from creation). Expired-approved
rows still age out, just on the longer horizon.
**Why** — The 2-per-topic-per-day cap delayed a same-topic approved batch past
the 6h review expiry and `next_approved()` filtered `expires_at > now`, so
approvals silently died unpublished — 2 of the first 7 approvals lost,
including the 2026-11-05 oil-prices item that prompted this fix.
**How it was verified** — Simulated-now query against the live DB: the
oil-prices row is selected by the new clause and dropped by the old one after
its expiry; pending expiry semantics unchanged.
**Files** — dashboard/social_store.py.

---

## 2026-11-05 — Grounded card titles for social posts

**What** — The Bluesky link-card title is now drafted in the SAME gateway call
as the explanation (`{"title","explanation","support"}`), verified jointly
against the source snippets, and capped at 80 chars (sentence case, no outlet
names, no trailing punctuation, claims ⊆ body). Fallback ladder: generated →
chrome-stripped member headline (new `clean_member_title`: pipe suffix always,
dash suffix only when it matches the member's own outlet/domain) → existing
facts path over the cleaned title. `title_key` dedup still uses the cluster
title; `clusters.title` untouched. 18 deterministic tests in
tests/test_social_title.py.
**Why** — Cards shipped raw picked headlines: outlet chrome ("World Leaders
React To GOP Midterm Losses | News Radio 610"), title/body disagreement, and
the degraded path posted the junk title verbatim. Design note signed off
2026-11-04 (A–H).
**How it was verified** — 18/18 unit tests; 30-day dry-run over ~30 clusters
diffing old/fallback/generated to data/title_dry_run.md with measured token
delta; dev queue run on preprod.
**Files** — pipeline/social_publisher.py, tests/test_social_title.py.
**Notes** — Cost delta ≈ +15 output tokens/candidate (~$0.00001). The dev tree
needed .social_gateway_key copied over for the dry-run (secrets aren't
synced). Approved-then-expired drop in next_approved() noted, not fixed.

---

## 2026-11-04 — Expand Bluesky pilot from 4 to 9 topics

**What** — PILOT_TOPICS gains geopolitics_conflict, energy_climate,
ai_regulation, semiconductors, ai_general (Sidd picked all five offered).
**Why** — Posting volume was ~1/day because the 4-topic filter was the binding
constraint: the excluded topics are the site's highest-volume categories
(3-day article_tags: geopolitics 1,084, energy_climate 1,107, ai_general 1,184
vs cyber_attacks 917, public_health 494). MIN_SOURCES=3 and the 6h/24h
freshness windows stay — freshness and multi-source are the product. Publish
caps (5/day, 2/topic/day, 90-min gap) unchanged, so output stays bounded;
review burden is the real cost and the shadow verdict is the skim aid.
**How it was verified** — dry-run scan after deploy shows the wider yield.
**Files** — pipeline/social_publisher.py.
**Notes** — Calibration (--calibrate) now needs a 90%-precision rule for EACH
of 9 topics, so auto mode is further off; fine, that's the point of the gate.

---

## 2026-11-03 — Harden social.db writes against lock contention

**What** — Three small fixes: busy_timeout 15s → 60s in get_social_db;
/api/social/pending no longer runs init_social_db() on every 5-min poller hit
(per-request schema DDL write txns); the shadow verdict is recorded AFTER
upsert_candidate instead of before.
**Why** — Since ~Oct 31 every publisher queue attempt died at upsert with
"database is locked" (>15s), and record_shadow then failed on its FK because
the candidate row never landed — so zero new review candidates for 2.5 days.
The lock holder is unidentified but NOT the dashboard (isolation test); the
fixes remove our own contribution (poller DDL), ride out longer holds, and
make the shadow ordering correct under failure. Also found: a stale dashboard
instance from Oct 31 01:30 had been serving for 3 days (restarted clean), and
GDELT-SocialPublisher reports LastTaskResult 0 even when the script exits 1 —
the failure channel is silent by construction.
**How it was verified** — Manual publisher run after deploy queues a real
candidate without lock errors.
**Files** — dashboard/social_store.py, dashboard/routes/social.py,
pipeline/social_publisher.py.

---

## 2026-10-30 — Token-gated /api/social/pending for beardy notifications

**What** — New read-only endpoint returns pending review candidates with their
shadow verdicts. Auth is a shared token (data/.social_notify_token,
X-GDELT-Social-Token header), not a login session — the caller is a systemd
timer on pipeline-host that drops new candidates into beardy's inbox so Sidd
gets a Matrix DM when something needs review.
**Why** — Review candidates expire 6h after queueing; without a notification
they died unreviewed (66 of 69 did). Calibration needs decisions, and decisions
need Sidd to know a candidate exists.
**How it was verified** — curl without token → 403; with token → JSON candidate
list; end-to-end DM verified via beardy.
**Files** — dashboard/routes/social.py, dashboard/social_store.py.
**Notes** — Token also lives in ~/.config/gdelt-social-notify.env on
pipeline-host (chmod 600). Endpoint is exposed via Cloudflare like the rest of
the dashboard; the token is the only gate, so rotate if it leaks.

---

## 2026-10-30 — Shadow auto-approver for Bluesky candidates

**What** — Every newly queued candidate now also gets a shadow verdict: one
self-hosted SearXNG query (pipeline-host:8889, free) + one LLM call judging
corroboration, overstatement (attribution must stay attributed — the Binance
lesson), and relevance. The verdict (would_post/would_block + reason) is stored
in the new social_shadow table and shown on the review card. It NEVER changes
candidate status; human review continues unchanged.
**Why** — Sidd wants auto-posting without the daily review chore. Rather than
bypassing the 50-decision calibration gate, the shadow approver accumulates
paired decisions against human review; auto gets flipped only once agreement is
~90%+ with zero shadow-approves that a human rejected.
**How it was verified** — Jinja parse + py_compile; live shadow_verdict() test
on gpu-host against a real candidate (search hits + verdict recorded);
shadow rows populate on the next queued candidate.
**Files** — pipeline/social_publisher.py, dashboard/social_store.py,
dashboard/routes/social.py, dashboard/templates/social_admin.html.
**Notes** — Cost: ~1.8k in / <100 out tokens per verdict on gpt-oss-120b ≈
$0.0003, one verdict per candidate ever (INSERT OR IGNORE), hard cap 30/day
(real max 10). ≈ $0.003/day ≈ $0.10/mo — inside the "few pennies" budget and
the gdelt-social key's $5/30d cap. The publisher keeps running (shadow failure
is logged, non-fatal) if SearXNG or the gateway is down.

---

## 2026-10-30 — Hide expired cards on the social review page

**What** — `/admin/social` no longer renders expired candidates by default; a
"N expired hidden · show" line toggles them via `?expired=1`. list_candidates
gains an `include_expired` flag (default False; its only caller is the admin
route).
**Why** — With 6-hour expiry the queue was 69 expired cards deep and the one
actionable pending card was buried; the noise also made approved-but-expired
items look published.
**How it was verified** — Jinja parse + py_compile locally (page needs admin
auth, so no HTTP render test); prod restart healthy after deploy.
**Files** — dashboard/social_store.py, dashboard/routes/social.py,
dashboard/templates/social_admin.html.

---

## 2026-10-30 — Tip jar link above the fold + on event pages

**What** — "Tip jar" added to the dashboard header nav (next to Methodology, so
it is above the fold on every feed view) and a muted tip line at the bottom of
/event/<id> pages, which are the landing pages for Bluesky bot traffic.
**Why** — The first placement was footer-only, and the footer is effectively
invisible on a long feed page; the permalink pages had no link at all despite
being the social-traffic entry point.
**How it was verified** — After restart: / returns 200 with the nav link,
/event/c90040a4e02de8e2 returns 200 with the tip line.
**Files** — dashboard/templates/index.html, dashboard/templates/event_detail.html.

---

## 2026-10-30 — Ko-fi tip jar links on the site

**What** — The dashboard footer gains a "tip jar" link to
https://ko-fi.com/gdeltmonitor, and the About page gains a short "Support it"
section between "Built by" and "Leave a note". sw.js cache bumped to
gdelt-shell-v35 so installed PWAs pick up the new shell.
**Why** — Traffic analysis (cf-analytics + pageview_log) showed ads are not
viable at ~60 real humans/day but a tip jar is; the Ko-fi page is now set up
(PayPal connected, coffee metaphor, $2 min, tips fund server + model costs).
Copy deliberately does NOT promise ad-free — that decision is not final.
**How it was verified** — After restart: curl of / and /about returns 200 with
the ko-fi.com/gdeltmonitor link present; smoke suite re-run.
**Files** — dashboard/templates/index.html, dashboard/templates/about.html,
dashboard/static/sw.js.
**Notes** — Bluesky profile bio should also get the Ko-fi URL (Sidd edits that
himself; account is his).

---

## 2026-10-30 — TID record keys for Bluesky posts (fixes publish 400s)

**What** — publish_candidate now derives a deterministic atproto TID rkey
(`_tid_for`: microsecond timestamp from the candidate's created_at, low 10 bits
from sha256 of the cluster id) instead of the custom `evt-<clusterid>` key.
**Why** — Every publish attempt since credentials were configured failed at
createRecord with HTTP 400; with response bodies now logged (previous entry) the
real reason surfaced: `Invalid record key for app.bsky.feed.post: Invalid TID
string format` — bsky.social enforces TID-format record keys on feed posts. The
TID is deterministic per candidate so a retry after a lost response still hits
the 409 getRecord branch rather than posting a duplicate.
**How it was verified** — TID output validated against the official atproto SDK
TID regex (13 chars, base32-sortable alphabet, leading-char range), determinism
and per-cluster uniqueness checked locally; py_compile + live task run on
gpu-host, which published the approved Binance candidate.
**Files** — pipeline/social_publisher.py.
**Notes** — social_publications rows created before this fix keep the old
`evt-*` record_key; it is local bookkeeping only and never sent to Bluesky.

---

## 2026-10-30 — Surface Bluesky API error bodies in social publisher

**What** — `_json_request` in pipeline/social_publisher.py now re-raises HTTPError
with the response body (first 500 chars) appended to the message, so failures
landing in social_runs.error_message, social_publications.error_message and
social_publisher.log carry the API's actual reason instead of bare "HTTP Error 400".
**Why** — The first two human-approved review candidates (2026-10-29 ~20:11 UTC)
failed to publish: createRecord returned HTTP 400 twenty times over five hours
until the candidate expired, and only the bare status string was recorded. Per
Bluesky docs the 400 message names the offending field; we were discarding it.
Ruled out beforehand: credentials/session, account status (active, bot label set),
clock skew, record schema (validated against the official atproto SDK with and
without the thumb blob), text length, facet byte offsets.
**How it was verified** — py_compile + `--dry-run` on gpu-host; the real error
body will be captured by the next approved-candidate publish attempt.
**Files** — pipeline/social_publisher.py.
**Notes** — Diagnostic-only; success path unchanged. The 409 duplicate branch in
publish_candidate is unaffected (the re-raised HTTPError keeps `.code`).

---

## 2026-10-19 — World anchor for the briefing writer

**What** — The writer prompt now states, directly under CURRENT TIME: "as of the
date above, the sitting U.S. president is Donald Trump. Never attribute a story to
an administration, president, or officeholder the source text does not name."
**Why** — The first post-Layer-2 prod 24h briefing correctly framed the Zacharia
resignation in time but STILL wrote "Biden administration's communications
instability" (and an invented "citing personal reasons"): when source text names no
president, gpt-oss-120b fills the gap from stale priors. This was the second such
attribution in one day; the generic "add no names the text does not contain" rule
did not stop it.
**How it was verified** — Dev (:8016) regenerated clean; prod force-regenerated
(authorized POST) 3h/24h after deploy: the 24h Zacharia bullet now reads "adds
further instability to the Trump administration's communications operation"; both
briefings free of "Biden administration", "(Duplicate)", "slated for Tuesday",
"personal reasons". Smoke 20/20.
**Files** — dashboard/briefing.py.
**Notes** — Hard-coded officeholder, deliberately: an explicit dated anchor beats a
prohibition for this model class. UPDATE ON ADMINISTRATION CHANGE (comment in code
says the same).

## 2026-10-19 — Cluster descriptions from the newest member, not the seed

**What** — `_rep_from_members` now takes (outlet, description) from the cluster's
newest usable member (≥40-char description, usable title), ranked by crawled_at,
instead of members[0] — the append-ordered seed. Cluster titles still come from the
quality-scored representative. Feed cards and briefing sources share this path, so
both now reflect an event's latest coverage.
**Why** — Layer 1 (same date) gave briefings a clock; the text they read was still
stale. The Zacharia cluster (seeded Oct 12, pre-briefing) kept describing the Friday
resignation as "set to take the podium Tuesday", and the writer dutifully misdated
it. Measured on the dev slice: 52.7% of active clusters (975/1849) had a seed
description >24h older than the cluster's latest_seen. Ranked by crawled_at, not
published_at: scraper sites forge published_at into the future, crawled_at is
GDELT's own seen time.
**How it was verified** — Dev (:8016): the Zacharia card now reads "resigned on
Friday after just five days on the job… debut last Tuesday" (was: pre-briefing seed
text); the regenerated 24h briefing frames the resignation retrospectively with no
day-level misdating; top-50 168h feed eyeball shows no junk newest-picks (all-junk
clusters fall back to the old members[0] shape, unchanged). Unit checks covered
stale-seed, forged-future published_at, all-junk fallback, empty/garbage JSON, and
220-char truncation.
**Files** — dashboard/briefing.py, dashboard/templates/methodology.html.
**Notes** — MEMBERS_CAP residual: clusters with >400 members snapshot only their
first 400, so "newest" is newest-within-snapshot for mega-clusters. rep_url/title
deliberately unchanged (quality/authority-scored, stable canonical link) — making
the click-through track the latest article is a separate product decision.

## 2026-10-19 — Temporal grounding for AI briefings (current time + story ages)

## 2026-10-19 — Temporal grounding for AI briefings (current time + story ages)

**What** — The briefing editor and writer prompts now state the current UTC time, and
every candidate renders with first-seen/last-seen ages ("first seen 3d ago, last seen
18m ago"). The writer is instructed to convert relative datelines against that clock
and to frame out-of-window stories as continuing, never as breaking. Editor verdict
processing now ignores duplicate story numbers (the model emitting the same n twice
produced literal "(Duplicate)" bullets). Briefing event dicts carry cluster
first_seen/latest_seen through from articles.py.
**Why** — Reader report 2026-10-19: the 3h briefing presented Katie Zacharia's Friday
resignation as just-happened ("resigned… with her first briefing slated for Tuesday")
under a hallucinated "Biden administration". Root cause: the feed window filters on
GDELT *last-seen*, so a 3-day-old story re-crawled lands in "Last 3 Hours" at full
rank; the prompts never stated the current time; sources carried no dates. The model
could not tell a fresh story from a recirculating one and confabulated context to
fill the gap.
**How it was verified** — Dev (:8016, fresh 7-day slice, forced regenerations):
Zacharia entry rendered "first seen 6d ago, last seen 5h ago"; the 24h briefing
framed the resignation retrospectively ("destabilised on Tuesday when the press
secretary resigned") vs prod's breaking-news "slated for Tuesday" + "Biden
administration"; both dev briefings had 12/12 unique numbered entries (was: stories
39/40 doubled). _seen_age_label unit-checked for fresh / recirculating / malformed /
future timestamps. Residual: day-level attribution can still be wrong when a
cluster's representative snippet is its pre-event seed article — pointing the
cluster rep at the newest member is the Layer 2 follow-up.
**Files** — dashboard/briefing.py, dashboard/templates/methodology.html (briefing
prompt description + the stale-cluster-snippet limitation).
**Notes** — No schema or API changes; ~+200 prompt tokens/call. The "local"-model
fallback format branch is deliberately unchanged (not in the request path).

## 2026-10-12 — Separate cached reads from scheduled briefing generation

**What** — Public JSON/SSE reads only serve cache. Scheduled POSTs require a
host-local token and an allowed curated key. At most one generation runs in the
single server process; failures release ownership. Prewarm reports failed content
and does not advance its version marker after failures.
**Why** — Visitor-controlled refresh and cache-key variation could start model work.
**How it was verified** — Eleven request-boundary regression cases failed against
baseline e4ec438. The changed route, caller and briefing contracts pass 19 focused
checks using synthetic SQLite and mocked model boundaries. Existing public SSR
checks pass 11/11; these inspect current production, not the candidate deployment.
**Files** — briefing_access.py, routes/api_briefing.py, prewarm_briefings.py,
test_briefing_access.py, methodology.html.
**Notes** — NOT DEPLOYED. Requires coordinated caller/server rollout and a host-local
worker token. Public uncached/custom-window briefings no longer generate on demand;
the source feed remains available. The lock is per process; do not enable multiple
generation server processes without shared coordination. No provider/model change.

## 2026-10-12 — Require exclusive release ownership (candidate; not deployed)

**What** — Atomic lock creation, exact owner/token checks, explicit hash-bound recovery,
and a restart lease that prevents deletion while services are being restarted.
**Why** — Shared-tree releases must not silently overwrite ownership or restart under
another release's lock. Age alone is not evidence that a release was abandoned.
**How it was verified** — Isolated Windows contract tests cover mismatched tokens,
malformed locks, recovery, blocked service access, restart lease lifetime and eight
concurrent claimants with exactly one winner. Removing token comparison makes the
tests fail. No production services are used by the test.
**Files** — scripts/deploy_guard.ps1, scripts/restart_dash.ps1,
scripts/test_deploy_guard.ps1, CLAUDE.md.
**Notes** — Restart callers now require Owner and Token. No automatic takeover. SCP
still requires an authorized operator; the lock is not an OS access-control boundary.


## 2026-09-20 — Review-first Bluesky event signals

**What** — Added a dedicated social publishing subsystem for GDELT Monitor: read-only
selection of fresh multi-source events from Cybersecurity, Supply Chain, FDA and Public
Health; a separately stored admin review queue; source-grounded plain-language explainers
with deterministic factual fallback; bounded/idempotent AT Protocol publishing; Bluesky
attribution on persistent event pages; pilot calibration; and an S4U scheduled-task
registration script. The publisher defaults to review mode and auto mode remains locked
until at least 50 decisions pass chronological holdout, edit-rate and grounding checks.

**Why** — The useful social product is not another headline firehose. GDELT Monitor can
show when multiple publishers converge on the same event and expose the complete source
set. Publishing the existing AI briefing directly would attach predictions and causal
claims to an automated account, so the social writer has a narrower evidence contract and
falls back to the neutral event title whenever generation or verification is uncertain.

**How it was verified** — On gpu-host, the focused social/importance/SSR suite reported
24 passed in 3.05s; the Flask route/Jinja import check and PowerShell parser check also passed.
A production-DuckDB replay found 217 clusters and eight operational-topic
clusters in the latest 24 hours; it also showed why topic assignment must operate at cluster
level (one judged member can represent many near-duplicate sources). With the corrected rule,
the six-hour dry run completed with the explicit `HEALTHY:` contract and correctly emitted no
late posts: the only currently active operational clusters began more than 24 hours earlier.

**Files** — `pipeline/social_publisher.py`, `dashboard/social_store.py`,
`dashboard/routes/social.py`, `dashboard/routes/pages.py`, social admin/event templates and
CSS, `scripts/register_social_task.ps1`, `tests/test_social.py`, and
`docs/bluesky_setup.md`.

**Notes** — No account or secret was created. The dedicated Bluesky account, custom-domain
verification, app password and separately attributed gateway key require Sidd's interactive
setup. Until then the worker safely builds factual-fallback review candidates and cannot
publish. Posts link to `/event/<id>?src=bsky`; attribution stores daily aggregate counts only.

---

## 2026-09-19 — Briefing loading banner had no sense of what it was replacing

**What** — When the briefing panel shows "Writing this briefing now" / "Updating this
briefing" while a briefing regenerates, it now weaves in a sentence naming when the version
it's about to replace was written, e.g. "The last version of this briefing was generated
today 14:12; a fresh one is being written now..." (cold start) or "You're currently viewing
the version generated today 14:12; it's being refreshed now..." (warm/keepText). Threaded
`generated_at` through three paths that previously only carried the cache key: the SSE
phase-1/`done` events (`markdown.js` now stamps `textEl.dataset.generatedAt` alongside
`dataset.key`, and `showBriefProgress`/a new `noteBriefProgressPrior` repaint the banner
in place if the timestamp arrives after the banner is already showing), the localStorage
snapshot (`saveSnapshot`/`restoreSnapshot` in `dashboard.js`), and the SSR fast path
(`_briefing_html()` in `pages.py` now returns `(html, generated_at)` instead of discarding
the timestamp, threaded into `index.html` as `data-generated-at`). No backend/DB change —
`briefing_cache.generated_at` already existed everywhere needed; the gap was purely that
nothing client-side carried a *prior* value into the loading state, and `#briefingFreshness`
(the only other place recency shows) is explicitly cleared at the top of every
`fetchBriefing()` call, so the loading state truly had zero temporal context before this.

**Why** — Sidd noticed the loading spinner reads as a bare "please wait" with no sense of
whether the briefing it's replacing is an hour old or three weeks old.

**How it was verified** — Tested live against the dev instance (:8016) in a real browser
session (localStorage cleared to isolate cases): (1) cold-client/warm-backend case (switching
to a never-visited-this-session tab with a stale server cache, e.g. `nih-news:720` cached
2026-08-02) showed the banner starting plain, then repainting in place within the SSE
round-trip to "The last version of this briefing was generated Aug 2 13:05; a fresh one is
being written now..."; (2) warm/keepText case (revisiting that same tab) showed "You're
currently viewing the version generated Aug 2 13:05; it's being refreshed now..." synchronously,
no repaint needed; (3) SSR path confirmed via direct DOM read — `#briefingText`'s
`data-generated-at` matched the `briefing_cache` row for the default view on a fresh page
load with no localStorage. No console errors across all three, no server errors in
`dashboard.log`, `node --check` clean on both edited JS files, `ast.parse` clean on `pages.py`.

**Files** — `dashboard/static/js/markdown.js`, `dashboard/static/js/dashboard.js`,
`dashboard/routes/pages.py`, `dashboard/templates/index.html`.

**Notes** — Deliberately did not put the timestamp in `.brief-progress-row` next to the
seconds counter (a terse "· 14:12" tag); Sidd asked for it woven into an actual sentence a
reader would understand, so it lives in `.brief-progress-note` instead, which is why no CSS
change was needed — the row's layout is unchanged. True-cold-start (no cache row ever for
that key) needed no new code: the backend already skips the SSE phase-1 event entirely when
there's no cache row, so the prior-sentence branch is simply never reached.

---

## 2026-09-13 — Briefing showed stale text with no age on it; boot-time TDZ throw was the real cause

**What** — Two linked fixes. (1) `markdown.js` declared its briefing-history state (`_histList`,
`_histKey`, `_histOpen`, `_histViewing`, `_liveBackup`) below the module-load call to
`fetchBriefing()`, so `_histExit()` read `_histViewing` inside its temporal dead zone and threw on
every page load; the five declarations moved above that call. (2) The freshness bar now starts on the
phase-1 cached payload instead of waiting for `done`, `/api/briefing` sends `cache_ttl_s` on phase 1
so the bar can compute staleness, `saveSnapshot()` now runs *after* the ticker paints, and
`restoreBriefing()` re-arms the ticker via a new `_lastFreshness`. Also added a refetch on tab
refocus when the displayed briefing has outlived its TTL.

**Why** — Sidd read a "Global News — Last 3 Hours" briefing on 2026-09-04 that had been generated
11.5 hours earlier (snapshot 3159, `2026-09-04 12:00:22`), with no "Generated … ago" line anywhere on
the card to say so. It had no Lindsay Clancy coverage because the mistrial broke after that text was
written — the editor selects the story correctly when given the current window (verified: candidate
#1 of 40, 172 sources, chosen). The cache was long past its 3h TTL and should have regenerated on
visit, but `briefing_history` shows no regeneration for that visit at all. The TDZ throw explains it:
`fetchBriefing()` assigns `_briefingView`/`_briefingHours` and *then* calls `_histExit()`, so the
throw left the unchanged-view guard poisoned and every later call early-returned. The client never
fetched a briefing; the page served whatever was already rendered, indefinitely.

**How it was verified** — On dev :8016 with `markdown.js?v=30`: console clean on load (was
`ReferenceError: Cannot access '_histViewing' before initialization` at `_histExit`→`fetchBriefing`
→ module load, reproduced twice); `_histExit()` called manually returns without throwing; freshness
renders `Generated 3m ago · Next update in ~23h · From 9 articles`; dismiss blanks it and restore
brings it back (previously blank forever); phase-1 SSE payload now carries
`{"done": false, "cached": true, "generated_at": "...", "cache_ttl_s": 86400}`. Prod smoke run after
promotion.

**Files** — dashboard/static/js/markdown.js, dashboard/static/sw.js (v33→v34),
dashboard/templates/index.html (markdown.js v28→v30), dashboard/routes/api_briefing.py,
dashboard/briefing.py (comment only).

**Notes** — `FRESH_BY_HOURS[3]` is left at 3h but its comment was wrong: it claimed to match the
prewarm cadence, and observed prewarms land every 4h (00/04/12/16/20 UTC), so the cache is stale ~1h
in every 4 and visits pay for on-demand regen on top of prewarm. Aligning the two is a real decision
about cost vs freshness and was deliberately not made here. Not yet verified: a genuinely stale
briefing painting its red `bf-stale` class — dev's slice ends 2026-08-29, so testing used a 720h
window against a fresh cache.

---

## 2026-08-30 (later) — Methodology rewritten as technical documentation; prose pass on both static pages

**What** — `methodology.html` restructured as numbered sections (Data acquisition / Event clustering /
Feed ranking / Topic pills / Briefings / Failure modes) with duplicated explanations folded once into
the section that owns them ("why counts mislead" merged into Ranking, "why keywords weren't enough"
merged into Pills). All `{{ }}` live-value bindings kept identical. `about.html` keeps its general
level; only the pass comes for tone: puff subtitle, negative-parallelism openers, and the bio
rewritten shorter. Neither page's claims changed.

**Why** — Both pages read as LLM-shaped prose. Audited against the Wikipedia field guide for AI
writing: stacked "not X, but Y" constructions, participle-clause tidbits at sentence ends,
boldface-lead list items, triads everywhere, and mid-sentence em-dash glue are all over the old
versions. The rewrite keeps every factual claim and every measured number, and drops the cadence that
says a machine wrote it: one dash where there were four, plain list items, section numbers doing the
work of connective adverbs.

**How it was verified** — Rendered on dev :8016 post-deploy; both pages 200 and the Jinja variables
(judge model, precision figures, weights) resolve identically. Post-rewrite scan of the visible
text: zero "not X, but Y" constructions (was a dozen), em-dashes on Methodology down to 5, the only
remaining "rather than" uses being genuine contrasts. Homepage and briefing checks unaffected.

**Files** — dashboard/templates/methodology.html, dashboard/templates/about.html.

**Notes** — The Wikipedia field guide's own caveat applies: those signs are associations, not proof,
and fixing cadence ≠ making text human. No claims were touched. The editorial-policy line at the foot
of About ("the mistakes are mine") survived because it was already the most human sentence there.

---

## 2026-08-30 — Briefing timeline ("scroll back in time")

**What** — Every briefing card now carries a "⏱ N past briefings" affordance listing the snapshots
stored for that exact view+window in `briefing_history` (3,005 rows since 2026-07-26). Clicking one
renders the stored briefing through the same markdown pipeline and shows a banner ("You are reading
the briefing as of … — back to the live briefing"); the back path restores the verbatim live state
and restarts the freshness ticker. New read-only endpoints `/api/briefing_history?view=&hours=` and
`/api/briefing_history/<id>`.

**Why** — Sidd asked "we are keeping track of briefings over time, right?" — we were, silently, at
~70 snapshots/day, and nobody could see any of it. This turns the most expensive artifact the site
produces (LLM-written briefings) into a browsable continuity record.

**How it was verified** — Dev (:8016) end-to-end in a real browser: toggle appeared with the real
count, the snapshot list opened, a stored briefing rendered with the banner, and back-to-live
restored state with the ticker running. Global 24h on dev returned 3 snapshots and full body text
from both endpoints. `node --check` passes on the edited markdown.js.

**Files** — dashboard/routes/api_briefing.py, dashboard/static/js/markdown.js (v27),
dashboard/templates/index.html (#briefHist/#briefHistPanel containers, css v23), dashboard/static/css/dashboard.css,
dashboard/static/sw.js (shell v31).

**Notes** — During this, found + fixed the served mojibake ("âœ¦ AI Briefing") introduced by 955f727's
PowerShell transcoding (previous entry covers the repair). Sparse pre-existing damage inside
*stored* briefing text (~4 of the most recent 120 rows; em-dashes → �) noted for later; it rides in
via the prewarm console path and predates this feature.

---

## 2026-08-30 — Repair a cp1252/UTF-8 double-encode in index.html and sw.js

**What** — The served homepage had been rendering "âœ¦ AI Briefing", "·", "…", "–", "●" etc. as
mojibake glyphs. 15 corrupted runs in `dashboard/templates/index.html` and 2 comment lines in
`dashboard/static/sw.js` repaired to the intended characters; cache bumped v29→v30 so clients
pick up a clean shell.

**Why** — The site publicly read "âœ¦ AI Briefing" to every visitor. Root cause: 955f727's edits
passed the files through a cp1252-reading step (the PowerShell 5.1 transcoding trap, now
documented in CHANGELOG as at least the second time this exact failure class has shipped).
Everything else in that commit (prewarm fix, in-paint progress row) is untouched — this commit
is byte-repair only.

**How it was verified** — `git show e48d8cf:…index.html` clean vs `955f727:…index.html`
corrupted pins the introduction to the latter; an exact-mapping repair script was applied to
fetched working copies (diff before/after shows only the suspect sequences); post-deploy curl of
the live page shows the label decodes to ✦ and a residual-mojibake scan returns zero markers on
both files. The other six files touched since e48d8cf scanned clean and were not modified.

**Files** — dashboard/templates/index.html, dashboard/static/sw.js, CHANGELOG.md.

**Notes** — same-class mitigation worth considering later: a one-liner `content check` in
deploy_guard or smoke.sh that asserts the label decodes (the 200-OK-with-mojibake failure passed
smoke 20/20 this morning, because every smoke assertion is API-JSON, not rendered text).

---

## 2026-08-29 (later still) - Briefing prewarm: fix an inverted demand signal, and say what is happening while a briefing is written

**What** - Two changes, one cost and one UX.
(1) `prewarm_briefings.py` now picks its combo list from `pageview_log` (what people look at),
ranked by DISTINCT VISITORS, instead of from `briefing_history` (what got generated). It warms
<=12 combos with >=2 distinct visitors in 14 days, down from the 29 it was walking.
(2) When a briefing has to be written live, the panel now says so: a labelled progress row with a
running seconds counter, and one line explaining that only the most-read views are written ahead
of time and this one is made on demand to keep running costs down.

**Why** - **The demand signal was inverted.** A `briefing_history` row is written only when a
briefing is GENERATED; a visit that hits a warm cache writes nothing. So every combo the
prewarmer successfully kept warm produced no `trigger='visit'` rows and looked like zero demand,
while combos nobody reads missed cache, wrote a visit row, and looked like demand. The list was
selecting on cache misses, which anti-correlate with popularity. It was walking 29 combos and
regenerating 13 per run, 5 runs/day = ~59 generations/day, against **27 human briefing reads per
week**. Measured over 7 days: 411 prewarm generations served 27 visits.

This also corrects PLAN-100X's cost model. Briefings, not the judge, are the dominant gdelt cost:
judge 16,739 judgements @20/call = ~836 calls = ~$0.97 (31%); briefings 438 generations x ~2.94
calls = ~1,287 calls = ~$2.13 (**69%**) over the same 7 days. gdelt total is $0.443/day.

**How it was verified** - Combo selection run against live prod usage: 12 combos, `_all:3` first,
versus 29 before. Frontend built and exercised on **dev :8016** (possible for the first time -
the dev slice rebuild was fixed earlier today): assets serve the new code, a live generation of an
uncached combo (`medical-devices:24`) returned HTTP 200 with a complete briefing. `smoke.sh`
against dev scored 19/20, the one failure being the documented dev-slice aging trap (`hours=1`
against a static snapshot rebuilt 2h earlier - it was 20/20 immediately after the rebuild, and
`language` values are present and proportional in the slice). Prod control: 20/20 before and
after.

**Files** - `pipeline/prewarm_briefings.py`, `dashboard/static/js/markdown.js`,
`dashboard/static/css/dashboard.css`, asset versions in the templates, `sw.js` CACHE bump.

**Notes** -

*Demand is ranked by distinct visitors, not views, and that changes the answer.*
`geopolitics-conflict:3` has 88 views but only **2 distinct visitors** - one enthusiast or
crawler, not breadth. `_all:3` has 495 views from **306 visitors**: 68.6% of all pageviews. The
next-broadest key has 5 visitors. Ranking on raw views would have warmed one person's habit above
views that many different people open.

*The measurement window is 18 days, not 30.* `pageview_log` starts 2026-08-12. Every percentage
above is over 2026-08-12..08-30 (723 views). Worth re-checking once there is a full month.

*The progress panel is deliberately delayed 700ms, and deliberately stays past first token.*
Both numbers come from `perf_samples`, not taste. A cached briefing lands at p50 0.2s / p90 0.8s
(n=872), so painting the state immediately would flash "writing this briefing now" on nearly
every warm load and read as slowness rather than transparency. A live generation shows its first
text at p50 0.34s but does not finish until p50 2.9s / p90 10.8s (n=379), so a note that
disappears at first token is a note nobody reads - it stays until `done`.

*Reduced-motion users get a steady dot, not a frozen ring.* A spinner with its animation removed
reads as a bullet point and implies nothing is happening.

**Not done here, and deliberately**: the judge-by-cluster item from PLAN-100X Phase 4 was
**killed on measurement** and is written up in the plan. Clustering covers 0.77% of crawled
articles (it is a near-duplicate detector for syndicated stories; minimum cluster size 2,
singletons never stored). Only 516 of 13,836 judged urls (3.7%) are clustered, spanning 217
clusters, so cluster-inheritance would cut judge calls by **2.2%**, not the ~70% assumed - a
ceiling of about $0.003/day. Do not build it.

## 2026-08-29 (later) - Phase 0: the dev slice can be rebuilt again, and the sec-tracker 404 loop is identified

**What** - Two open wounds from PLAN-100X Phase 0.
(1) Added the missing `scripts/build_dev_snapshot.py`. `rebuild_dev_slice.ps1` has invoked it
since it was written, but the script was never committed and existed nowhere on disk, so every
rebuild failed rc=2 and the dev slice sat frozen at 2026-07-19..07-26.
(2) Identified what actually produces the endless `GET /api/watchlist/status` 404s on
sec-tracker. **It is not the frontend.** See below - the fix is a one-line kill and is pending
Sidd's go-ahead, so this item is diagnosed, not yet closed.

**Why** - The dev slice being five weeks stale made dev-first verification worthless: any
short-window assertion (`hours=1`, `hours=24`) fails against a stale snapshot regardless of the
code under test, so the instruction to "test on :8016 first" could not be followed. It already
cost the entity-spine work (2026-08-29 earlier entry), which had to be built with dry runs
against prod instead.

**How it was verified** - `rebuild_dev_slice.ps1` end to end: rc=0 in 19s, dev dashboard came
back healthy on :8016. Slice window moved from 2026-07-19..07-26 to
**2026-08-22 19:46 .. 2026-08-29 22:47**, latest article 53 minutes old, 1,818,352 rows total
(gal 782,451 / gal_recent 782,451 / gkg 140,024 / article_tags 29,384 / clusters 1,836 /
cluster_members 5,774 + the reference tables whole). `tests/smoke.sh` run from the Mac against
`BASE=http://gpu-host:8016`: **20/20**. Prod smoke re-run: 20/20.

**Files** - `scripts/build_dev_snapshot.py` (new).

**Notes** -

*The slice is keyed on `crawled_at`, not `published_at`.* `gal.published_at` holds values from
2025 through 2026-12 because publishers lie in their metadata, so slicing on it yields an
incoherent window with a random tail. `crawled_at` is our own ingest clock. This is also what
`gal_recent` is really maintained on - it holds ~8 days of crawls while its own `published_at`
range spans 2025-08..2026-12 - so keying on `crawled_at` reproduces prod's true shape, garbage
publication timestamps included, which is the point of a fidelity slice.

*`gal_recent` was missing from the old dev slice and that quietly invalidated dev testing.*
`dashboard/articles.py::_has_gal_recent` routes around the table when it is absent, so dev was
exercising a **different query path than prod** - a dev-first check could pass on code that
fails in production. It is copied now.

*`events` (3.6M rows) and `mentions` (9.7M rows) are deliberately not copied.* Neither table is
read by anything: there is no `FROM events` or `FROM mentions` anywhere in `dashboard/` or
`pipeline/`. They are ingested and never queried. Copying them would several-times the rebuild
for data nothing looks at. Worth a separate look at whether they should still be ingested.

*The slice is built into a new file and swapped, not rebuilt in place.* DuckDB does not return
freed pages to the OS, so `CREATE OR REPLACE` in place grows the dev database on every run. The
build also refuses to swap in a slice where any of gal/gal_recent/gkg/article_tags/fda_companies
came out empty, and leaves the previous database at `gdelt.duckdb.prev`. A dropped SSH mid-build
therefore leaves the working dev database untouched.

*Second phantom reference, not fixed.* `rebuild_dev_slice.ps1`'s header points at
`scripts/kick_rebuild.ps1` for the one-shot-task pattern. That file does not exist either. The
rebuild is short enough (19s) that running it directly over SSH is fine, so this is recorded
rather than fixed.

*The sec-tracker 404 loop: the documented diagnosis is wrong.* PLAN-100X and the skill doc both
say "frontend 5s-polls `/api/watchlist/status` -> 404 forever". The frontend does no such thing:
there is no reference to `watchlist` and no `setInterval` anywhere in
`~/projects/sec-tracker/frontend/src` or in the built `dist` bundle, and nginx has logged exactly
one request for that path ever (24/May/2026, from curl). A `tcpdump` on loopback shows the real
caller is `User-Agent: curl/8.5.0` against `localhost:8111`. It is **PID 2093467, parent PID 1,
uptime 96 days 23 hours** - an orphaned shell loop:

    zsh -c until curl -s 'http://localhost:8111/api/watchlist/status' |
      python3 -c '...exit(0 if d.get("warm_status") == "idle" else 1)'; do sleep 5; done

An agent session on 2026-05-24 launched it to wait for a cache warm, the endpoint 404s so the
JSON parse never yields `warm_status == "idle"`, the loop's exit condition is unreachable, and it
has re-polled every 5 seconds ever since - on the order of 1.7 million requests. It was
reparented to init when that session ended. The correct fix was to kill PID 2093467; implementing
the endpoint would merely have fed a runaway loop that nothing was waiting on.

**CLOSED 2026-08-29 20:13** - Sidd ran the kill. Verified: `ps -p 2093467` gone, and
`journalctl -u sec-tracker --since '60 sec ago' | grep -c watchlist/status` = **0**, against a
steady 12/min before. (A first check 90 seconds after the kill still counted 13 hits and briefly
looked like a second poller; that window straddled the kill. The 60-second window after it is
clean.) No endpoint was added and no sec-tracker code changed - the 404s had exactly one cause
and it was not in the application.

This is the same class as the documented "ssh-spawned processes survive as unkillable orphans"
gotcha, which until now was recorded only against gpu-host. It happens on pipeline-host too,
and an orphan can outlive the session that made it by months without anyone noticing, because
the only symptom is log noise on a service nobody was watching.

## 2026-08-29 - Entity spine: entity_registry + tiered alias table (PLAN-100X Phase 1)

**What** - New `pipeline/entity_registry.py` builds two tables in `data/gdelt.duckdb`:
`entity_registry` (one row per real-world company, fused from SEC filers + FDA establishments)
and `entity_alias` (news-side organisation strings mapped onto those entities, each row carrying
its match tier, an `auto_join` flag and a confidence). Plus `entity_build_log` (append-only build
reports). Offline build, ~42s over the full 2.74M-row GKG scan. **Nothing reads these tables
yet** - no dashboard, API or briefing code was touched. This is the spine only.

**Why** - The news<->company link was `fda_match_cache` name matching, whose `stripped` tier is
structurally noisy (UNESCO->Olympus, 'Patterson' the flooring firm). An attempted `fda_match`
view resurrection was rejected on 2026-08-28 for exactly that reason. Every planned surface -
follow loops, company pages, register-aware briefings - needs a company link it can trust, so
the link gets built and audited once, on its own, instead of being re-derived per feature.

**How it was verified** - Full build, read-only compute + one write burst, dashboard left
serving throughout. Coverage: 17,966 SEC filers + 8,594 FDA establishments -> 26,081 entities,
of which 260 carry both an SEC CIK and an FDA owner/operator number (299 establishments fused;
some filers own several). 8,649 entities pass the liveness test. GKG scan: 2,744,936 rows,
1,065,804 distinct normalised organisation strings -> 5,479 auto-join news edges
(3,832 T1_NAME_DISTINCT, 1,642 T1_NAME_SINGLE, 5 T2_SUCCESSOR) and 331 refused as
T3_DEAD_FILER.

Hand audit of 200 auto-join news edges drawn uniformly from that population (seed 1, identity
aliases excluded), adjudicated by hand against name/ticker/exchange/SIC - full adjudication in
`docs/entity-spine-audit-2026-08-29.md`. Two measures, deliberately not conflated:
**link precision (does the alias denote this entity) 198/200 = 98.5%, which clears the >=97%
gate**; alias ambiguity (right entity, but a share of mentions are about something else) 8/200 =
4.0%, carried into Phase 2. The 3 wrong links were `SU` -> SU Group Holdings (a 2-character
acronym fragment), `DOVER` -> Dover Corp (the town dominates the mentions), and
`GLOBAL ENTERTAINMENT` -> a shell filer. Two guards were added *after* that measurement, so the
98.5% is not circular: `MIN_SINGLE_TOKEN_LEN = 3` (drops 214 one- and two-character org strings;
the correct 3-character names RXO, DHT, IDT are unaffected) and a 3-entry `ALIAS_BLOCKLIST` with
the reason recorded inline per entry. The shipped build therefore has 5,464 auto-join news edges
(3,831 T1_NAME_DISTINCT, 1,628 T1_NAME_SINGLE, 5 T2_SUCCESSOR), 326 refused as T3_DEAD_FILER,
214 refused as too short, 3 blocklisted. Prod unaffected throughout: `tests/smoke.sh` run from
the Mac after the build, 20/20.

**Files** - `pipeline/entity_registry.py` (new). New tables `entity_registry`, `entity_alias`,
`entity_build_log` in `data/gdelt.duckdb`. No existing file modified.

**Notes** -

*The plan's domain tiers are not implementable and the spec was corrected.* PLAN-100X specifies
"T1 exact normalised legal name **or shared domain**" and "T2 suffix-stripped **+ shared
domain**". No company-domain data exists anywhere in the fleet: SEC `companies` is
(cik, ticker, name, updated_at, sic, sic_description, exchange, fiscal_year_end); `fda_companies`
is (owner_operator_number, firm_name, site_count, product_count, device_classes,
medical_specialties); GKG's domain columns are the *publisher's* domain, not the subject
company's. T2-as-written can never fire. The `domains` column is kept in the schema, empty, for
the day a source appears - do not populate it from GKG.

*The replacement discriminator is a liveness test, not a sector test.* A single-token name
auto-joins only if its entity is currently exchange-listed OR has an SEC filing period on/after
2025-01-01. Both halves are load-bearing: recency alone drops foreign private issuers (they file
20-F, so they have no `snapshots` rows at all - Shell, Prudential, Canon, Shimadzu, Sysmex,
Nihon Kohden); exchange alone keeps dead shells that still carry a ticker (MORGAN GROUP HOLDING
CO, MGHL, last filed 2023). Validated against the false joins found by hand: it rejects TESCO
CORP (the mentions are the UK grocer, not an SEC filer at all), MORGAN GROUP HOLDING CO (the
mentions are JPMorgan/Morgan Stanley), "Alphabet Holding Company, Inc." (a shell, not Google's
Alphabet - the test also picks the right Alphabet from the collision), Aurum Inc. and MERIDIAN
CO LTD, while keeping Apple, Oracle, Chevron, Visa, Shell and Canon.

*Rejected, with numbers - do not retry sector/SIC compatibility as a discriminator.* It was the
obvious substitute for the missing domain signal. Of the 260 SEC<->FDA joins, ~26 pair a
non-medical SIC with an FDA establishment and every one inspected is correct: Sony, Ricoh,
Shimadzu, Sysmex, Stericycle, Sharps Compliance, TE Connectivity, TD SYNNEX, Sanmina, Plexus,
MOOG, Procter & Gamble, Thermo Fisher, Stratasys, Nihon Kohden, Ottobock, Sectra, Teladoc,
Tempus AI, Varex, Nortech, Omnicell, Theragenics, Senseonics, Response Biomedical, Synergetics.
Industrials and electronics firms are legitimately FDA-registered (medical displays, 3D-printed
healthcare parts, sterilisation services, contract manufacture). A sector gate would discard
~10% of the correct joins to catch noise that is not there.

*Known recall cost, deliberately taken.* The liveness test blocks 331 news edges whose only SEC
row is a dead filer. Some of those mentions are real and high-volume - GOOGLE is the single
largest organisation string in GKG (~4.7k mentions per 300k rows) and its SEC row, `GOOGLE INC.`,
last filed in 2015. A small hand-curated `SUCCESSORS` map in the module redirects the ones worth
redirecting (GOOGLE->GOOGL, LINKEDIN->MSFT, RAYTHEON->RTX, SPRINT->TMUS, TIME WARNER->WBD);
names whose successor is not an SEC filer (TWITTER/X, MONSANTO/Bayer, SEARS, SAFEWAY, MCAFEE,
DIRECTV) are listed there with a null target so the next reader knows they were considered and
left blocked. Extending that map is the cheapest available recall win.

*The ambiguity class is a real, measured limitation and Phase 2 must handle it.* No build-time
name rule can separate "shares fell on the Nasdaq" from "Nasdaq, Inc. reported earnings" - and
`NASDAQ` is the single largest alias in the corpus at 38,931 mentions. Mention-level
disambiguation (article context against the entity's sector) is an entry condition for the
follow loop: without it, a follower of NDAQ receives every market story on the site.

*Second identity gap, found while measuring, not yet closed.* `fda_regulatory_events` carries
only a free-text `firm_name` and no `owner_operator_number`, so the register does not join to
`fda_companies` by key. Exact normalised-name match covers 607 of its 1,237 distinct firms
(49.1%); only 83 (6.7%) reach an SEC filer. So `entity_registry.fda_firm_ids` links an entity to
the *establishment* list, not to the register entries a company page would show. Phase 3 needs
that second hop built and measured on its own.

*Dev-first was not possible for this one.* The dev slice is a static 7-day snapshot whose
rebuild is currently broken (`scripts/build_dev_snapshot.py` is referenced by
`rebuild_dev_slice.ps1` and absent from both trees - PLAN-100X Phase 0, still open), and a
partial GKG cannot validate a full-corpus entity build. Mitigation used instead: the build is
read-only until a single terminal write burst, it creates only new tables, and it was run twice
in `--dry-run` (300k sample, then the full corpus) before anything was written.

## 2026-08-28 (later) — FDA panel: interactive rows, canonical source links, honest footnote

**What** — Rows in "Recent FDA Actions" are now interactive: clicking a row expands it to the full
product description + reason (the 120-char clamp was revealed only via title-tooltip — dead on
touch). Firm names keep their org-filter jump with a real affordance ("Filter the news to this
company"). 510(k) rows link to the canonical FDA clearance summary page
(`accessdata.fda.gov/scripts/cdrh/cfdocs/cfpmn/pmn.cfm?ID=<K-number>`, reachability verified by
hand on K260563 → 200). Enforcement/recall records have no stable public URL (IRES does not
deep-link; fda.gov search sits behind a bot challenge), so they expand in place instead. Panel
gains a footnote: straight from FDA feeds, *not read by the AI briefing*, and how to interact.

**Why** — Sidd asked three questions on screenshot review: (1) does the briefing read the panel
data — no (briefing.py has zero FDA-register awareness; separate design decision deferred, the
footnote covers the expectation gap), (2) rows aren't clickable — now they are, (3) is
openfda-agent integrated — it is not; the two systems share only the gateway. No code change on
Q1/Q3 tonight: mixing register facts into the citation-indexed briefing is a bigger contract move
than a UI session wants.

**How it was verified** — dev :8016 for syntax/styling; prod re-loaded with live data: panel
shows (200), rows render badges/firms/dates; 510(k) anchor URL verified live. Smoke suite 20/20
re-run after the earlier deploy; unchanged files untouched.

**Files** — dashboard/static/js/markdown.js (v24), dashboard/static/css/dashboard.css (v21),
dashboard/templates/index.html (footnote), dashboard/static/sw.js (shell v27).

**Notes** — Second deploy of the evening inside the same lock discipline. The clickable-reason
rows deliberately do not use `<details>` to keep the flex row layout.

---
## 2026-08-28 — SEC charts you can actually read, the FDA panel back from the dead, and honest hosting claims

**What** —
*SEC page*: every bar now carries its own value printed above it (no hover needed — values were
tooltip-only, which does not exist on touch), every bar is period-labelled (`Jun 26`, not
every-other one), the zero baseline is always drawn, a dotted guide marks the window high with
its figure, and each chart gets one computed takeaway sentence underneath ("Latest: $198M —
rising in 3 of the last 6 quarters"). The margin chart labels its floor, ceiling, and latest
point. New template functions `bars_takeaway`/`line_takeaway` in sec_explain keep the no-LLM
contract: every sentence is a template over stored numbers.
*FDA panel*: the "Recent FDA Actions" panel now opens on the **FDA agency pill view** (and any
future fda_match view). It was unreachable before: its JS gate required view kind `fda_match`,
which zero views have had since the July overhaul converted Medical Device Companies to a pill,
and even had a view qualified it could not show: `#fdaEventsPanel{display:none}` was never
overridden (`loadFdaEvents` set inline display to `''`, which falls right back to the stylesheet
rule — the panel could literally never have been visible since that CSS landed).
*Copy truth*: the footer said "self-hosted on personal hardware" while the briefing/judge LLM
runs on Fireworks. Footer now says pipeline & site run on personal hardware, AI writing by a
hosted open-weights model; About/Methodology attribute the model host (Fireworks) separately
from our self-hosted gateway. Our own GPU claim stays scoped to embeddings, which it is
actually true of.

**Why** — Sidd's screenshots said it: the SEC trend charts had no axes, no values, and an
illegible every-other-tick label — pure Tufte, zero comprehension. The FDA side was invisible
despite the feature existing (see the two-layer hide above). And the self-hosted claim was
false advertising the moment briefings left the building.

**How it was verified** — On the dev instance (:8016): tests/test_sec_explain.py 18/18 pass
incl. 2 new takeaway tests and the byte-identical-copies guard; /sec-analysis?ticker=BAH
renders 16 value labels, guides, and 3 takeaway sentences (screenshot-reviewed); the FDA view
shows the panel (empty-state text on the dev slice, whose fda_regulatory_events is empty);
footer renders the new copy; /api/views intact. All files fresh-fetched from prod and diffed
pre-deploy.

**Files** — dashboard/routes/sec_analysis.py, dashboard/templates/sec_analysis.html,
dashboard/static/css/sec.css, dashboard/sec_explain.py, pipeline/sec_explain.py,
tests/test_sec_explain.py, dashboard/static/js/dashboard.js, dashboard/static/js/markdown.js,
dashboard/templates/index.html (footer + asset versions), dashboard/templates/about.html,
dashboard/templates/methodology.html, dashboard/static/sw.js (cache v24→v25).

**Notes** — A wider FDA Companies resurrection (a new `kind=fda_match` view) was built and
rejected in dev: the name-match feed returned UNESCO-Olympus/Alma-Center/Patterson-flooring
noise (common-word firm collisions), the GKG cache branch ignores `match_types` entirely, and
`matched_name` never surfaces into the API payload, so the "FDA co." badge can't render.
Documents as the follow-up: to revive that view properly, constrain the GKG branch by match
type, surface matched_name on the unified feed, and gate stripped names semantically. sw.js
shell-cache only serves `/`; sec-analysis/methodology/about are not shell-cached, so only the
index shell needed the cache bump.

---

## 2026-08-26 — Briefings get an editor, and say who they passed over

**What** — The briefing is now two LLM calls. An **editor** reads 40 candidates (up from 12)
and picks ~10, recording one line on why each was chosen and why anything that is not a news
article was rejected; a **writer** then composes from that selection. Briefings roughly doubled
in length (3-5 sentence lede, 8-12 two-sentence highlights, a "What to watch" paragraph and a
"Quieter but notable" pick). The ⓘ panel shows the whole selection — chosen, rejected, and
considered-but-not-selected. Story threads were unfrozen and re-keyed per view. New
`pipeline/textfilters.py` drops pages that are not articles at all.

**Why** — Selection was pure arithmetic: the Importance score took the top 12 and the model
narrated them in order. There was no editorial judgement anywhere in the product, and on the
global view slots 7-12 were routinely a section index ("Food and drink - Hull Live"), a job
posting, and an evergreen ETF listicle — all visible to any visitor through the ⓘ panel.

The 12 was itself a cost cut (50 → 20 → 12, commit `1aabb80`, "Cut briefing LLM spend ~30x").
That commit's savings came from four other changes — leaving Cerebras, demand-driven prewarm,
skipping thread updates, scaling freshness. Measured against seven real stored prompts a source
line is ~64 tokens, so 12 → 40 costs about **$0.24/month**. It was a bad trade made under
8×-worse pricing, and it starved the model of anything to choose between.

Deliberately NOT filtered: low-salience *real* news. A High Court ruling in Allahabad or a fatal
crash near Middlesbrough is a real event, and keeping such stories in the pool is what makes the
briefing worth reading twice. Only structural non-articles are hard-dropped; the editor is asked
to include at least one consequential but under-covered story.

Threads were frozen: updates were switched off during prewarm in that same commit and organic
visits are rare, so several lists had not moved since 30 July while every prompt still described
them as "ongoing story threads you have been tracking". They now update on prewarm too, gated to
once per view per 3h and, for prewarm, only for views a human has actually opened in 30 days
(the same demand signal `prewarm_briefings.py` already uses). Re-keyed from `cache_key`
(view×hours) to `view_id`: a storyline belongs to a topic, not a time window, and one view was
carrying up to six divergent thread lists — 106 rows collapsed to 18.

**How it was verified** — End to end against live production data in a throwaway copy of the
dashboard (prod untouched, real data read-only):

- **Citation integrity**, the highest-risk regression: the writer cites *candidate* numbers, so
  `sources_json` keeps all 40 in 1..40 order. A generated briefing cited
  `[3,4,6,9,10,13,19,27,37,38]` — exactly the chosen set, non-consecutive, none out of range,
  each indexing back to itself. A renumbering slip here would point every citation at the wrong
  article while looking entirely normal.
- **Editor quality**: on Geopolitics it rejected an opinion column as "Opinion piece, no new
  event" and a sensational claim as "lacks verifiable event", while selecting Qatar-Iran
  mediation and a Hormuz shipping warning.
- **Fail-open**: with `_chat` monkeypatched to return junk, and separately to raise, selection
  falls back to the Importance top-10 and the briefing proceeds unchanged.
- **Thread migration**: 106 → 18 rows, one per view, deduped to each view's most recent list;
  re-running the migration is a no-op.
- **Junk filter**: 6,000 live titles, 0.92% dropped, and **0 of the top 300 clusters** — the
  population briefings actually draw from. Every drop was eyeballed.
- Output length landed at ~1,090 tokens, the intended ~2×. `tests/smoke.sh` 20/20.

**Files** — `pipeline/textfilters.py` (new), `pipeline/build_clusters.py`,
`dashboard/briefing.py`, `dashboard/routes/api_briefing.py`, `dashboard/articles.py`,
`dashboard/webutil.py`, `dashboard/models.py`, `dashboard/routes/pages.py`,
`dashboard/templates/methodology.html`, `dashboard/static/js/dashboard.js`,
`dashboard/static/sw.js`.

**Notes** — Measured cost: editor ~$0.00082, writer ~$0.00091, **~$0.0017/briefing ≈
$2.26/month** at ~1,300 generations, plus ~$0.59/month for threads. Budget was $2-3.

Two things learned the hard way, both worth remembering:

1. **`gpt-oss-120b` is a reasoning model and reasoning tokens are billed as output.** At
   `max_tokens=1800` the editor returned a **completely empty** response — not truncated, empty
   — because the budget was spent before the JSON began. It needs 4000. The writer's existing
   8000 carries the same note.
2. **Asking for a verdict on every candidate cost 3× more than asking only about the ones it
   acts on.** Emitting `chosen`/`not_news` only, with `reasoning_effort: "low"`, cut editor
   output from ~2,400-3,400 tokens to ~700 and brought the month from $4.03 to $2.26. The ⓘ
   panel still lists everything else as "considered but not selected" by difference.

Also fixed: the SSE path bound `generated_at` only inside `if briefing:` but reported it in the
terminal event, so a falsy normalization raised `UnboundLocalError` mid-stream and reached the
client as a silently truncated response. And the non-streaming path recorded a strictly smaller
`meta_json` than the SSE path, so prewarmed briefings — the ones most visitors see — had a
thinner ⓘ panel than human-triggered ones; both now write the full set.

`pipeline/textfilters.py` is stdlib-only on purpose: importing `build_clusters` into Flask would
run its module-level `logging.basicConfig` and reconfigure the root logger in the web process.

## 2026-08-26 — Measuring pill precision took the site down; the page reported numbers nobody had checked

**What** — `pill_eval` now opens a **read-only** DuckDB connection instead of a read-write one,
and its default pill list covers all 17 categories that have intents (seven were never
measured). `/methodology` now states precision measured from the newest `pill_eval` report,
injected via `_doc_facts()`, rather than hand-written prose.

**Why** — Two problems, one causing the other.

1. **The eval held the write lock through every LLM call.** `main()` opened
   `_open_connection(DB_PATH)` (read-write) and kept it for the whole run while `eval_pill`
   made judge calls taking minutes. DuckDB is single-writer, so measuring precision 503'd the
   live feed for the entire run — and the more pills you measured, the longer the site stayed
   down. This is exactly the failure the repo's own rule warns about ("never hold a write
   connection through LLM calls"). The eval only ever SELECTs, so read-only is correct.
   Verified during a 17-pill run: `/api/stats` answered in 0.11s throughout.

2. **The page's numbers were unverifiable and, once checked, wrong.** `/methodology` claimed
   "every pill measures roughly 75–94%". Those figures were hand-copied in July and survived
   the six weeks during which the judge was not running at all (see the 2026-08-22 entry). The
   first full measurement after the fix says otherwise:

   | | precision |
   |---|---|
   | Geopolitics & Conflict, FDA | 0.950 |
   | Energy & Climate | 0.912 |
   | Supply Chain | 0.725 (was 0.25 under keywords) |
   | **Cybersecurity** | **0.613** |
   | **AI Governance** | **0.600** |
   | **Semiconductors** | **0.562** |

   Range 56–95%, median 76% across 16 live pills. The claimed 75% floor was wrong for four
   pills. The page now publishes the real spread and names the three weakest, because a
   transparency page that flatters is worse than no page.

   Precision facts are now read from the newest report in `data/pill_eval/` at render time, so
   they cannot drift from what was last measured. Seven pills that had `PILL_INTENTS` but were
   missing from `DEFAULT_PILLS` — including `geopolitics_conflict`, `public_health` and
   `energy_climate`, three of the busiest — had never been measured once.

Also corrected on the page: it rendered `BRIEFING_MODEL` where it meant the **judge** model
(correct only by coincidence — both are `gpt-oss-120b` today, and it would have gone quietly
wrong the first time either was repointed); it described "Medical Device Companies" as a live
pill, which it has not been since `meddev_companies` was removed; and it implied judging is
instantaneous, when tagging runs at ingest and judging a cycle behind it, so the newest cards
can briefly show a `keyword` badge.

**How it was verified** — 17-pill eval run end to end while polling the live site (0.11s
responses throughout, no 503s). `_pill_precision_facts()` exercised against the real report
before deploy. Live page re-fetched after restart: renders "56% to 95%, median 76% across 16
pills"; the strings "75–94" and "Medical Device Companies" are gone. `tests/smoke.sh` 20/20.

**Files** — `pipeline/pill_eval.py`, `dashboard/routes/pages.py`,
`dashboard/templates/methodology.html`.

**Notes** — `fda` is deliberately excluded from the published range: it samples the raw FDA
name-match cache, which no longer backs any live pill, and scores 0.100. Including it would
advertise a 10% floor for something no reader can open.

Not fixed: `pill_eval`'s "worst offenders" summary crashes with `UnicodeEncodeError` on
Windows' cp1252 console when a title contains a non-breaking hyphen. It fires *after* the JSON
report is written, so no data is lost — but the traceback makes a successful run look failed.

The three weak pills (Semiconductors, AI Governance, Cybersecurity) are a tuning problem in
their `PILL_INTENTS` wording and thresholds, not a mechanism problem, and are the obvious next
piece of work.

## 2026-08-22 — The LLM judge had never seen a single keyword-tagged article

**What** — `pill_scorer.stage_batch` now gates the judge on *judged* status
(`matched_via='judge'`) instead of *tagged* status. Added `_judged_tags()`. A verdict on a
keyword-tagged article now replaces its keyword row (approved → judge row stands, keyword row
dropped; irrelevant → dropped outright). The demotion DELETE gained `matched_via <> 'judge'`,
and `score_new` no longer advances the watermark through a judge outage.

**Why** — The pill judge has been a no-op for keyword matches since the 2026-07-09 flip, so
`/methodology`'s central claim ("Only judge-approved articles get in") has been false for six
weeks and is falsifiable from the UI by anyone who clicks an inclusion badge.

When `SUFFIX` became `""`, `target_cat` became identical to the live category, which made
`already = _existing_tags(con, target_cat, urls)` the *same query* as
`kw_tagged = _existing_tags(con, k, urls)`. So `to_judge = cand - already` could only ever
contain semantic-net-only URLs — every keyword hit was its own skip set. Two consequences:
keyword false positives entered pills unjudged and permanently, and the demotion path that
exists to remove them within one cycle was unreachable dead code (`demoted` has been 0 since
the flip).

Measured on production, last 7 days: articles carrying **both** a keyword and a judge row in
the same category — which the intended design would produce constantly — numbered **0 across
all 16 categories**. Supply Chain, the pill whose keyword-only precision was measured at 25%
in July, was 6,582 unjudged keyword articles out of 6,787 (97%). Public Health 2,013/2,123
(95%). A grocery-store fire ("Fire outbreak rocks SPAR outlet in Calabar") reached the Public
Health briefing on the keyword "outbreak".

Two further defects fixed in the same pass, both found while tracing the first:

1. **The demotion DELETE had no `matched_via` predicate.** Inserts are applied before deletes
   in `score_new`, so once approvals started producing both a delete (of the keyword row) and
   a fresh judge row, the unqualified DELETE would have taken the judge row with it and
   dropped the article from the pill entirely — a data-loss bug that only becomes reachable
   *because* of this fix.
2. **The watermark advanced through gateway outages.** `score_new` wrote `WATERMARK`
   unconditionally, while a judge failure merely `continue`d. Since the watermark is a
   monotonic store `row_index` with no rewind, every article embedded during an outage was
   silently condemned to keyword-only membership forever, with nothing reporting it. It now
   halts without advancing and logs at WARNING; the next run retries those rows (idempotent —
   `_judged_tags` skips anything already ruled on).

**How it was verified** — A/B dry-run against live production data. `stage_batch` stages on a
read-only connection and writes nothing, so the old and new modules were run over the *same*
1,500-article chunk from the embedding store, with real judge calls:

| | judged | inserts | keyword rows replaced/demoted |
|---|---|---|---|
| OLD | 4 | 0 | 0 |
| NEW | 77 | 44 (supply_chain 36, public_health 8) | 67 (supply_chain 58, public_health 9) |

The 4 the old path judged were the semantic-net-only leftovers; the other 73 were keyword
articles it had never looked at. A 43% rejection rate on those two pills is consistent with
the 25% keyword precision measured in July. Backfill of the preceding 14 days via
`rescore_pills` + `flip_pills --mode replace` is tracked separately.

**Files** — `pipeline/pill_scorer.py`.

**Notes** — Judging keyword candidates costs roughly **$0.06–0.08/day** more (~2–3k additional
articles at ~$0.000026 each), which about doubles judge spend; GDELT's measured total was
$1.40/7d before this. Expect curated pills — Supply Chain most visibly — to shrink. That is
the feature working, not a regression.

Rejected: adding a `matched_via` index. The judged lookup rides the existing
`(source_type, article_id)` index with an IN-list of ≤400, and the dry-run's 27s for 1,500
articles is dominated by judge latency, not the lookup.

Not fixed here, deliberately: `calibrate_pills.py` parses `matched_detail` as a float, which
only works for `matched_via='semantic'` rows — judge rows store `"verdict|score"` and are
silently skipped, so calibration currently sees almost nothing on judged pills.

## 2026-08-02 — The daily SEC job could not have run; leverage sentence stopped reassuring the wrong companies

**What** — Fixed `GDELT-SecIngest`, whose derive stage would have failed on its first
firing. `sec_derive.py` now logs to a file and records its own `ingest_log` row.
`rule_leverage` no longer tells over-levered operating companies that their leverage is
normal. `/sec-analysis` is now linked from the header and present in `sitemap.xml`.

**Why** — Three things, found reviewing the feature the day it shipped:

1. **The task's second stage could not start.** The VBS ran `python -m pipeline.sec_derive`,
   but a scheduled task inherits `C:\Windows\System32` as its working directory, so the
   package was not importable — confirmed directly: `ModuleNotFoundError: No module named
   'pipeline'`. The task had never fired (`LastRunTime` 11/30/1999), so nothing had surfaced
   it. `&&` would have passed after a successful ingest and derive would have died on import,
   leaving **fresh snapshots with stale derived context** — precisely the failure the wrapper's
   own comment says it exists to prevent. Nothing would have reported it: this was the only
   wrapper in `%USERPROFILE%\bin\` with no output redirect, and `ingest_log` only ever
   recorded the ingest stage.
2. **`rule_leverage` reassured the wrong filers.** The "that is normal for a lender" clause
   fired on the ratio alone. Boeing, SIC 3721, sits at **96%** liabilities-to-assets — the page
   would have told a reader that was normal for a lender and not a warning sign. The rule also
   had no guard above 100%, where the known unverified data tail sits (~10% of tickered rows
   report liabilities > assets).
3. **The page was unreachable.** No link from anywhere, and absent from a `sitemap.xml` that
   advertises 520 other URLs — a week after #6 was closed for serving crawlers blank documents.

**How it was verified** — Task re-registered and **run on demand**: both stages completed and
wrote `ingest_log` rows — `daily` 416 companies / 9,384 rows / 236.8s, then `derive` 15,909
companies / 289,153 rows / 16.1s, both `ok`, with `derived_at` correctly newer than
`data_version`. On dev: Boeing keeps "96% of its $165.87B balance sheet is funded by
liabilities" and loses the lender clause; JPMorgan keeps both. `sitemap.xml` serves 7
`/sec-analysis` URLs; the header link renders. Tests **26 passed** (was 23). `smoke.sh` 20/20
against dev.

**Files** — `scripts/register_sec_task.ps1`, `pipeline/sec_derive.py`,
`pipeline/sec_explain.py` + `dashboard/sec_explain.py`, `dashboard/routes/sec_analysis.py`,
`dashboard/routes/pages.py`, `dashboard/templates/index.html`, `tests/test_sec_explain.py`.

**Notes**
- Derive is now called by **absolute path**, matching every other wrapper here. `-m` is the
  odd one out and should stay that way; `sec_derive.py` puts the repo root on `sys.path` itself.
- The redirect wraps **both** stages in parentheses so a failure occurring before logging is
  configured still lands in `data/logs/sec_task.log`. That is the only reason this class of bug
  would be visible next time.
- The lender clause now keys on a `leveraged_by_design` flag on the bank and insurer specs in
  `routes/sec_analysis.py`, not on the label string — renaming a label should not silently
  disable a sentence.
- Added `test_sec_explain_copies_have_not_diverged`: the two `sec_explain.py` files are
  duplicates, tests import the pipeline copy and prod serves the dashboard one. The guard is a
  stopgap; deduplicating them is its own issue.
- **`sync_dev.ps1` syncs the git ref, not the working tree.** Uncommitted edits do not reach
  dev — scp them across or commit first. Cost a confused minute here; worth knowing.
- **`scripts/restart_dash.ps1` did not exist.** It had been renamed to
  `~\restart_dash.ps1.bak_20260802` and never replaced, so the restart path the gdelt-ops skill
  documents was dead. Rewritten on the `restart_dev.ps1` pattern: it stops the
  `GDELT-Dashboard` task and whatever holds :8015, and nothing else. The old one killed **every**
  `python.exe` on the box — dev, ingest, embedder and Ollama along with prod — which is why the
  skill carried a warning never to aim it at dev. Verified: dev's pid was unchanged across a
  prod restart.
- SEC returns **403**, not 404, for a daily index on a day it published none (weekends).
  `ciks_that_filed` already treats any fetch failure as empty, so `--days-back 3` covers it.
- Not addressed: the derive stage rewrites `derived` wholesale while the site serves reads from
  the same SQLite file. Nothing observed, but it is a daily write burst against a live reader.

---

## 2026-08-02 — Financials page: stop misleading, adapt to the business, add light theme

**What** — Charts no longer mix period lengths; search ranks listed parents above
subsidiaries; the metric set adapts to the kind of filer; ROE/ROA added; a theme toggle now
appears on every page; balance sheet shown as proportions.

**Why** — Reviewing the live JPMorgan page found three things that actively mislead, which
matters more than polish on a page whose purpose is understanding:

1. **Metrics banks never report led the page.** For SIC 6021 (4,226 periods) gross profit
   is tagged **0.2%** of the time and operating income **3.2%**, against net income
   **99.4%** and equity **98.0%**. The most prominent section was three empty headings with
   a paragraph of definition each.
2. **Charts mixed annual and quarterly bars on one axis** — a full year at 4x the height of
   its neighbours reads as a spectacular quarter. On JPM the revenue chart showed *only*
   annual bars while its caption described "the quarters beside them".
3. **Search sent users to a financing subsidiary.** Both JPMorgan CIKs hold 24 periods, and
   the tiebreak was `max(revenue)` — NULL for banks — so ranking collapsed.

**How it was fixed**
- `_bar_chart` picks quarters *or* annual, never both, and labels which basis it plotted.
- Search ranks **listed → size (revenue or assets/10) → …**; `jp morgan`, `jpmorgan`, `JPM`,
  `wells fargo` and `citigroup` all now reach the listed parent.
- Filer class from SIC picks the metric set. Banks lead with net income, EPS, **ROE/ROA**
  (97.4% / 93.3% coverage), assets and equity — six filled rows where there were three
  dashes — plus a framing sentence explaining *why* a bank has no revenue line.
- New observation rules that work without a revenue line: return on equity, leverage, and
  net-income growth. JPM went from one sentence to three.

**How it was verified** — Prod: JPM, Apple, Intel, Prologis each get the right class and
metric set; charts report a single basis; light theme resolves (`bg rgb(255,255,248)`,
`--pos #1f7a68`). `test_sec_explain.py` 13/13. Dashboard checked for regression at runtime:
exactly **one** toggle, header button still `position: static`, feed still renders 50 rows.

**Files** — `dashboard/sec_search.py`, `dashboard/routes/sec_analysis.py`,
`dashboard/sec_explain.py` + `pipeline/sec_explain.py`, `pipeline/sec_derive.py`,
`pipeline/sec_schema.py`, `dashboard/templates/sec_analysis.html`,
`dashboard/templates/base.html`, `dashboard/static/css/sec.css`, `static/css/base.css`.

**Notes**
- **Caught a self-inflicted regression before it shipped.** The global toggle was first
  written as `.theme-toggle` — the class the dashboard header already uses and
  `dashboard.css` already styles. `position: fixed` in `base.css` would have yanked the
  dashboard's own button into the corner. Renamed `.page-theme-toggle`, and the script
  removes itself when `#themeBtn` is present so no page shows two.
- ROE for a quarter is the **quarter's** return. Deliberately not annualised; the sentence
  says so, because multiplying by four would overstate it.
- `derived` needed an ALTER migration for the new columns — `CREATE TABLE IF NOT EXISTS`
  does not add columns to an existing table (same trap as `companies` earlier today).
- The "filer does not tag revenue" observation is suppressed once the framing box says the
  same thing; two consecutive paragraphs making one point reads as padding.
- Colour tokens (`--pos`, `--neg`, `--ni-bar`) now differ per theme; the originals were
  picked against dark only and were muddy on white.

---

## 2026-08-02 — Financials page: widescreen, and it explains the metrics

**What** — `/sec-analysis` gets its own stylesheet (`static/css/sec.css`), a two-column
widescreen layout, a plain-language definition under every metric, and a "How to read
this" glossary.

**Why** — The page was inheriting `about.css`, which sets `body { max-width: 640px }`.
That is right for prose and wrong for financial data: six numeric columns of history were
scrolling sideways on a desktop monitor. And the figures assumed the reader already knew
what "operating margin" or "percentage points" meant, which defeats the point of a page
whose job is to make numbers understandable.

**How it was verified** — Prod renders 10 metric definitions, 6 glossary entries, 3 SVG
charts and the two-column grid for GOOGL, INTC and `jp morgan` alike. Visual check at
1568px: definitions sit under each figure, annual bars read as distinct from quarters,
margin trend legible. Balance-sheet arithmetic checks out on screen — Alphabet's
$281.50B liabilities + $640.48B equity = $921.98B assets.

**Files** — `dashboard/static/css/sec.css` (new), `dashboard/templates/sec_analysis.html`.

**Notes**
- Layout collapses to one column under 900px, and the glossary from two columns to one.
- The definitions are always visible rather than hidden behind hover: a tooltip is
  useless on touch and invisible to anyone skimming.
- Left behind: the `.sec-*` rules appended to `about.css` earlier today are now dead,
  since this page no longer loads that sheet. Harmless but worth deleting; not removed
  now because `about.css` still carries the live note-form styles and this was not the
  moment to risk them.
- `smoke.sh` 19/20 — the `gal language=en` failure is ingest lag again (`hours=1` returns
  0 with no filters at all; latest data 49m old, ingest is hourly), not a regression.

---

## 2026-08-02 — /sec-analysis explains the numbers instead of listing them

**What** — The financials page now says what the figures mean, shows their shape, and
finds the company you meant. New `pipeline/sec_derive.py` (growth, margins, streaks,
composition, sector percentiles), `pipeline/sec_explain.py` (deterministic observations),
`dashboard/sec_search.py` (ranked search cascade), inline-SVG charts, and SIC/multi-class
tickers from SEC's bulk submissions archive.

**Why** — The page was a correct table, and a correct table is still just numbers. It
showed GOOGL Q2 net income of $112.19B and said nothing about the fact that most of it
did not come from operating the business. It also required knowing the exact ticker.

**Explanations are computed, never generated.** No LLM anywhere in this feature: zero
cost, zero latency, and a page that exists to be correct cannot hallucinate a figure.
The trade is plainer prose.

**How it was verified**
- **13 tests** in `tests/test_sec_explain.py`, including a guard that no observation may
  state a number absent from the inputs — mutation-checked by inserting a fabricated
  `$4.44B`, which it caught. `tests/test_sec_normalize.py` stays 10/10; `smoke.sh` 20/20.
- Search resolves all of: `AAPL`, `goog`→Alphabet (multi-class), `apple`→Apple Inc. (not
  Applied Materials — size-ranked), `exxon`→XOM, `microsft`→MSFT (fuzzy),
  `jp morgan`→JPM (punctuation-squashed), `berkshire`→BRK-B.
- Charts render **server-side**: 3 `<svg>`, 20 bars and a polyline present in raw HTML
  with JS disabled.
- Backfill: 17,934 companies with SIC, 10,065 tickers, 289,153 derived rows, 14,201
  sector buckets.

**Files** — new `pipeline/sec_derive.py`, `pipeline/sec_explain.py`,
`dashboard/sec_search.py`, `tests/test_sec_explain.py`; modified `pipeline/sec_ingest.py`
(`--submissions`), `pipeline/sec_schema.py`, `dashboard/routes/sec_analysis.py`,
`dashboard/templates/sec_analysis.html`, `dashboard/static/css/about.css`,
`scripts/register_sec_task.ps1`.

**Notes**
- **Two bugs caught in review before shipping.** The composition sentence originally said
  `$71.42B came from outside normal operations`; that figure is net income minus operating
  income, which nets non-operating income *against tax*, so it now says "net of tax".
  And Intel's **$11.03B net loss was being suppressed** — the loss and composition rules
  shared a `kind`, and the dedup dropped the lower-scoring one. A net loss now has its own
  kind and always leads.
- The submissions archive holds **979,405 entities** — overwhelmingly individuals filing
  Forms 3/4/5. Ingesting them all buried real companies in search, so the pipeline now
  prunes any filer with neither financials nor a ticker (961,471 removed, 17,934 kept).
- `sec_derive` is chained after `sec_ingest` in the daily task; a refresh that skipped it
  would show new numbers with stale context.
- **News pairing is deferred, not abandoned** — it is the actual differentiator. Two
  blockers, both recorded in `routes/sec_analysis.py`: `_api_articles_inner` reads
  `g._req_phases` and raises under a synthetic request context, and the feed's rolling
  60-day window means only *recent* coverage can ever be shown, never the filing period.
- **`?org=` is broken** and needs its own issue: `source=gkg` alone returns 80 results,
  `source=gkg&org=Alphabet` returns 1,046,175 — a filter that increases the result count.

---

## 2026-08-02 — SEC financials: correct the numbers, then pre-collect them

**What** — Rewrote SEC XBRL extraction and turned `/sec-analysis` from a live per-request
API call into a locally-collected store. New `pipeline/sec_normalize.py`,
`sec_schema.py`, `sec_ingest.py`; `dashboard/routes/sec_analysis.py` now reads
`data/sec.db` directly.

**Why** — The page went live earlier today publishing **wrong financials**. For GOOGL:
blank Revenue, a Q2 net income of $140.23B (larger than all of FY2025's $132.17B), and
142 million shares against ~12.2 billion actual. Three distinct bugs, all confirmed
against real filings rather than inferred:

1. **Concepts were resolved once, globally.** Alphabet has 87
   `RevenueFromContractWithCustomerExcludingAssessedTax` entries but none ending
   2026-06-30 — recent periods use `Revenues`. The resolver locked onto the stale tag
   and returned `None`. Now every concept in a chain contributes and the earliest one
   with a fact *for that period* wins.
2. **Fact duration was never read.** A 10-Q carries both spans under the same end date
   and `fp`: `Revenues` 180d = $229.69B (H1) and 90d = $119.80B (Q2). The old code
   parsed `end` only, so the pick was arbitrary. Duration is now first-class.
3. **De-cumulation was applied to balance-sheet facts.** `12,230,000,000 −
   12,088,000,000 = 142,000,000` — that is where the share count came from. Instants
   (`start is None`) are never de-cumulated.
4. Latent: removed `LiabilitiesAndStockholdersEquity` from the `total_liabilities`
   chain. It is liabilities *plus equity*, i.e. total assets.

**How it was verified** — 10 tests in `tests/test_sec_normalize.py`, offline against
trimmed fixtures (60 KB / 73 KB, verified to reproduce the full multi-MB files).
**Mutation-tested**: each original bug was reintroduced and confirmed to fail 2–3 tests —
tests that pass without being able to fail prove nothing. Invariants (quarter never
exceeds its own fiscal year, `eps × shares ≈ net income`, instants non-negative) catch
the class rather than the three instances. MSFT included as a non-calendar-fiscal-year
filer so the logic is not fitted to Alphabet.

Backfill: **15,909 companies, 289,153 periods, 50 MB, 5m52s**. Spot-checked AAPL (Sept
year-end → Q3), NVDA (Jan year-end → Q1 FY2027), MSFT (June year-end → FY), AMZN, TSLA.
Live on prod: GOOGL now reads **$119.80B / $112.19B / 12,230,000,000**.

**Files** — `pipeline/sec_normalize.py`, `pipeline/sec_schema.py`,
`pipeline/sec_ingest.py`, `scripts/register_sec_task.ps1`,
`tests/test_sec_normalize.py` + `tests/fixtures/`, `dashboard/routes/sec_analysis.py`,
`dashboard/templates/sec_analysis.html`, `dashboard/static/css/about.css`.

**Notes**
- **Freshness without polling:** financial facts change only when a company files, and
  SEC publishes who filed. Backfill is one 1.4 GB `companyfacts.zip`; the daily job reads
  the ~1.1 MB filing index and refetches only the ~180 CIKs that filed a 10-K/10-Q
  (~90s). `GDELT-SecIngest` runs 06:40 daily with `--days-back 3` so a weekend or a
  missed run self-heals.
- Ingest writes `ingest_log`; the daily `gdelt-watch` alerts if no successful run in 48h.
  Every silent-failure incident here has come from a job stopping unnoticed.
- **Known data-quality caveats, not yet resolved:** ~10% of tickered rows show
  liabilities > assets (plausible for negative-equity filers, but unverified), 0.6% show
  a quarter exceeding its fiscal year, and revenue coverage is 73% (banks and REITs do
  not tag `Revenues`). Large caps spot-check clean; the long tail is weaker.
  `shares = 100` for EIDP/Smurfit/NSTAR is **correct** — wholly-owned subsidiaries.
- Ticker lookup falls back to a name match: SEC maps `XOM` to a holding-company CIK
  distinct from "Exxon Mobil Corporation", so ticker-only lookup missed the filer people
  mean.
- `~/projects/sec-analyzer` and its FastAPI are no longer in the request path.

---

## 2026-08-02 — Fix empty SSR on curated view pages (#6)

**What** — `warm_feed.py`'s "already warmed" marker now keys on the dashboard's process
identity as well as the data version. New DB-free endpoint `/api/warmstate` reports
`{boot, entries}`; `articles._BOOT_ID` identifies the process that owns the feed cache.

**Why** — `_ssr_feed` serves the server-rendered first paint out of `articles._feed_cache`,
which is an **in-process dict**. `warm_feed.py` skipped warming all 16 curated pills
whenever `data_version` was unchanged — an assumption that only holds if the cache
outlives the process. It doesn't. Every dashboard restart emptied the cache while the
marker still read "warmed", so all 16 pills stayed cold until the next ingest bumped the
version, and their SSR first paint was **empty HTML**.

That is not cosmetic: `sitemap.xml` advertises 520 URLs including these view pages, and
Cloudflare shows BingBot and GoogleBot actively crawling them. Crawlers were being served
blank documents from a large fraction of the site — the exact problem #6 was opened to
fix, still live on views after being fixed for `/`. Measured before the fix, on prod:
`/` and `?view=ai-general` had 50 articles in raw HTML; `?view=geopolitics-conflict` and
`?view=public-health` had **0**.

**How it was verified** — On prod, straight after a restart: `/api/warmstate` reported
`entries: 0` and both views served 0 articles. Run 1 of `warm_feed.py` warmed the pills;
run 2 printed **"pills: data + process unchanged — skipping"**, confirming the guard still
suppresses redundant work; cache settled at **18 entries** (2 global + 16 pills). View
pages then served 50 / 50 / 50 articles. `tests/test_ssr.py` against prod went from
**10 passed / 1 failed to 11 passed / 0 failed**.

**Files** — `dashboard/articles.py`, `dashboard/routes/api_feed.py`,
`pipeline/warm_feed.py`.

**Notes**
- `/api/warmstate` deliberately touches no database. `/api/stats` returns 503 while
  DuckDB is busy, and a warm loop that cannot distinguish "cache is cold" from "stats is
  busy" is worse than no probe.
- Fixing this in `restart_dash.ps1` (deleting the marker) was rejected: it would only
  cover restarts that go through that script, not crashes, reboots or OOM kills.
- Re-warming all 16 pills on every 2-minute cycle was also rejected — the original author
  guarded it deliberately, and the guard is right, it was just keyed on the wrong thing.
- Low counts on some pills (`va-news` 1, `medical-devices` 25) are genuine 24h article
  volumes, not cache misses. `test_view_raw_html_has_articles` samples
  `geopolitics-conflict`, which is well populated.

---

## 2026-08-02 — Documentation facts injected from code; /about and /methodology rewritten

**What** — `pages.py::_doc_facts()` gathers `BRIEFING_MODEL`, `BRIEFING_EVENT_LIMIT`,
`fresh_s()`, the `importance.py` weights and the live `VIEWS` registry, and injects them
into `/about` and `/methodology`. Both pages now render those numbers from the source of
truth. "What it does" was rewritten against the live pill registry, and `/methodology`
gained four explanatory sections aimed at a technical reader.

**Why** — Every concrete claim on those pages was hand-copied prose duplicating a
constant in code, and **six were found wrong in a single day**: "GLM-4.7 on Cerebras",
"Gemini 2.5 Flash via OpenRouter", "top 50 events", "cached for 45 minutes", "cached for
60 minutes", and "a few built-in monitoring views" when there were 16. Rewriting alone
would have reset the clock on the same failure. Two of the three views "What it does"
named by hand no longer existed under those names.

The new `/methodology` sections answer the questions a technical reader actually has and
the terse spec did not: why raw article counts mislead (GDELT indexes syndication, not
events), what an "event" is and where the clustering is known to be wrong, why keyword
matching scored 11–25% precision and what judge-gating changed, and where briefings can
still be wrong despite being grounded. Substantive technical writing is also the kind of
content that earns links — relevant while GoogleBot is crawling ~10x less than BingBot.

**How it was verified** — On dev then prod, the injected values resolve to the real
config: "**16** curated topic feeds across **4** areas" with the group lists generated
from `VIEWS`, "top **12** events", weights **0.5 / 0.3 / 0.2**, freshness "**3** hours …
**24** hours", model `gpt-oss-120b`. `grep -c '{{'` returns **0** on both live pages, so
no template expression leaked. `/about`, `/methodology`, `/` all 200.

**Files** — `dashboard/routes/pages.py`, `dashboard/templates/about.html`,
`dashboard/templates/methodology.html`.

**Notes**
- Each lookup is wrapped in its own `try/except` with a literal fallback in the template
  (`{{ event_limit or 12 }}`), so an import failure degrades to the old behaviour rather
  than 500-ing a public page.
- Remaining hand-written numbers: 44,000 sources, 60-day retention, the 15-minute ingest
  cadence, and the 11–25% / 75–94% precision figures. The first three could be injected
  from `pipeline/config.py`; the precision figures are measurements from a point-in-time
  audit and should stay prose.
- The honest-limitations paragraphs are deliberate: a news-ranking tool's central
  credibility question is what it gets wrong, and the previous page never said.

---

## 2026-08-02 — About page: LinkedIn, visitor notes, AI-use disclosure

**What** — `/about` gains a LinkedIn link, a public "leave a note" box (`POST /api/note`
→ `visitor_notes` in `users.db`), and a one-line disclosure of AI assistance under
"Built by". New notes surface in the daily `gdelt-watch` run and Matrix-alert.

**Why** — Sidd wanted a way for readers to reach him, and to state plainly how the
project was built. Two stale claims were found on the page while editing and fixed in
the same pass: the prose said briefings run on *"GLM-4.7 on Cerebras"* and the tech-stack
list said *"Gemini 2.5 Flash via OpenRouter"* — both wrong, and OpenRouter is not in the
path at all. Same rot as `/methodology` had.

**How it was verified** — Against dev then prod: rate limit returns **429 after 3
submits/hour**; a filled honeypot returns `ok:true` to the bot but **stores nothing**
(confirmed absent from both databases); an empty note is rejected 400. A real note
posted to prod appeared in `visitor_notes` and the watch reported
`ALERT 1 new visitor note(s)`. The setup test row was then deleted so it would not fire
a false alert. `/about` 200, LinkedIn present, AI line present, and grep confirms zero
occurrences of GLM-4.7 / Gemini / OpenRouter remain.

**Files** — `dashboard/routes/api_feed.py`, `dashboard/templates/about.html`,
`dashboard/static/css/about.css` (`?v=2`), plus `gdelt_demand_report.py` /
`gdelt_watch.py` on the ops boxes.

**Notes**
- The IP is stored only as a **daily-salted hash** — enough to rate-limit, not enough to
  identify anyone, and it cannot link a visitor across days.
- Notes are never rendered back into HTML anywhere; if that ever changes, they must be
  escaped, since the content is attacker-controlled.
- A Buy Me a Coffee button was requested but deferred — Sidd will supply the URL.
- The honeypot is positioned off-screen rather than `display:none`, which some bots skip.
- This was the first deploy to use `deploy_guard.ps1 claim`, and it worked.

---

## 2026-08-02 — Deploy lock for the shared production tree

**What** — `scripts/deploy_guard.ps1` (`status` / `claim` / `release`), plus a check at
the top of `restart_dash.ps1` that shouts when another agent holds the lock or when the
tree has uncommitted files. Documented as required in CLAUDE.md.

**Why** — Several agents (claude-code, OpenCode/DeepSeek) deploy into this one working
tree by `scp` with no coordination. Earlier today two of them overwrote each other ten
minutes apart: the second reverted a completed renderer fix and left `routes/pages.py`
importing a `briefing._normalize_text` that no longer existed, so gdeltmonitor.com
returned **500** until it was restored. Nothing was permanently lost only because the
work had already been committed to a branch. The changelog discipline added earlier
records history after the fact; it does nothing to prevent the collision itself.

**How it was verified** — Simulated the exact scenario: agent A claims, agent B's claim
is **refused with exit 1** naming the holder and the reason, `restart_dash.ps1` surfaces
`LOCK ACTIVE owner=... reason=...`, a release by the wrong owner is refused, and a
release by the rightful owner succeeds. `status` against the live tree correctly reported
the branch, HEAD and the 3 uncommitted files.

**Files** — `scripts/deploy_guard.ps1` (new), `%USERPROFILE%\restart_dash.ps1`
(outside the repo; backed up to `restart_dash.ps1.bak_20260802`), `CLAUDE.md`.

**Notes**
- **The lock is advisory.** `scp` cannot be intercepted, so an agent that ignores the
  guard still overwrites whatever it likes. This makes collisions loud, not impossible.
  Committing before deploying remains the only thing that makes them recoverable.
- `restart_dash.ps1` warns but never blocks — refusing to restart during an incident
  would be worse than the collision being warned about.
- It also now reminds you that it killed the :8016 dev instance, which is true of every
  run and has bitten repeatedly.

---

## 2026-08-02 — Prewarm respects freshness (`prewarm=1`)

**What** — New `prewarm=1` request mode. It tags history as `prewarm` and suppresses the
thread update exactly like `refresh=1`, but regenerates **only when the cache is stale for
that window**. `prewarm_briefings.py` now uses it. `refresh=1` keeps its old force-regenerate
behaviour for manual and debugging use.

**Why** — The window-aware freshness added earlier the same day only governed *visits*.
`refresh=1` sets `needs_regen = True` unconditionally, so the scheduled job rewrote all 13
combos on every run regardless of age — a 30-day briefing (fresh for 24h) would have been
regenerated five times a day for content that had barely moved. Roughly 40% of prewarm spend,
and it meant the freshness work applied only to the cheaper half of the traffic.

**How it was verified** — On dev: `prewarm=1` against a fresh combo returned `cached: True`
with no regeneration, while `refresh=1` against the same combo regenerated (`cached: False`).
A full prewarm run reported **"still-fresh, no LLM call: 4/6"**. History rows from both modes
tag `trigger='prewarm'`, and `_all:720`'s `briefing_threads` row stayed at 17:02:22 across two
prewarm generations (17:56, 18:05), confirming thread updates stay suppressed. Prod after
deploy: `/`, `/api/stats`, `/?view=ai_sector` all 200, and `prewarm=1` on a fresh combo
returned `cached: True`.

**Files** — `dashboard/routes/api_briefing.py`, `pipeline/prewarm_briefings.py`.

**Notes**
- `warm()` now returns whether it skipped, and a run prints `still-fresh, no LLM call: N/M`
  — that line is the cheapest way to see what a schedule actually costs.
- The schedule (`GDELT-BriefingPrewarm`) is **still disabled**. It is now self-limiting, so
  enabling it at 5×/day can no longer over-fire.
- **The demand list is currently seeded partly with agent test traffic.** Of eight `visit`
  rows on 2026-08-02, ~5 were generated by this session and a concurrent one — `_all:168h`
  is in the warm list almost certainly only because of a `curl`. It self-corrects as real
  reads accumulate; worth re-checking `demand_combos()` after a week of ordinary use.

---

## 2026-08-02 — Cut briefing LLM spend ~30x

**What** — Five changes to how briefings are generated: model back to
`gpt-oss-120b`; thread updates skipped on prewarm generations; prewarm made
demand-driven instead of a 17×6 cross-product; freshness scaled to the window being
summarized; event list deduped and cut from 20 to 12.

**Why** — Briefings were 89% of all LLM spend across the fleet ($20.80 of $23.45 over
14 days), and a plan to pre-warm every combo 5×/day would have taken it to ~$130/month.
Each change targets a measured cause:

1. **`cerebras-fast` was believed free — it isn't.** Observed blended rate ~$1.90/1M
   made it 8× costlier per briefing than the `gpt-oss-120b` it had replaced that
   morning, and the largest single line item in the fleet. `pill_eval.py:31` already
   records this exact conclusion for the pill judge, which was migrated off Cerebras
   for the same reason and validated with an agreement eval.
2. **Thread updates fired on every generation.** Measured in the GDELT Langfuse
   project over 14 days: 1,749 `gdelt-briefing` calls, 1,638 `gdelt-thread-update` —
   0.94 per briefing, at 1,179 in / 649 out each. That is 0.84× the cost of the
   briefing itself, and thread continuity is only ever read by a human opening the
   panel. Prewarm now skips it.
3. **Prewarm warmed 102 combos for ~9 daily reads.** `briefing_history` shows only
   **13 of 102 combos ever opened**, 7 of 17 views, 3 of 6 windows, with `3h`+`24h`
   at 98.3% and the top 4 combos at 78%. Prewarm now selects from `trigger='visit'`
   history, so it warms what is read and stops warming what isn't. Cold combos
   generate on demand the rare time someone opens one, and are warmed thereafter.
4. **Flat 1h freshness would have defeated a 4-hourly prewarm** — for three of every
   four hours a visit regenerated anyway, paying for prewarm *and* on-demand.
   `fresh_s(hours)` now scales 3h→3h … 720h→24h.
5. **~3 duplicate titles per prompt**, from clustering leaving near-identical
   headlines in the ranked list — wasted tokens and pushed the model to write the
   same bullet twice.

**How it was verified** — On dev (:8016) with a real forced generation: prompt
**2,398 → 1,601 tokens**, events 20 → 12, **duplicate titles 3 → 0**. `fresh_s`
returns 3/4/6/12/24/24h across the six windows. `demand_combos()` against production
history selects **13 combos, not 102**. Thread-update guard confirmed by timestamp: a
prewarm briefing generated 17:56:08 left `_all:720`'s `briefing_threads` row at
17:02:22 — no update fired. Prod after deploy: `/`, `/api/stats`, `/?view=ai_sector`,
`/methodology` all 200; `tests/smoke.sh` 19/20 (the `gal language=en` failure is
ingest lag — the 1h window returns 0 with no filters at all).

**Files** — `dashboard/briefing.py`, `dashboard/routes/api_briefing.py`,
`pipeline/prewarm_briefings.py`, `dashboard/templates/methodology.html`.

**Notes**
- Projected ~**$1.40/month** for briefings (13 combos × 5 prewarms + ~9 visits/day),
  against ~$132/month for the 102-combo × 5 plan on Cerebras with threads everywhere.
  This is a projection from measured token counts and configured rates — **the real
  number should be checked against `spend_lib` in a few days.**
- Running briefings on gpu-host's local GPU was considered and rejected: ~$0.22/mo
  of electricity vs ~$1.40 cloud, for a saving of about a dollar a month, in exchange
  for coupling briefings to the GPU that already runs Frigate and the embedding model
  (which silently died for 11 days in July), plus citation quality risk on a small model.
- Cached briefings written before this change keep their 20 sources until they age out.
- Cerebras dollar figures are LiteLLM's modeled cost — that entry has no explicit price
  in the gateway config, so it falls back to the built-in map. Token counts are exact;
  the dollars are worth sanity-checking against Cerebras's own billing.

---

## 2026-08-02 — Serve-cached-then-regenerate briefings; all 17 views pre-warmed

**What** — Model switched to `cerebras-fast`; `BRIEFING_TTL_S` renamed to
`BRIEFING_FRESH_S` (it gates background regeneration, not eviction). `/api/briefing`
rewritten to always serve cached content immediately and then, if that cache is stale,
stream a freshly generated briefing on the same connection, with a concurrency guard so
two visitors can't trigger duplicate generations for one key. `prewarm_briefings.py`
expanded from the global view to all 17 pills, still version-guarded.

**Why** — Briefings were slow to first paint on a cache miss, and a stale cache showed
nothing while regenerating. Serving the stale copy first makes the panel useful instantly.

**How it was verified** — Author reported homepage, API, pill briefing and SSE stream all
200. Note that this was status-code verification only; it did not exercise the two-phase
stream's rendering, and two defects survived it (see the entry below).

**Files** — `dashboard/briefing.py`, `dashboard/routes/api_briefing.py`,
`pipeline/prewarm_briefings.py`, `dashboard/static/js/markdown.js`.

**Notes**
- Authored by a separate agent session (OpenCode/DeepSeek) working the same tree
  concurrently; summary supplied by Sidd and used as the basis for this entry.
- **Still pending, deliberately not done:** `GDELT-BriefingPrewarm` is still DISABLED in
  Task Scheduler. Enabling it for all 17 views is a cost decision, not a code one — see
  the open question at the bottom of this entry's follow-up in the next entry.

## 2026-08-02 — Reconcile the concurrent briefing deploys

**What** — Re-applied the markdown renderer rewrite on top of the concurrent session's
backend changes, and fixed two defects that its deploy introduced.

**Why** — Two agents deployed to the same production tree within ten minutes. The second
`scp` of `markdown.js` and `briefing.py` reverted the renderer to the old version, and for
a window left `pages.py` importing a `_normalize_text` that no longer existed — the
homepage returned **500** until `_normalize_text` was restored. Beyond that:

1. **Duplicated briefings.** The new flow emits the full cached briefing
   (`done:false`) and then streams a fresh one on the same connection, but the client did
   `fullText += data.text` with no reset — so a stale briefing rendered *twice*, cached
   copy with the regenerated one appended. The server re-sends `sources` to open phase
   two; the client now treats that as "what follows replaces what I have".
2. **Encoding damage.** `markdown.js` came back with the `•` in the list-marker character
   class mangled to replacement characters, and `·` changed to `×` in the source-count
   separator. The renderer now spells those as `•` etc. escapes so the file is
   pure ASCII and cannot be corrupted by an editor round-trip again.

**How it was verified** — Replayed the exact SSE event sequence `api_briefing.py` emits
for a stale cache: **2 briefings rendered before the fix, 1 after**, and the one shown is
the regenerated text. Re-ran the streaming scan (0 of 1969 and 0 of 1662 frames leak raw
syntax) and the SSR-vs-client diff (byte-identical). Prod: `/`, `/api/stats`,
`/methodology`, `/?view=ai_sector`, `/?hours=24` all 200, renderer confirmed live, visual
check in dark mode.

**Files** — `dashboard/static/js/markdown.js` (merge), `dashboard/templates/index.html`
(`?v=20`), `dashboard/static/sw.js` (`gdelt-shell-v20`).

**Notes**
- Asset version went to v20 because `?v=19` was served with two *different* contents
  during the collision, so some clients hold a bad copy under that key.
- Kept from the other session: the `data.meta` / `refreshed` / `cached` meta label and the
  `\\'` escaping fix in the FDA row. Reverted: the `×` separator (restored `·`).
- Commit `85f94c7` describes those edits as drift "whose rationale was not recorded". That
  was written before it was known they were live, in-flight work from an active session —
  the characterization is unfair and the entry above supplies the missing rationale.
- **The real lesson is not in the code.** Two agents `scp`-ing into one working tree with
  no lock is what caused both the outage and the lost work. A deploy lock is proposed but
  not built.

## 2026-08-02 — Briefing markdown renderer rewrite

**What** — Replaced the AI briefing's markdown rendering. `renderMd` in
`static/js/markdown.js` is now a block parser emitting bare semantic tags, fed by a
`normalizeBriefingText` pass and a streaming-aware `trimOpenMarkup`. The server-side
first paint (`routes/pages.py::_briefing_html`) was rewritten to produce byte-identical
HTML to the client, and the same normalization now runs at cache-write time in
`briefing.py::_normalize_text`.

**Why** — Sidd reported the briefing "does not look right, and it is not consistent —
when it loads I see the asterisks, then it updates, and sometimes it's normal and other
times it isn't." Four independent causes, all real:

1. **Two renderers disagreed.** `_briefing_html` (SSR, first paint) ran `html.escape()`
   with no inline markdown at all, so the first thing on screen showed literal `**bold**`
   and unlinked `[3]`; `markdown.js` then re-rendered it correctly a beat later. This was
   the "asterisks first, then it updates."
2. **The model cites two different ways.** Observed live: the 24h briefing emitted `[3]`,
   the 3h and 7d briefings emitted `【3】` (fullwidth CJK brackets). `linkifyCitations`
   only matched `[N]`, so `【3】` fell through as raw text in a CJK fallback font — which
   is where the wide gap before the sentence period came from. Same run-to-run variance
   produced U+202F narrow spaces ("Charli XCX") and U+2011 non-breaking hyphens.
3. **Double bullet markers.** `renderMd` inline-styled its `<ul>` with `list-style:disc`,
   and an inline style beats the stylesheet's `.briefing-body ul { list-style: none }` —
   so every bullet drew a disc *and* the orange `▸` from `li::before`.
4. **Raw `**` while streaming.** `renderMd` ran on partial text on every SSE chunk, so a
   half-arrived `**at least nine` painted literal asterisks until its closer landed.

**How it was verified** — Against two real cached briefings (3h and 7d/24h) pulled from
the live API:
- Simulated the SSE stream character by character and counted frames where raw markdown
  syntax was visible to the reader: **1636 of 1969 frames before, 0 after** (and 0 of 1662
  on the second briefing). Measured both in Node and in the live page.
- Diffed the Python SSR output against the JS output for both briefings: **byte-identical**,
  so there is no reflow after hydration.
- Visual check on dev (:8016) and on prod in dark and light themes.
- `tests/smoke.sh` 19/20 — the one failure (`gal language=en`) is ingest lag, not this
  change: the 1h window returns 0 with no filters at all, latest GDELT data was 56m old.

**Files** — `dashboard/static/js/markdown.js`, `dashboard/routes/pages.py`,
`dashboard/briefing.py`, `dashboard/static/css/dashboard.css`,
`dashboard/templates/index.html` (asset `?v=19`), `dashboard/static/sw.js`
(`gdelt-shell-v19`), `dashboard/templates/methodology.html`.

**Notes**
- The normalization is deliberately duplicated in Python and JS rather than done in only
  one place. It has to run in both: streamed chunks never pass through
  `_normalize_briefing` (that only runs at cache-write), and cached replays never pass
  through the stream path. The two are marked as mirrors of each other in comments —
  **if you change one, change the other.**
- `trimOpenMarkup` runs two passes because a closing `**` arrives one character at a time;
  removing the unmatched opener on the frame where only the first `*` has landed leaves a
  stray `*` behind. Nine frames leaked before the second pass was added.
- Also corrected two stale claims on the public `/methodology` page found while checking
  it: it said briefings go to "GLM-4.7 on Cerebras" (actually `gpt-oss-120b`) and were
  "cached for 45 minutes" (actually 60, `BRIEFING_TTL_S = 3600`).
- Not changed: briefing *wording* or prompt. This is presentation only.
