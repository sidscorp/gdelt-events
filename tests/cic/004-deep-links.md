# 004 — Deep links reproduce the sender's view

Issue: #5 — Make the URL authoritative for feed state

Target: `http://localhost:8016` (prod: `https://gdeltmonitor.com`)

Status: reader CiC pending. Use a fixture instance with the topic and articles
in both the 3-hour and 24-hour windows.

1. Load `{TARGET}/?view=geopolitics-conflict&hours=24`
   EXPECT: the "24h" chip is visually active (filled background) and "3h" is not.

2. Read the "CURATED TOPICS" row.
   EXPECT: the "Geopolitics & Conflict" pill is active; no other topic pill is.

3. Read the article-count line directly above the first card.
   EXPECT: a count consistent with a 24-hour window — materially larger than the same
   view at `hours=3`.

4. Load `{TARGET}/?q=semiconductor&sort=recent&hours=6&en_only=0`.
   EXPECT: the search box contains `semiconductor`, Everything and Newest first
   are selected, the 6h chip is active and the toggle reads All languages.

5. From step 4, click "24h".
   EXPECT: the address contains `hours=24`, the same query and `en_only=0`.

6. Click Geopolitics & Conflict, then press Back.
   EXPECT: the topic deselects and the 24h state from step 5 returns.

7. Press Back, then Forward twice.
   EXPECT: the 6h search returns first, followed by the 24h search and then
   the selected topic. The address and controls agree at each step.

8. Load `{TARGET}/?hours=999&view=not-a-real-view&sort=wrong&en_only=no&q=%FF`.
   EXPECT: all topics, 24h, empty search, Top stories and English only.
   The feed finishes loading without an exception.

FAIL if: any control's state contradicts its URL parameter, Back does not restore the
prior state, or a malformed parameter throws instead of falling back.
