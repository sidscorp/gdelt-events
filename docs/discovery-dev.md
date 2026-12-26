# Discovery search: development acceptance

Development only. The index is a snapshot: it does not update as articles arrive, and nothing
schedules a rebuild. Production is not wired up.

## Build

    python scripts/build_discovery.py --data-dir <dev data dir>

Reads `gdelt.duckdb` read-only and writes `discovery.sqlite3` beside it. A failed build leaves the
previous index in place. On Windows the final replace fails while a request holds the old file open;
run it again, or stop the dev dashboard first. Record build time, file size and a few response times.

## Check in the Topics panel, All tab

Results depend on the slice. Judge the labels and the claims, not particular counts.

1. `Medtronic`: the FDA registry block says it is not article counts and offers Medical Devices and
   FDA. "Related topics" reflects tags on matching articles only. A prefix such as `Medtr` lists
   names without offering either topic as a registry association.
2. `Anthropic`: related topics are ones observed on matching articles. Extracted-name counts are
   separate from the article count. Open one event link and one article link.
3. `Claude`: ambiguous on purpose. People, companies and places stay as separate names; nothing says
   they are the same entity or that Claude means Anthropic.
4. `GLP-1`: matches the phrase with or without the hyphen; no expansion to drug names.
5. `zzqxv`: a clear "no stories or names match" line, and no "no matching topics" beside it.
6. Fast replace: type one name, then quickly another. Only the second name's results appear.
7. Two characters shows a hint. Clearing the field removes the results.
8. Following and Trending keep their own scope and say that All searches stories and names.
9. Phone width (320px and 390px): results scroll inside the sheet, no sideways scroll, and Close
   resets the search.
10. Rename `discovery.sqlite3` and search: the panel reports search as unavailable and topic
    filtering still works. Restore the file.

## Limits

- Literal phrase match on titles and summaries, all languages. No stemming, fuzzy match or aliases.
- Topic counts and truncation apply to the newest 500 matching articles.
- Name suggestions are prefix matches. Only the first 80 names alphabetically under a prefix are
  ranked, so a short, common prefix can miss a frequent name.
- A query that exceeds 0.7s reports search as unavailable.

## Rollback

Redeploy the previous dashboard files and restart the dev dashboard. The index is a separate file
that older code never reads; remove it when no longer wanted.
