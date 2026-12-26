# Topic volume browser check

Use a populated fixture at `http://localhost:8016` with seven days of hourly
counts and matching source articles. Use a fresh browser profile for local stars.

1. Open Topics on a phone or use the desktop sidebar. Turn on 7-day charts and compare a quiet and a busy topic under Paper, Sepia and Night (Aa reading settings).
   EXPECT: each chart has seven readable day labels and one Tab stop. The arrow keys, Home and End move focus without filtering.
2. Click an older day. Then activate the newest day by keyboard. Compare Everything with the fixture records in each range.
   EXPECT: Source articles opens on the chosen topic, the summary gives the exact UTC bounds and the displayed count and timestamps match the filtered records.
3. Reload the link, use Back and Forward, then choose a rolling time pill.
   EXPECT: the precise UTC bounds survive history navigation and clear when the rolling window is selected.
4. Star two topics, reload and check Following. Switch to All and enable charts again if needed.
   EXPECT: the two stars persist locally and newly revealed charts render.
5. At 320 × 754, open More filters, select Spanish and enter a matching domain. Choose a chart day and wait for the briefing to finish loading.
   EXPECT: More filters closes, the selected filters and UTC range are visible, and the first headline fits without scrolling.
