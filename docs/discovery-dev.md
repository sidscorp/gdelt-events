# Discovery search: development acceptance

Development only. The index is a snapshot: it does not update as articles arrive, and nothing
schedules a rebuild. Production is not wired up.

## Build

    python scripts/build_discovery.py --data-dir <dev data dir>

Reads `gdelt.duckdb` read-only and writes `discovery.sqlite3` beside it. A failed build leaves the
previous index in place. On Windows the final replace fails while a request holds the old file open;
run it again, or stop the dev dashboard first. Record build time, file size and a few response times.

## A1: Check in the Topics panel, All tab

[Open the development dashboard](http://rainbow-boi:8016/?hours=3) and press Cmd/Ctrl+K.
The Dec 22–25 article index is separate from the newer activity preview and Now headlines.
Pass if readers can find coverage without knowing a category, understand why each suggestion
appears, and clear or replace a query without stale results. No saved searches or entity pages.

Dec 26 dev baseline (`23f7d8a`): 335,047 indexed URLs; 253,526,016 bytes on disk; build
40.6 seconds including SSH. One HTTP request per example from the Mac took 59–99 ms
excluding the 250 ms typing delay. This is a smoke check, not a load test.

Results depend on the slice. Judge the labels and the claims, not particular counts.

1. `Medtronic`: the FDA registry block says it is not article counts and offers Medical Devices and
   FDA. Expect 3 article matches, 19 separate organization document mentions and no tagged
   topic overlap on this snapshot. A prefix such as `Medtr` lists
   names without offering either topic as a registry association.
2. `Anthropic`: related topics are ones observed on matching articles. Extracted-name counts are
   separate from the article count. Expect 474 matches, 119 AI Sector and 38 AI Governance
   & Regulation. Check an article link. Topic links open the full topic, not a filtered feed.
3. `Claude`: ambiguous on purpose. People, companies and places stay as separate names; nothing says
   they are the same entity or that Claude means Anthropic.
4. `GLP-1`: matches the phrase with or without the hyphen; no expansion to drug names.
   Expect 23 matches. Open the Mindy Kaling event and check it has a story page.
5. `zzqxv`: a clear "no stories or names match" line, and no "no matching topics" beside it.
6. Fast replace: type one name, then quickly another. Only the second name's results appear.
7. Two characters shows a hint. Clearing the field removes the results.
8. Following and Trending keep their own scope and say that All searches stories and names.
9. Phone width (320px and 390px): results scroll inside the sheet, no sideways scroll, and Close
   resets the search.
10. In the isolated fixture only, simulate a missing index: the panel reports search as
    unavailable and topic filtering still works. Do not modify the shared dev index.

## Limits

- Literal phrase match on titles and summaries, all languages. No stemming, fuzzy match or aliases.
- Topic counts and truncation apply to the newest 500 matching articles.
- Name suggestions are prefix matches. Only the first 80 names alphabetically under a prefix are
  ranked, so a short, common prefix can miss a frequent name.
- A query that exceeds 0.7s reports search as unavailable.
- Extracted labels are not verified identities. For example, the dev data calls
  “Medtronic Hugo” a person. Review name quality and result relevance before any rollout.

## Rollback

Redeploy the previous dashboard files and restart the dev dashboard. The index is a separate file
that older code never reads; remove it when no longer wanted.
