# GDELT Monitor

[![tests](https://github.com/sidscorp/gdelt-events/actions/workflows/tests.yml/badge.svg)](https://github.com/sidscorp/gdelt-events/actions/workflows/tests.yml)

A global news monitor built on the GDELT Project's news feed. It loads new data on a 15-minute schedule, groups similar reports into events, and offers curated topic filters, custom keyword and semantic topics, search, and scheduled AI briefings. Schedules are targets, not guarantees.

Live at [gdeltmonitor.com](https://gdeltmonitor.com)

*Screenshots were taken on Dec 26, 2026 from the development build, with the data it held then. Parts of this interface are not yet on the live site.*

![GDELT Monitor home page: the global Now briefing beside the Topics explorer with hourly sparklines](docs/assets/home.png)

A curated topic has its own briefing and source articles:

![Semiconductors topic: its Now briefing with the topic selected in the Topics explorer](docs/assets/curated-view.png)

An event has a shareable permalink that gathers its reporting. This one, about a community center offering a sober space over the holidays, has four articles from four distinct outlets:

![Event page for a story about a community center and a sober holiday season: coverage summary, daily count and outlets](docs/assets/event.png)

Search in the Topics panel (a gated preview, not enabled by default) matches consecutive words in recent headlines and summaries. Related topics, company suggestions and names are offered beside the results as explicit choices; your search is never rewritten.

![Searching the Topics panel for Hormuz: matching article count, related topics and recent coverage beside the briefing](docs/assets/discovery.png)

## Features

- **Preset monitoring views**: FDA agency and medical devices, Supply Chain Alerts, Semiconductors, AI, AI Governance & Regulation, regional views, and more.
- **Custom keyword pills**: define keyword sets; the system builds an Aho-Corasick automaton and scans the corpus.
- **Semantic pills + search**: describe what to monitor in natural language; FAISS-indexed embedding similarity (nomic-embed-text, IVF-PQ index).
- **Event clustering**: near-duplicate articles about the same story are rolled up into a single event card with a shareable `/event/<id>` permalink (FAISS candidate gen + exact-cosine re-rank, leader clustering).
- **Main Stories (Now)**: a scheduled AI briefing for each curated view. Priority views aim for every 3 hours, the others every 6 hours.
- **Under the Radar**: on selected topics, low-coverage stories Main Stories may have missed. Low coverage is not verified importance.
- **Daily Recap**: one saved briefing per completed UTC day, browsable at [`/daily`](https://gdeltmonitor.com/daily). A failed or quiet day can leave a gap.
- **Source articles**: the underlying reporting. Time, language and search controls filter these articles, not the briefings.
- **Reading settings**: page colour, reading font and text size, saved in the browser.
- **Installable PWA**: offline app-shell via a service worker.
- **15-minute ingest schedule**; the measured storage span is published on [Methodology](https://gdeltmonitor.com/methodology).

Briefings are read from cache, with numbered citations back to sources. The configured model and briefing schedule are documented on [Methodology](https://gdeltmonitor.com/methodology).

Gated preview: searching stories and names from the Topics panel is not enabled by default. It needs an index of the latest 72 hours, built once by hand for a data directory and refreshed from then on. See [docs/discovery-dev.md](docs/discovery-dev.md). Features described here may be ahead of the production site until released; [CHANGELOG.md](CHANGELOG.md) marks candidates.

## Documentation

| Document | Covers |
|---|---|
| [/methodology](https://gdeltmonitor.com/methodology) | How stories are selected, ranked, summarized and measured |
| [dashboard/PAGEVIEWS.md](dashboard/PAGEVIEWS.md) | What reader analytics records and for how long |
| [docs/PUBLIC-FEEDS.md](docs/PUBLIC-FEEDS.md) | The official public-feeds sidecar |
| [docs/discovery-dev.md](docs/discovery-dev.md) | Gated preview of story and name search: build, refresh, limits, rollback |
| [tests/README.md](tests/README.md) | Test layers and how to run them |
| [CHANGELOG.md](CHANGELOG.md) | Why each change was made and how it was verified |

Plans and studies under `docs/` (the intelligence-graph report, the Bluesky threads plan, the entity audit) are historical records. They are not descriptions of current behaviour.

## Architecture

```
GDELT feeds (every 15 min)
    │  pipeline/
    ▼
Downloader → Parser → DuckDB (measured span on /methodology)
    ├─ Tagger          (Aho-Corasick, keyword patterns)
    ├─ FDA Matcher     (Aho-Corasick, FDA-registered companies)
    ├─ Embedder        (nomic-embed-text via Ollama)
    ├─ FAISS index     (IVF-PQ, candidate neighbours)
    └─ Clusterer       (leader clustering → event clusters)
    │  dashboard/  (Flask + Waitress, blueprints)
    ▼
Browser  ←→  routes/ → services (articles.py, briefing.py) → db.py
    ├─ AI briefings  → self-hosted LLM gateway          ─┐
    └─ Auth (Flask-Login, SQLite)                        ├→ Langfuse (cost/latency traces)
```

## Tech stack

| Component | Technology |
|-----------|-----------|
| Database | DuckDB 1.5.1 (analytical) + SQLite (user data) |
| Pattern matching | Aho-Corasick via pyahocorasick |
| Embeddings | nomic-embed-text v1.5 via Ollama |
| Event clustering / search | FAISS IVF-PQ + exact-cosine re-rank |
| AI briefings | Configured model via a self-hosted LLM gateway (see `/methodology`) |
| Observability | Langfuse (briefing token/cost/latency traces) |
| Web framework | Flask + Waitress |
| Front-end | Server-rendered Jinja + buildless CSS/JS (no bundler); installable PWA |
| Data source | GDELT Project v2 (GKG) + v3 (GAL) |

## Design decisions

**One writer at a time.** Independent DuckDB readers can coexist, but a writer
needs exclusive access. Ingest, cluster merges and scoring writes can contend.
Semantic jobs retry recognized lock conflicts, not arbitrary I/O errors. Clustering
loads its index before opening the production reader, refreshes the vector manifest,
and builds in scratch before merging. Embedding closes the reader before inference;
a partial run keeps stored vectors but fails before scoring. Check the missing-URL
count and cluster watermark separately: late vectors do not replay older articles.

**Briefing availability.** A failed Global query with no usable cards returns
an uncached 503 on the importance feed. Scheduled generation treats that as a
query error, not a quiet news window. After the normal deferred retry, persistent
`db_busy` gets one more attempt. Check `/api/now` for a nonempty briefing,
sources, generation timestamp and attempt outcome: cached text alone can be stale.

**Cluster before rendering.** One wire story typically arrives as dozens of syndicated
copies. Articles are embedded, near-duplicates found with FAISS and re-ranked by exact
cosine, then rolled into a single event with a source count and a permalink. The feed
shows events, not copies.

**The server-rendered feed comes from a warm cache.** `warm_feed.py` keeps page 1 of
common views hot, and a feed cache miss falls back to the client-rendered shell.

**Topic matches are reviewed and sampled.** Keywords and embeddings propose candidates and
an LLM judge reviews eligible ones; keyword matches can appear before review. Sampled precision
per topic, with sample sizes and dates, is published on `/methodology`.

**Briefing grounding is measured, not assumed.** `eval/briefing_audit` judges sampled sentences
against their supplied sources and maintains a hand-labelled gold set for judge evaluation; Now's
section membership is additionally gated by deterministic crawl-time checks before the writer sees
it. The
current supported rate, denominator and audit window are published on `/methodology`; this is an
evaluation loop, not a claim that every sentence is verified before publication.

**Two test layers.** Offline tests run in CI and cover pure logic and render contracts.
The live layer exercises a running deployment and is excluded by default (`-m live`).

## Project structure

```
pipeline/              # ingest → tag/match → embed → faiss → cluster → prune
  downloader.py, gal_downloader.py, loader.py, gal_loader.py, schema.py
  tagger.py, fda_matcher.py, embedder.py, embedding_store.py
  build_faiss_index.py, build_clusters.py, cluster_schema.py, pruner.py
  prewarm_briefings.py, warm_feed.py, perf_summary.py
  entrypoints: gdelt_ingest.py, gdelt_backfill.py, gdelt_gal_backfill.py,
    gdelt_fda_backfill.py, rebuild_tags.py, build_gal_recent.py,
    create_indexes.py, gdelt_status.py, gdelt_client.py

dashboard/             # Flask app (modular)
  app.py               # thin app assembly: create app, logger, hooks, register blueprints
  db.py                # DuckDB read connection, statement timeout, _hours_cutoff
  parsers.py           # pure GDELT field parsers/formatters
  articles.py          # the article feed engine (filters, fetch, rollup, cache)
  briefing.py          # AI-briefing service (prompt, gateway stream, Langfuse)
  webutil.py           # request-timing helper (_phase)
  views.py, models.py, auth.py, semantic_search.py, serve.py, _paths.py
  routes/              # Flask blueprints
    pages.py, auth.py, api_feed.py, api_briefing.py, api_pills.py
  templates/           # Jinja: base.html + page templates (extend base)
  static/
    css/               # base.css (tokens + dark mode) + per-page css
    js/                # rum.js, dashboard.js, markdown.js, portal.js, search.js
    sw.js, manifest.json, icons

scripts/               # local tooling: search.py CLI, sync_dev.ps1
deploy/                # Task Scheduler XML + register_*.ps1 (Windows), install.sh (systemd)
  tasks/               # generated by deploy/export_tasks.ps1 — do not hand-edit (see its README)
eval/                  # briefing_audit: gold set + per-sentence judge harness
docs/                  # setup notes, bluesky plans, README screenshots live in docs/assets/

tests/
  smoke.sh             # 20 curl-based endpoint checks
  e2e_smoke.mjs        # Playwright dashboard UI check (renders, dark mode, refetch)
  test_queries.py, golden_queries.json
```

## Setup

```bash
python -m venv .venv && source .venv/bin/activate   # .venv\Scripts\activate on Windows
pip install -r requirements.txt                      # requirements-dev.txt adds pytest
python pipeline/gdelt_ingest.py                       # initial ingest
python dashboard/serve.py                             # http://localhost:8015
```

Semantic features need a local **Ollama** with `nomic-embed-text:v1.5`.

### Keys (gitignored, under `data/`)
- `data/.gdelt_briefings_gateway_key` — dedicated LiteLLM virtual key for scheduled briefings.
- `data/.langfuse_key` — `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_HOST` (env-style) for observability. Tracing is fully no-op if absent.

## Deployment

Production runs on Windows via **Task Scheduler** (`deploy/register_dashboard.ps1`, `deploy/register_task.ps1`); fronted by Cloudflare Tunnel. `deploy/install.sh` is the Linux/systemd reference installer. DuckDB is single-writer: stop the dashboard before any write/rebuild.

## Tests

```bash
pytest tests/                                        # offline tests, the CI default
CHANNEL=chrome node tests/topics_viewport.mjs        # isolated browser check, no server
pytest -m live tests/test_queries.py                 # golden queries against a running site
BASE=https://gdeltmonitor.com bash tests/smoke.sh    # endpoint checks against a running site
URL=https://gdeltmonitor.com node tests/e2e_smoke.mjs  # dashboard UI smoke against a running site
```

The browser checks need Playwright (`npm i playwright && npx playwright install chromium`,
or `CHANNEL=chrome` to use an installed Chrome). See [tests/README.md](tests/README.md).

## License

MIT
