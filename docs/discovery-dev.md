# Discovery search: development preview

A development preview, not a production feature. Do not build an index in the production data
directory: building one is what opts a directory into automatic refresh.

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
- The dev snapshot rebuild runs the builder again after swapping in a new slice. If that fails the
  script exits non-zero and the previous index stays.
- `--if-changed` skips the build when the database, entity registry and data version are unchanged.

Each build reads DuckDB read-only, copies the 72-hour window into temporary tables, writes a new
SQLite file and replaces the old one only when complete. Nothing is updated in place. On Windows the
replace is retried while a request holds the old file open, then given up until the next run.

**Two different times.** The panel's dates come from the reporting in the index, not from when it
was built. An index whose newest article is more than 90 minutes old is labelled a snapshot. A
successful build from stale data is still stale. The registry date on a company match is when the
registry was built.

## Measured on the development data

Dec 26, 2026, candidate `eb4c059`, Windows development machine. These are one snapshot's figures.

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
not a load test. The company registry is dated Aug 29, 2026 and nothing refreshes it automatically.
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

## Rollback

Remove `discovery.sqlite3` from the data directory to stop automatic refresh; the panel then reports
search as unavailable while topic filtering works. To remove the feature, redeploy the previous
dashboard, pipeline and script files and restart the dev dashboard. Older code never reads the file.
