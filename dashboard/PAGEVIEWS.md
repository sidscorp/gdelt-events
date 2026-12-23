# Reader analytics

The home dashboard posts pageviews and feed opens to `/api/pageview`.
Each accepted beacon adds one row to SQLite `users.db`, table `pageview_log`.
**We retain up to 100,000 rows total for up to 30 days.** Pageviews and
feed opens share the cap. Every insert deletes IDs at or below the highest
ID minus 100,000 before committing, so even a burst of fresh events evicts
the oldest inserts first. Gaps in the ID sequence can leave fewer rows.

The production server starts a cleanup worker at boot. It runs immediately and hourly,
deleting rows strictly older than the cutoff by indexed UTC timestamp,
then applying the same row cap. The next run catches up after downtime. Development
instances with `GDELT_DISABLE_WORKERS=1` skip this job.

| Field | Source and purpose |
| --- | --- |
| id | SQLite row number for event ordering |
| ts | Server UTC time for windows, daily counts and expiry |
| event_type | Pageview or feed_expand for the feed-open rate |
| path | Matched Flask GET rule for page grouping, e.g. `/event/<cluster_id>`. Unknown routes become (unknown). Discard values, queries and fragments. |
| view_id | Selected topic or pill for view usage |
| hours | Feed time range for window usage |
| briefing_key | Selected briefing for popularity counts |
| ip_hash | Daily pseudonym to deduplicate views within one UTC day |
| ua | First 200 user-agent characters for bot filtering |
| screen_w | Screen width for layout usage and historical event classification |
| referrer | HTTP(S) hostname for traffic sources. Drop credentials, port, path, query and fragment. Missing or invalid values become empty. |
| country | Cloudflare country header for country counts |
| region | Cloudflare region code for geographic breakdowns |
| city | Cloudflare city for geographic breakdowns |
| timezone | Browser time zone for local-time analysis |

Use the socket peer from `remote_addr`. Only the local cloudflared hop
(loopback peer) may supply one valid address in `CF-Connecting-IP`. Missing
or invalid values fall back to the peer. Ignore that header from every
other peer and always ignore `X-Forwarded-For`. This assumes only trusted
local processes can act as the tunnel. Geographic headers are descriptive
and can be inaccurate.

The server derives a secret daily salt with HMAC-SHA256 over a pageview
label and the UTC date using the dashboard secret. It stores the first
128 bits of HMAC-SHA256 of the address under that salt. The raw address,
salt and secret stay out of the table. This is a one-way pseudonym.
Protect the dashboard secret because someone with it could test candidate
addresses. Identifiers change at midnight UTC. Metrics count each address
once per UTC day, including for legacy rows with stable hashes.

Minimisation happens on insertion. Older rows can include full URLs and
stable identifiers until the same retention job expires them.
