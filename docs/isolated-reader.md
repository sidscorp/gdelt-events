# Isolated reader: local rehearsal, not a production runbook

Run `python scripts/reader_rehearsal.py --rows 1000000` with the project
environment. It creates a temporary pipeline database, exercises Flask directly,
publishes twice, then runs a fresh dashboard process with an empty reader store
while a separate process holds an uncommitted write. No HTTP, external models,
production data, or task registration is required.

The comparison checks event source links and descriptions, ordered article URLs,
titles, cluster IDs and totals, facets, stats (except relative time) and FDA
events. The isolated homepage must render articles on its first request. Times
measure Flask including template rendering, not network or browser performance.
Data is synthetic, with 32 events, one tagged topic and repeated article text.
These are keyword searches, not FAISS. No paid generation is exercised.

## Publication contract

For an offline copy with all nine tables present:

```sh
python -m pipeline.reader_publication --source "$COPY" --root "$PUBLICATION"
python -m pipeline.reader_publication --source "$COPY" --root "$PUBLICATION" --dirty-day 20261230
```

The first form is a full build. The second reuses unchanged daily `gal`,
`gal_recent`, and `gkg` files (preserving `NULL` `V1DATE` rows in `gkg` bucket
`00000000`). **List every affected UTC crawl day**, not publication day,
for same-count corrections. Without a reliable change ledger, use full builds
or `--incremental` on small datasets (avoid `--incremental` on the 45M-row
production `gal` table). The six remaining `WHOLE` tables refresh in full.
Readers use absolute local paths. Do not move a catalog to another directory.

Only one publisher runs. It yields between copies if a writer announces itself.
The source is closed before building indexes, computing facets and validating.
Only `current.json` changes in place via atomic replacement. Old connections
remain on their previous generation. Failed builds leave the pointer intact.
Never steal `publish.lock`; check the owner and incomplete files after a crash.
Keep the previous pointer and its files together for rollback. No automatic
garbage collection yet: use a bounded number of rehearsal builds only.

`GDELT_READER_ROOT` selects the published database for `get_db()`. Set a separate
`GDELT_DATA_DIR` for test SQLite stores and logs. A missing catalog will not
reopen the ingest database. The reader can still use labelled saved coverage.
An isolated server skips the pill backfill thread; it needs a separate owner
before cutover. Changing `GDELT_READER_ROOT` alone does not split generation.

## Separate processes

The optional `serve.py --public-reader` role refuses generation POSTs. The
separate `serve.py --briefing-worker` role accepts only Now, Daily and Radar
generation POSTs on loopback (default 8017), preserving worker authentication.
Both need the same published root and briefing SQLite store. Route scheduled
POSTs with `prewarm_briefings.py --generation-port 8017`. This is not a test
command: normal scheduling can invoke paid generation and social publishing.
Revert both role flags and the port override together to restore legacy routing.
No scheduling or worker registration is installed by this change.

## Before any promotion

- Benchmark a private Windows copy with realistic event and tag cardinalities,
  equal crawl timestamps, repeated URLs, source corrections and concurrent
  search, generation and ingestion. Measure source hold and time to publication,
  disk use, peak memory, reader latency and content parity separately.
- Add retention that protects active generations, a durable dirty-day ledger,
  stale-publication alerts and a validated previous-generation rollback.
  Check that old source data cannot be repeatedly republished as fresh.
- Measure the full auxiliary-table rebuild and historical hashing cost. Bound
  or partition those inputs before attempting a 15-minute schedule. Validate
  the full copy at first boot without delaying the live writer.
- Exercise discovery, RSS, all curated views, personal tags, semantic search,
  SEC and cached briefings. The SQLite/FAISS artifacts do not participate in
  the catalog swap. Event enrichment and ranking still run at request time.
- Test a blocked generation alongside live HTTP reads. Ensure custom pills
  still update off the reader, scheduled work is single-owner, and logging
  is safe across processes. Keep the live service unchanged pending approval.
