# Now briefing freshness (#71, #75)

Use a populated fixture instance at `http://localhost:8016`. Read only.

1. Open `/` and `/?view=nih-news`. Compare the Now line on each page to
   `/api/now` and `/api/now?view=nih-news`, respectively. Expect `Generated`
   with the local generation time and either `Changes since` or the as-of label.
   Reject relative promises such as “any moment” or “Next update in ~3h”.
2. Check `last_attempt_at`, `last_attempt_outcome`, `consecutive_failures`,
   `cache_ttl_s` and `next_eligible_at`. A fresh briefing shows `next ~HH:MM`
   in the browser's time zone. Convert the UTC stamp before comparing.
   The stamp must be strictly later than the time of the request.
   - Global, US, Geopolitics & Conflict and AI use every trigger (3h, 10800s).
   - Other curated views, including NIH, use every second trigger (6h, 21600s).
   - With a UTC scheduler at exactly 12:00, expect 15:00 for global and
     18:00 for NIH. A 09:10 global copy is due at noon. A skip is valid
     only if the copy will still be fresh at the following eligible trigger.
3. Across all curated Now views with successful scheduled attempts, check
   that none reads `update overdue`. Record the view, generated time, last
   attempt and next slot for any exception. Check again after the next run.
4. On an expired fixture expect `update overdue` or `last attempt … failed (code)`
   for a recorded failure. Wait 60–90 seconds across expiry and confirm
   the ticker removes the next-time label without a reload.
5. The old 3h, 6h, 24h, 72h, 168h and 720h windows are read-only.
   For cached `/api/briefing?hours=24` expect a null `next_eligible_at`.
   Apply the cadence checks to Now only. Daily Recap covers a completed UTC day.
