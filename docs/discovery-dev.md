# Discovery search: development preview

A gated preview, off by default. Building an index is what opts a data directory into automatic
refresh, so build one in the production data directory only with explicit release approval.

## What it shows

From the All tab of the Topics panel, three or more characters search:

- **Articles** from the 72 hours ending at the newest indexed article, titles and summaries, all
  languages. Matching is on ordered word tokens (`GLP-1` also matches `GLP 1`). The query is never
  rewritten or expanded.
- **Company matches** from the entity registry: an exact ticker, company name or registry alias,
  or a name that differs only in punctuation (never a ticker). Each shows its registry date and has
  an explicit button to search that name.
- **Possible companies**, only when nothing matched exactly: up to three registry names starting
  with the whole query, for a query of four or more letters that GDELT uses as an organization in at
  least two documents.
- **Names** GDELT extracted, the FDA device registry, related topics and **Also mentioned**: names
  in matching reports from at least two outlets. A "person" whose name is, or begins with, a registry
  company name of four or more characters is kept and labelled **Unverified name**. So are names
  beginning with the leading words of a registry name, when GDELT uses those words for an
  organization in at least two documents. The label is set when the index is built, so it is the same
  for every query.

## Build and refresh

First build, by hand, which also opts the directory in:

    python scripts/build_discovery.py --data-dir <dev data dir>

After that:

- Ingest rebuilds it at the end of a cycle when the directory has an index and at least 90 seconds
  of the cycle remain (at most 180 seconds). A failure or deferral is logged, never fails ingest,
  and is retried next cycle.
- The dev snapshot rebuild runs the builder again after swapping in a new slice. Where the private
  registry also exists, it re-derives that first. If either step fails the script exits non-zero
  with the new slice in place; a failed derivation keeps the previous registry and still rebuilds
  the index, and a failed index build keeps the previous index.
- `--if-changed` skips the build when the database, entity registry and data version are unchanged.

Each build reads DuckDB read-only, copies the 72-hour window into temporary tables, writes a new
SQLite file and replaces the old one only when complete. Nothing is updated in place. On Windows the
replace is retried while a request holds the old file open, then given up until the next run.

**Two different times.** The panel's dates come from the reporting in the index, not from when it
was built. An index whose newest article is more than 90 minutes old is labelled a snapshot. A
successful build from stale data is still stale. The registry date on a company match is when the
registry was built.

## Company registry

Discovery can keep its own registry, `discovery-companies.duckdb`, derived from the same data
directory (`sec.db`, and the FDA firms and GKG organizations in `gdelt.duckdb`). The shared
`entities.duckdb` and its other readers are not touched. When the private file exists it is used
instead of the shared one.

It is opt-in. Nothing creates it automatically. In order:

1. Derive it by hand. This scans every GKG row and holds a read lock while it does (two threads and
   1500 MB at most), so run it when no ingest is due, and note how long it takes:

       python scripts/build_discovery.py --data-dir <dev data dir> --refresh-registry

2. Rebuild the index to use it:

       python scripts/build_discovery.py --data-dir <dev data dir> --if-changed

Once both `discovery.sqlite3` and the private registry exist, ingest re-derives the registry when it
is more than 24 hours old and at least 300 seconds of the cycle remain, with a 120-second limit, then
refreshes the index with whatever time is left. A failure is logged, keeps the last good file and
leaves a `discovery-registry.retry` marker in the data directory, which defers the next attempt for
one hour; the index is still refreshed. **A derivation that takes longer than 120 seconds on the real
data will keep failing hourly**: check the manual timing first, and do not leave the private file in
place if it is near the limit.

Timings at full scale are below.

A refresh is refused if the SEC, FDA or GKG input comes up empty, no live company has a ticker, or
the new file does not validate.
The registry date shown in the panel is when the registry was derived, not how current the SEC or FDA
data behind it is.

To go back to the shared registry, move `discovery-companies.duckdb` aside and rebuild the index. To
stop all automatic refresh, move both `discovery-companies.duckdb` and `discovery.sqlite3` aside.

## Rebuilding the development slice

A real staged replay found that the slice builder copied `tag_state` without its primary key, so the
next tagging run on the slice inserted rows and then failed (Binder Error on `ON CONFLICT`). The
builder now restores the key. A slice made before this change needs rebuilding.

## Measured at full scale, isolated

Dec 26, 2026, on an isolated Windows copy with full row counts, not on the development instance or
production. The copy was a projected offline snapshot taken across two reads with the same data
version. These figures are separate from the development baseline further down.

| Check | Result |
|---|---|
| Private registry derivation | 65.3 s (the first version took 119.19 s) |
| Index build | 69.9 s |
| Indexed URLs | 328,105 |
| Distinct company ids | 8,775 |
| URL, name and kind rows | 590,889 |
| HTTP requests during a reload, isolated waitress with 4 threads | 384 of 384 succeeded, median 83.8 ms, max 331.4 ms |

The registry's companies and aliases were identical to the earlier derivation apart from timestamps.
65.3 s is within the 120-second limit on that copy; a busy host can be slower.

## Measured on the development data

A historical baseline: Dec 26, 2026, candidate `eb4c059`, Windows development machine, before the
private registry existed.

| Check | Result |
|---|---|
| Indexed reporting | Dec 23 19:16 to Dec 26 19:02 UTC |
| Indexed URLs | 322,365 |
| Distinct company ids | 8,648 |
| URL, name and kind rows | 578,302 |
| Index size | 339,836,928 bytes |
| Ingest refresh helper, changed input | 67.53 s |
| Ingest refresh helper, unchanged input (previous format 3) | 0.35 s |
| 20 sequential single requests from a Mac, excluding the typing delay | 52 to 133 ms, median 84 ms |

The refresh helper was run directly, not from scheduled production ingest. The request timings are
not a load test. The company registry used then was the shared one, dated Aug 29, 2026.
The development instance is not a live ingestion service: its index changes only when it is rebuilt.

Examples from this snapshot:

- `NVDA` matches 14 articles literally and `NVIDIA` 431.
- `Toyota` matches 272 and offers 3 possible companies; searching `Toyota Motor` from there matches 15.
- `Coca-Cola` matches 47 and suggests KO through a normalized name.
- `Hormuz` matches 146, with Iran also mentioned in 53 matching reports.

## Check in the Topics panel

Open the development dashboard and press Cmd/Ctrl+K. Judge
labels and claims, not particular counts.

These are examples, not special cases: try companies from other sectors and expect the same rules.

1. A device maker, for example `Medtronic`: the FDA registry block says it is not article counts. A
   prefix lists names without offering either topic as a registry association. A product GDELT
   called a person shows as an unverified name.
2. A ticker, for example `MDT`: a company suggestion with its registry date. Results still match the
   ticker until you press the search button.
3. An ambiguous word, for example `Claude`: people, companies and places stay separate names.
4. `GLP-1`: matches with or without the hyphen; no expansion to drug names.
5. `zzqxv`: a clear "no stories or names match" line.
6. Type one name, then quickly another. Only the second name's results appear.
7. Two characters shows a hint. Clearing the field removes the results.
8. Following and Trending keep their own scope and say that All searches stories and names.
9. At 320px and 390px, results scroll inside the sheet with no sideways scroll; Close resets.

## Limits

- No stemming, fuzzy match or alias expansion for articles.
- Topic counts and truncation apply to the newest 500 matching articles.
- Name suggestions are prefix matches. Extracted labels are not verified identities.
- "Unverified name" compares registry company names and their corroborated leading words. A product named after a brand, alias
  or ticker, or with no company name in it, can still show as a person. A real person whose name
  begins with a company's name (a one-word company that is also a first name) is labelled too.
  A leading word counts only with organization evidence, which a common first name can also have.
- Company matches show at most five and possible companies three. A missing registry file means
  none. A company whose name is also its ticker is not offered as a possible company.
- "Also mentioned" counts matching reports, not distinct events, and states no relationship. Reports
  with no known outlet and copies of a report are left out.
- Listings, quote pages and roundups are recognised by address path, a few English headline phrases
  and roundup patterns. Others, including other languages, are not recognised. Long headlines that
  repeat the query rank low even when they are genuine.
- A query that exceeds 0.7s reports search as unavailable.
- A build killed by its timeout can leave DuckDB spill files in `duckdb_tmp`.

## Related editorial gates

These ship with the same candidate but do not depend on the search index.

- **Now briefings** compare against what was actually published. A change needs one sentence of a
  newer, unseen report that says it in the same words and order with the same negations and hedges.
  Repeats are recognised for 72 hours. A thin or all-repeat feed produces a quiet edition.
- **Rising topics** need raw volume (1.5×, 10 articles) and different headlines (1.5×, 10) from the
  activity snapshot. Breakout cards no longer show a cached briefing headline as the cause.
- **Medical Devices** ignores a bare "MRI" without a clinical word nearby in the text.

Limits: the change check is literal and will reject true changes worded differently; it cannot tell
whether the source is right. Merging paraphrased copies depends on the fact-extraction step naming
them and on shared headline words. Cached briefings, existing article tags and the activity snapshot
keep their old content until the next scheduled generation or ingest; a frozen preview snapshot has
no headline counts until it is rebuilt, so nothing shows as rising there.

## Rollback

Move `discovery.sqlite3` and `discovery-companies.duckdb` aside to stop automatic refresh; the panel
then reports search as unavailable while topic filtering works. To remove the feature, redeploy the previous
dashboard, pipeline and script files and restart the dev dashboard. Older code never reads the file.
