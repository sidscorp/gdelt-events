# Continuously Evolving Multi-Source Intelligence Graphs: A Cross-Disciplinary Study Report

> [!NOTE]
> **Purpose of this report:** Synthesize how three mature disciplines—the **Intelligence Community (IC)**, **Decision Science**, and **Information Science**—solve the problem of fusing heterogeneous primary records (regulatory rules, vulnerability advisories, disease outbreak bulletins, corporate filings) with high-volume global news streams into a continuously evolving, verifiable knowledge graph for human sensemaking. Every framework is grounded in authoritative literature and mapped directly to the existing `gdeltmonitor.com` data estate (`gdelt.duckdb`, `public_feeds.db`, `sec.db`, `users.db`).
>
> **Implementation status (2026-12-26, dev `:8016` on branch `kg-and-temporality-proto`):**
> - **Prototype A (Derived KG + `/dossier`):** Implemented in `pipeline/graph_schema.py`, `pipeline/graph_derive.py`, `dashboard/routes/dossier.py`, `dashboard/templates/dossier.html`. Live 14-day derivation against prod data (read-only) produced 5/5 verified converged storylines (0 false positives) and 18 uncovered primary actions in 35.8s using exact CVE joins + topic-scoped Ollama embeddings + 1 batched Venice Private verification call.
> - **Prototype B (Four-Timestamp Temporality + Upgraded `/event/<cluster_id>` + Two-Tier Day Sequences):** Implemented in `dashboard/briefing_evidence.py`, `dashboard/event_context.py`, `pipeline/event_timeline.py`, `dashboard/models.py::event_day_summaries`, `dashboard/routes/pages.py`, `dashboard/templates/event_detail.html`, and `dashboard/static/js/markdown.js`. Live on dev `:8016`; production `:8015` remains at `6ff1069` pending promotion approval.

---

## Executive Synthesis: One Problem, Three Disciplines

Building a continuously updating intelligence monitor across primary registries and press feeds is not a novel software problem—it is the convergence of three foundational problems that have been studied for decades:

| Discipline | Core Question Asked | Signature Frameworks | Direct Lesson for GDELT Monitor |
|---|---|---|---|
| **Intelligence Community (IC)** | *How do we turn heterogeneous, noisy, uncertain observations into defensible, timely judgments around persistent targets?* | Object-Based Production (OBP), Activity-Based Intelligence (ABI), Pirolli–Card Sensemaking Loop, ICD 203/206, NATO Admiralty Scale (A1–F6), Structured Analytic Techniques (Heuer & Pherson), STIX 2.1 / Diamond Model | Organize around **persistent objects & storylines** (not document folders); separate **source reliability** from **claim credibility**; record **sightings** independently of **entities**. |
| **Decision Science** | *What information actually changes beliefs enough to improve decisions, without overwhelming limited human attention?* | Endsley's 3-Level Situation Awareness (SA), Howard's Value of Information (VoI), Mellers–Tetlock Superforecasting / IARPA ACE, Munzner's Visual Analytics, Brehmer's Narrative Timelines | Rank by **diagnosticity**, not volume; support Level 2 (Comprehension) and Level 3 (Projection / open signposts); **avoid node-link hairballs** in favor of faceted dual-track timelines. |
| **Information Science** | *How do we represent time, provenance, event identity, and source dependence so the graph stays accurate as facts evolve?* | Topic Detection & Tracking (TDT), Dong et al. Source Dependence, Snodgrass Bitemporal Model, W3C PROV-O, Simple Event Model (SEM) / EventKG, GraphRAG & Zep/Graphiti | Reify **events as first-class nodes**; store **bitemporal** timestamps (`valid_time` vs. `observation_time`) and **PROV-O lineage**; discount copied wire syndication; build deterministic-first hybrid graphs. |

> [!IMPORTANT]
> **The unifying principle across all three fields:** Never conflate *raw observations* (immutable, dated, attributed) with *inferred connections or narrative states* (versioned, confidence-scored, revisable). Every failure mode in multi-source intelligence—syndication echo chambers, stale recirculation, hallucinated connections, and visual overload—stems from collapsing those layers together.

---

## Part I — The Intelligence Community Perspective

### 1. From Document Silos to Object-Based Production (OBP) and Activity-Based Intelligence (ABI)

For decades, intelligence agencies organized knowledge in static documents and source-specific "stovepipes" (HUMINT reports in one archive, SIGINT in another, OSINT in a third). Around 2013, Defense Intelligence Agency (DIA) Director of Analysis Catherine Johnston championed **Object-Based Production (OBP)** to invert that model: instead of filing reports by source or date, the repository centers on persistent **"objects of interest"** (organizations, individuals, facilities, systems, or events) to which every new report attaches in real time.

OBP's operational counterpart is **Activity-Based Intelligence (ABI)**, codified by Patrick Biltgen and Stephen Ryan in *Activity-Based Intelligence: Principles and Applications* (Artech House, 2015/2016). ABI addresses high-volume, multi-source streams through four core pillars, two of which apply directly to open-source monitoring:

1. **Integration before Exploitation:** Correlate incoming data from multiple feeds *before* knowing every question an analyst will ask, using shared spatial, temporal, or entity anchors.
2. **Sequence Neutrality:** Recognize that an event's significance often becomes clear only *after* a later event occurs—meaning earlier "low-coverage" observations must remain linkable when a later trigger (such as a regulatory rule or mass-media explosion) arrives.

**Application:** Today, `gdelt.duckdb`, `public_feeds.db`, `sec.db`, and `fda_regulatory_events` are separate "INT stovepipes." Adopting an OBP layer means promoting shared anchors—a `CVE`, a public company `CIK`, a regulatory agency, a pathogen, or a developing storyline—into persistent objects that accumulate observations from every stovepipe over time.

---

### 2. The Pirolli–Card Sensemaking Loop (2005)

In their landmark Cognitive Task Analysis of intelligence analysts—*"The Sensemaking Process and Leverage Points for Analyst Technology"* (Pirolli & Card, Xerox PARC, *International Conference on Intelligence Analysis*, 2005)—the authors demonstrated that analytical work consists of two nested, iterative loops rather than a linear pipeline:

```mermaid
flowchart LR
    subgraph Foraging["Foraging Loop (Information Gathering)"]
        A["External Data Sources"] --> B["Shoebox (Filtered Items)"]
        B --> C["Evidence File (Extracted Snippets)"]
    end
    subgraph Sensemaking["Sensemaking Loop (Mental Model Building)"]
        C --> D["Schema (Timelines, Entities, Links)"]
        D --> E["Hypotheses / Storylines"]
        E --> F["Briefing / Presentation"]
    end
    F -.->|"Top-down search for missing evidence"| A
    E -.->|"Re-evaluate against contradictions"| C
```

Pirolli and Card's critical insight is the **cost structure of sensemaking**: analysts burn most of their cognitive budget transitioning data across the boundary from *Evidence File* to *Schema* (linking snippets into timelines, entity tables, and causal chains). Their highest-leverage software recommendations are:

- **Automate foraging and wrangling** (search, deduplication, entity extraction, clustering).
- **Externalize schemas visually** (timelines, entity dossiers, evidence matrices) to relieve working memory.
- **Keep hypothesis formation explicitly auditable** so analysts do not prematurely lock onto a single narrative.

**Application:** GDELT Monitor already automates the Foraging Loop (`gdelt_ingest`, `build_clusters`, `public_feeds_ingest`, `radar_discovery`) and the Presentation stage (`Now`, `Daily Recap`, `Under the Radar`). The missing middle layer—the exact layer Sidd is intuiting—is the **externalized Schema**: persistent, inspectable entity and storyline structures connecting evidence across sources.

---

### 3. Analytic Tradecraft, Source Grading, and Cognitive Bias

Three canonical IC standards govern how raw observations become defensible claims:

#### A. ODNI ICD 203 (*Analytic Standards*) & ICD 206 (*Sourcing Requirements*)
Office of the Director of National Intelligence directives **ICD 203** and **ICD 206** (including **ICS 206-01** for Publicly Available Information / OSINT) mandate that every disseminated product:
- Explicitly describe the **quality and credibility of underlying sources**, including access, timeliness, completeness, and potential bias.
- Distinguish **underlying reporting** from **analytic assumptions and judgments**.
- Express uncertainty cleanly with calibrated estimative language—never inflating a proposal, allegation, or single-source report into settled fact.

#### B. The NATO Admiralty Code (STANAG 2511 / AJP-2.1)
Intelligence doctrine strictly separates **Source Reliability** (letters `A`–`F`, evaluated independently of the current claim) from **Information Credibility** (numbers `1`–`6`, evaluated via corroboration and consistency):

| Dimension | Scale | Mapping to GDELT Monitor Data Estate |
|---|---|---|
| **Source Reliability** | `A` Completely reliable → `F` Cannot be judged | **A (Primary Registry):** SEC EDGAR, Federal Register, CISA KEV, openFDA, WHO DON, CDC HAN, GHSA (reviewed)<br>**B–C (Established Press):** Corroborated mainstream/specialist trade outlets<br>**D–F (Unvetted / Syndicate / Noise):** Aggregators, boilerplate CVE mirrors (`securityfocus.com`), single uncorroborated regional blogs |
| **Information Credibility** | `1` Confirmed by independent sources → `6` Truth cannot be judged | **1–2:** Official primary record or multi-outlet independent corroboration (`estimated_original_reports >= 3`)<br>**3–4:** Single reputable specialist outlet (`Under the Radar`)<br>**5–6:** Unattributed rumor, conflicting claims, or unverified viral repost |

Separating these two axes prevents a fatal error: treating a primary BIS Federal Register rule (`A1`) as "low importance" merely because `n_sources = 1`, or treating 40 syndicated copies of a speculative blog post (`D4`) as "confirmed."

#### C. Structured Analytic Techniques (Heuer 1999; Heuer & Pherson)
In *Psychology of Intelligence Analysis* (CIA Center for the Study of Intelligence, 1999), Richards J. Heuer Jr. documented how human (and, notably, LLM) cognition suffers from **anchoring**, **confirmation bias**, and **satisficing** (accepting the first plausible story). Heuer and Randolph Pherson operationalized remedies in *Structured Analytic Techniques for Intelligence Analysis*, four of which map directly to an evolving monitor:
- **Chronologies & Timelines:** Placing events in strict temporal order exposes causal impossibilities and distinguishes genuine escalation from recycled coverage.
- **Indicators & Warnings (I&W) / Signposts of Change:** Defining observable precursors that would confirm or refute a developing trend (e.g., *a GHSA advisory → CISA KEV addition → vendor emergency patch → SEC Form 8-K cyber materiality filing*).
- **Analysis of Competing Hypotheses (ACH):** Explicitly tracking disconfirming evidence and unanswered questions (`Still open`) rather than collapsing ambiguity into premature consensus.
- **Key Assumptions Check:** Surfacing what a briefing takes for granted (and what single primary record would overturn it).

---

### 4. Structured Threat Graph Standards: STIX 2.1 & The Diamond Model

Within cyber threat intelligence, the community has already solved graph representation for evolving multi-source observations through **OASIS STIX 2.1** (*Structured Threat Information Expression*) and **The Diamond Model of Intrusion Analysis** (Caltagirone, Pendergast, & Betz, 2013).

Three design choices from STIX 2.1 are directly transferable to a general-purpose intelligence graph:
1. **First-class Domain Objects (SDOs)** vs. **Relationship Objects (SROs):** Relationships (`indicates`, `targets`, `regulates`, `mitigates`, `revises`) are objects in their own right—carrying timestamps, provenance, and confidence—rather than bare unlabeled pointers.
2. **Sighting Objects (`sighting`):** Observing an entity in a new article or feed does *not* mutate the entity node; it appends a **Sighting** recording *who* observed *what*, *when*, and a pointer to the raw evidence. Counting distinct independent sightings over time cleanly measures momentum without corrupting entity identity.
3. **Explicit Confidence (0–100) on every assertion:** Distinguishes a deterministic `CVE` match (`confidence = 100`) from a local-embedding semantic link (`confidence = 72`) or an LLM-proposed storyline link (`confidence = 65`).

---

## Part II — The Decision Science Perspective

### 1. Endsley's Three-Level Model of Situation Awareness (1995)

Mica Endsley's foundational paper—*"Toward a Theory of Situation Awareness in Dynamic Systems"* (*Human Factors*, 37(1), 32–64, 1995)—defines Situation Awareness (SA) across three hierarchical cognitive levels:

1. **Level 1 — Perception:** Detecting the status, attributes, and dynamics of relevant elements in the environment (e.g., *a new BIS rule published, a CVE added to KEV, 12 articles crawled*).
2. **Level 2 — Comprehension:** Integrating disjointed Level 1 elements to understand their combined significance relative to the user's goals (e.g., *this BIS rule amends export controls on the exact equipment maker whose revenue dropped in its last 10-Q and which two Asian trade outlets flagged this morning*).
3. **Level 3 — Projection:** Anticipating near-term future states and branch points (e.g., *with active exploitation confirmed by CISA KEV and a 21-day federal remediation deadline, enterprise patching pressure and disclosure filings are likely next*).

Endsley showed that **overloading users with more Level 1 data actively degrades Level 2 and Level 3 SA** because human working memory is strictly bounded. A system that dumps 5 new primary feeds into the existing article stream increases Level 1 volume while *reducing* comprehension. Connecting primary records to existing storylines and entities directly serves Level 2 comprehension without adding raw feed clutter.

---

### 2. Value of Information (VoI) and Diagnosticity Over Volume

Ronald A. Howard's *"Information Value Theory"* (*IEEE Transactions on Systems Science and Cybernetics*, 1966) formalized the **Expected Value of Information (EVPI / EVSI)**: a piece of information has value *only* to the extent that it can shift a decision-maker's probability distribution enough to alter a decision or action.

In empirical geopolitical forecasting, Barbara Mellers, Philip Tetlock, and colleagues (*"Psychological Strategies for Winning a Geopolitical Forecasting Tournament," Psychological Science*, 2014; IARPA ACE / Good Judgment Project) proved what distinguishes top-performing "superforecasters" from ordinary news consumers:
- They anchor on **outside-view base rates** before reacting to breaking headlines.
- They make **frequent, small, calibrated belief updates** in response to *diagnostic* evidence—while ignoring high-volume, low-diagnosticity chatter.
- They separate **tracking open questions** from **storytelling**.

**Design implication:** Mainstream news ranking (cluster size × velocity) optimizes for *salience/attention*, not *Value of Information*. A single primary regulatory filing (`Federal Register` Rule) or a single active-exploitation confirmation (`CISA KEV`) often has **higher VoI** than 80 news articles debating an unconfirmed rumor. A knowledge graph that weights edges and storylines by **source tier × novelty × cross-stream convergence** surfaces genuinely high-VoI developments early.

---

### 3. Visual Analytics: Why Hairballs Fail and Faceted Timelines Win

A recurring trap in knowledge-graph projects is defaulting to a force-directed node-link visualization ("the graph view"). Information visualization science is unusually unanimous on this failure mode:

- **Tamara Munzner** (*Visualization Analysis and Design*, CRC Press, 2014, Ch. 9) demonstrates that dense node-link diagrams quickly collapse into unreadable **"hairballs"** once a graph exceeds a few dozen nodes and overlapping edges, obscuring temporal order, provenance, and hierarchy.
- **Ben Shneiderman** (*"The Eyes Have It,"* 1996) established the **Visual Information-Seeking Mantra**: *Overview first, zoom and filter, details-on-demand*. Users need a clean entry overview (a ranked list of active storylines or entities), targeted filters (by beat, source tier, or time), and drill-down dossiers—not an undifferentiated canvas of 10,000 nodes.
- **Matthew Brehmer et al.** (*"Timelines Revisited: A Design Space and Considerations for Expressive Storytelling," IEEE TVCG*, 2017—surveying 263 timelines alongside Munzner) showed that **faceted, linear chronological timelines**—where parallel tracks share a unified time axis—are far superior for communicating how parallel streams interact over time.

> [!TIP]
> **The optimal UI idiom for an evolving intelligence graph is a Two-Track Storyline Dossier**, not a force-directed canvas:
> - **Unified vertical time axis** (chronological spine)
> - **Left track:** Authoritative primary records (`CISA KEV`, `GHSA`, `Federal Register`, `WHO DON`, `CDC HAN`, `openFDA`, `SEC EDGAR`)
> - **Right track:** Press momentum (`Under the Radar` first-seen → `Main Stories` clusters → `Daily Recaps`)
> - **Header & footer entity chips:** Clickable pivot badges (`CVE-*`, `Company/CIK`, `Agency`, `Related Storyline`) enabling graph traversal in clean editorial HTML without hairball layouts.

---

## Part III — The Information Science & Knowledge Representation Perspective

### 1. Topic Detection and Tracking (TDT)

The formal Information Retrieval foundation for continuous news organization is DARPA/NIST's **Topic Detection and Tracking (TDT)** program, synthesized by James Allan in *Topic Detection and Tracking: Event-based Information Organization* (Kluwer/Springer, 2002). TDT decomposes streaming event intelligence into distinct, measurable tasks:

1. **First Story Detection (FSD):** Identifying the *earliest* document describing a genuinely new event with zero prior examples (directly analogous to `Under the Radar` discovery + `public_feeds.db` `first_seen_at`).
2. **Story Link Detection (SLD):** Given two items from different times or sources, deciding whether they belong to the same underlying event or developing storyline.
3. **Topic Tracking:** Following an established event or storyline forward as new developments arrive across days or weeks (directly analogous to `briefing_threads` and persistent storylines).

A classic TDT finding directly relevant to GDELT Monitor: **event vocabulary drifts over time** (early coverage of an outbreak or export rule uses technical terms; later mainstream coverage uses political framing). Linking strictly by surface lexical overlap misses cross-stage evolution; combining **exact entity anchors** (`CVE`, `CIK`, agency) with **dense embeddings** bridges vocabulary drift without sacrificing precision.

---

### 2. Source Dependence and Truth Discovery (Dong et al., VLDB 2009)

In *"Integrating Conflicting Data: The Role of Source Dependence"* (Xin Luna Dong, Laure Berti-Equille, & Divesh Srivastava, *PVLDB*, 2009), the authors proved mathematically that naive majority voting fails across web sources because of **copying**: when 30 outlets copy a wire story or mirror an upstream database, they represent **one dependent observation**, not 30 independent confirmations.

Their Bayesian truth-discovery framework jointly estimates:
- **Source independence** (detecting copiers by shared phrasing/errors), and
- **Source accuracy** (weighting independent, high-precision sources above dependent mirrors).

**Validation of existing design & next step:** GDELT Monitor's `wire_fingerprint.py` (`estimated_original_reports`) already operationalizes copy-discounting within GDELT clusters. Extending this principle across the knowledge graph means treating a **primary registry record + 1 independent press report** as *stronger cross-modal corroboration* than 20 syndicated press rewrites alone, while explicitly flagging `securityfocus.com` mirrors of NVD/KEV as dependent copies rather than independent news.

---

### 3. Bitemporal Modeling (Snodgrass) + Provenance (W3C PROV-O)

Two standards from database theory and the Semantic Web solve the hardest engineering bugs in evolving graphs—**retroactive edits, crawl lag, and auditability**:

#### A. Bitemporal Data Modeling (Richard Snodgrass)
Every fact or edge in a dynamic monitor lives on **two orthogonal timelines**:
- **Valid Time ($T_{\text{valid}}$):** When the event or relationship occurred or held true in the real world (e.g., `published_at`, SEC `period_end`, CISA `dateAdded`, Federal Register `publication_date`).
- **Transaction / Observation Time ($T_{\text{tx}}$):** When the system first observed, recorded, or invalidated that record in its database (`first_seen_at`, `crawled_at`, `invalidated_at`).

Bitemporality makes two essential queries trivial and bug-free:
1. *"What actually happened on December 20?"* (query by **Valid Time** — prevents a recrawled 2024 article from posing as breaking news).
2. *"What did GDELT Monitor know at 09:00 UTC on December 25, and what changed since?"* (query by **Transaction Time** — enables honest replay, briefings continuity, and lag measurement).

#### B. W3C PROV-O (Provenance Ontology)
The W3C **PROV-O** recommendation models lineage with three core primitives:
- **`prov:Entity`:** Any data artifact (a raw `feed_item`, a GDELT cluster, a derived edge, a briefing).
- **`prov:Activity`:** The deterministic job or model run that produced it (`public_feeds_ingest`, `graph_derive`, `radar_editorial`), recording exact code version, model name, and parameters.
- **`prov:Agent`:** The originating authority or pipeline (`CISA`, `BIS`, `GDELT`, `gpt-oss-120b`).

Every derived graph edge (`Entity A —[rel]→ Entity B`) carries a `prov:wasDerivedFrom` pointer to the immutable source record(s) and `Activity` that justified it. If a linking rule or prompt is later improved, only the derived layer is regenerated—raw records remain untouched.

---

### 4. Event-Centric Ontologies: Simple Event Model (SEM) & EventKG

Traditional entity-only knowledge graphs struggle with news because facts change rapidly and involve n-ary participants (who did what to whom, where, when, under what authority). Willem Robert van Hage et al. (*"Design and use of the Simple Event Model (SEM)," Journal of Web Semantics*, 2011) and Simon Gottschalk & Elena Demidova (**EventKG**, 2018) established the **event-centric** pattern:

- Treat **Events** as first-class nodes with four lightweight facets: **Actor**, **Place**, **Time**, and **Type**—using *minimal semantic commitment* (avoiding brittle, overly rigid schemas that break when a new domain is added).
- Attach **Role/Viewpoint qualifiers** so conflicting statements from different sources (e.g., an agency's formal notice vs. a company's rebuttal) coexist in the graph with explicit attribution rather than overwriting one another.

---

### 5. Modern LLM Knowledge Graphs: GraphRAG (2024) vs. Zep / Graphiti (2025)

Recent LLM research illustrates both the frontier and the practical traps of automated graph construction:

| System | Core Architecture | Strengths | Failure Modes / Cost Traps for a \$30/mo Fleet |
|---|---|---|---|
| **Microsoft GraphRAG** (Edge et al., 2024) | LLM extracts entities + relations from every document chunk → Leiden community detection → hierarchical map-reduce summaries | Strong at global corpus-wide synthesis across static archives | **Prohibitively expensive** on streaming news (LLM extraction over hundreds of thousands of articles), static rebuilds, prone to entity fragmentation (*"BIS"* vs. *"Bureau of Industry and Security"* vs. *"Commerce Dept."*). |
| **Zep / Graphiti** (Rasmussen, 2025) | Three-tier temporal graph: **Episodic** (raw inputs) → **Semantic** (extracted entities/facts with `valid_at` / `invalid_at` bitemporal intervals) → **Community** (clusters/themes), updated incrementally | Handles evolving facts cleanly via edge invalidation instead of overwriting; strong temporal recall | Still relies heavily on LLM calls for entity/edge extraction on every episode; without deterministic entity resolution, noisy press streams create spurious edges. |

> [!CAUTION]
> **Key engineering takeaway:** Running pure LLM triple extraction across GDELT's ~100,000+ daily articles would blow through a \$30/month LLM ceiling in hours and flood the graph with duplicate/hallucinated nodes. The disciplined architecture—proven by OBP, STIX 2.1, SEM, and Zep's episodic/semantic split—is **Deterministic-Anchor First, Local-Embedding Second, Bounded-LLM Last**.

---

## Part IV — Concrete Architectural Blueprint for GDELT Monitor

Synthesizing all three disciplines yields a lightweight, zero-bloat, SQLite-backed **Derived Knowledge Graph (`data/knowledge_graph.db`)** that respects every operational constraint on `rainbow-boi` (no DuckDB write contention, local GPU embeddings free via Ollama, <\$1–2/month incremental LLM budget).

```mermaid
flowchart LR
    subgraph Raw["Layer 1: Immutable Episodic Stores (Already Built)"]
        G["gdelt.duckdb (Press Clusters & GAL)"]
        P["public_feeds.db (CISA KEV, FedReg, WHO, GHSA, CDC)"]
        S["sec.db (SEC EDGAR 10-K / 10-Q / CIKs)"]
        F["openFDA (Recalls & 510k)"]
        U["users.db (Now, Daily, Radar, Threads)"]
    end

    subgraph Derive["Layer 2: Derived Graph Builder (graph_derive.py)"]
        T1["Tier 1: Exact ID Linking (CVE, CIK, Agency, Package) - Confidence 100"]
        T2["Tier 2: Local GPU Embeddings (nomic-embed-text + FAISS) - Confidence 70-85"]
        T3["Tier 3: Bounded Storyline Synthesis (Periodic LLM over Active Threads Only)"]
    end

    subgraph KG["Layer 3: Derived SQLite Graph (data/knowledge_graph.db)"]
        N["nodes (Entity, Event, PrimaryRecord, Storyline)"]
        E["edges (Bitemporal valid_at/invalid_at + PROV + Confidence)"]
        SI["sightings (Append-only Observations + Source Tier A-F)"]
    end

    subgraph UI["Layer 4: Future Reader Surfaces (Not Built Yet)"]
        D["Two-Track Storyline Dossier (Primary Records vs. Press Momentum)"]
        EP["Entity Pages (/cve/..., /agency/bis, /company/cik)"]
        IW["Signposts & Escalation Alerts (KEV -> Press, Rule -> Filing)"]
    end

    G --> T1 & T2
    P --> T1 & T2
    S --> T1
    F --> T1
    U --> T2 & T3
    T1 & T2 & T3 --> N & E & SI
    N & E & SI --> D & EP & IW
```

### Minimal Schema Design (`data/knowledge_graph.db`)

Only four core tables are needed—mirroring **OBP**, **STIX 2.1**, **SEM**, **PROV-O**, and **Snodgrass bitemporality**:

1. **`nodes`**: `(node_id PK, kind ['entity'|'primary_record'|'event'|'storyline'], subtype ['cve'|'cik'|'agency'|'package'|'pathogen'|...], canonical_name, aliases_json, source_reliability ['A'..'F'], valid_from, valid_to, first_seen_at, last_seen_at, ref_store, ref_id)`
2. **`edges`**: `(edge_id PK, src_node_id, dst_node_id, relation ['mentions'|'corroborates'|'escalates'|'regulates'|'affects_company'|'part_of_storyline'|'supersedes'], confidence INTEGER 0..100, method ['exact_id'|'embedding'|'llm_verified'], valid_from, valid_to, first_seen_at, invalidated_at, prov_activity, prov_evidence_json)`
3. **`sightings`**: `(sighting_id PK, node_id, source_store, source_id, source_reliability, observed_at, published_at, snippet, url)` — append-only observation log (STIX 2.1 `sighting` pattern).
4. **`storyline_state`**: `(storyline_id PK, topic_id, title, stage ['emerging'|'escalating'|'mainstream'|'ongoing'|'quiet'], primary_record_count, independent_press_count, open_questions_json, updated_at)` — tracks lifecycle arcs cleanly without overwriting historical sightings.

### Recommended Phased Study-and-Experiment Path

Before touching any frontend template, validate the graph empirically on real data:

1. **Phase 0 — 7-Day Passive Observation & Overlap Audit (Zero Cost):**
   Let `GDELT-PublicFeeds` accumulate 7–10 days of `public_feeds.db` alongside `gdelt.duckdb` and `sec.db`. Then run a read-only Python join script measuring:
   - How many `cisa_kev` / `ghsa` `cve_id`s appear in GDELT `gal` (and what is the median lead/lag time between primary advisory and press pickup?).
   - How many `federal_register` BIS/FDA/USTR rules match `sec.db` companies or GDELT clusters via local `nomic-embed-text` cosine similarity?
   - How many `who_don` / `cdc_han` alerts align with `public-health` Main Stories or Under the Radar picks?
2. **Phase 1 — Deterministic Exact-ID Graph (`Tier 1`, Zero LLM):**
   Build `pipeline/graph_derive.py` using only `confidence = 100` deterministic links (`CVE` joins, `CIK` / FDA firm joins, official agency anchors) with full PROV-O lineage and bitemporal timestamps.
3. **Phase 2 — Local Semantic Linking (`Tier 2`, Zero API Cost):**
   Embed `public_feeds.db` items on `rainbow-boi`'s local Ollama GPU (`nomic-embed-text:v1.5`) and calibrate a high-precision cosine threshold + temporal window (`±7 days`) for `primary_record ↔ gdelt_cluster` candidate edges, evaluated against a small hand-labeled gold set (following the `pill_eval` discipline).
4. **Phase 3 — Storyline Lifecycle & Two-Track Dossier UI:**
   Once precision is verified empirically, surface the derived graph through **Storyline Dossiers** (left track: official records; right track: press momentum) and **Entity Pivot Chips**—never an unreadable hairball.

---

## Part V — Solving Temporality: Separating Event Time, Publication Time, Discovery Time, and Coverage Waves

A persistent failure mode in news intelligence—even after fixing crawl-window bugs, staleness filters, and server-owned temporal labels—is the **"yesterday's event stamped `NEW` today"** problem. Understanding why this persists requires decomposing a single story into **four distinct timestamps**:

| Timestamp | Formal Name | Meaning | Current Status in GDELT Monitor |
|---|---|---|---|
| **$T_{\text{occurred}}$** | Event / Valid Time (Snodgrass) | When the underlying real-world event actually happened (*"on Tuesday"*, *"Dec 23"*) | **Not extracted** for press clusters; authoritative only in primary registries (`public_feeds.db`, `sec.db`, `openFDA`). |
| **$T_{\text{published}}$** | Document Creation Time (DCT) | When an outlet published its article | Unreliable in GDELT `gal.published_at` (forged/lagged); checked via HTML `<meta>` only for 1-source singletons (`article_freshness.py`). |
| **$T_{\text{crawled}}$** | Observation / Discovery Time (`clusters.first_seen`) | When GDELT first crawled a member of that *cluster* | Used by `briefing_evidence.py::temporal_label()` as a proxy for $T_{\text{occurred}}$. |
| **$T_{\text{coverage}}$** | Coverage Wave Time (`clusters.latest_seen`) | Outlets continuing to report, analyze, or syndicate the story today | Drives inclusion in the 24h candidate pool. |

### Why `first_seen >= window_start` Still Mislabels Stories

In `dashboard/briefing_evidence.py`, `temporal_label()` stamps a story `BROKE_IN_WINDOW` (`NEW`) whenever `cluster.first_seen >= window_start`. Even when that check works as coded, three structural mechanisms produce misleading temporality:

1. **Rolling 24h windows cross calendar "yesterday":** At 20:00 local time, an event from 22:00 yesterday satisfies `first_seen >= now - 24h` and receives a `NEW` badge—clashing with the reader's calendar intuition.
2. **Cluster-split amnesia (TDT vocabulary drift):** When day-2 coverage shifts framing (e.g., *"US signs chip export bill"* on Day 1 → *"Beijing slams chip bill"* or *"Chip stocks react"* on Day 2), embedding clustering spawns a **new cluster** whose `first_seen` is today, erasing the event's Day 1 origin.
3. **Unresolved relative temporal expressions in text:** News snippets routinely state $T_{\text{occurred}}$ explicitly (*"yesterday"*, *"on Tuesday"*, *"on 18 December"*, *"last week's strike"*), yet nothing resolves those expressions against the article's Document Creation Time (DCT).

### The Authoritative NLP & Knowledge-Graph Solution

In computational linguistics and temporal information retrieval, event-time grounding is formalized by **TimeML / ISO-TimeML (ISO 24617-1)** (*Pustejovsky et al., 2003*), which introduces the **TIMEX3** standard for anchoring event predicates to normalized dates/durations, and operationalized by DCT-anchored taggers such as **HeidelTime** (*Strötgen & Gertz, 2010*).

Combining **TimeML/TIMEX3**, **Snodgrass bitemporality**, and the **OBP Storyline Graph** solves temporality through a four-layer hierarchy (strongest signal wins):

1. **Primary-Record Pinning (Deterministic, Highest Authority):** Whenever a press cluster links in `knowledge_graph.db` to a primary record (`CISA KEV dateAdded`, `Federal Register publication_date`, `WHO DON PublicationDate`, `SEC filing_date`), that primary record pins $T_{\text{occurred}}$ deterministically. Press articles discussing a Dec 22 BIS rule on Dec 25 are immediately known to be **3-day-lag press coverage of a Dec 22 action**, never "breaking today."
2. **Consolidation-Time Event Date & Coverage Role Extraction (Zero Extra LLM Calls):** The existing consolidation stage in `briefing_evidence.py` already inspects 8 member snippets × 600 chars with their timestamps. Extending its structured JSON output with two fields—`event_date` (ISO date resolved against DCT, plus verbatim `event_date_evidence` phrase) and `coverage_role` (`new_event` | `reaction_followup` | `ongoing_process`)—lets server-owned `temporal_label()` compare **both** $T_{\text{occurred}}$ and `first_seen`.
3. **Storyline-Level Inheritance (Eliminates Cluster-Split Amnesia):** When a Day-2 reaction cluster attaches to an existing persistent Storyline in `knowledge_graph.db`, it inherits `storyline.first_occurred_at` and is classified as a **Follow-up / Reaction** rather than a brand-new event.
4. **Calendar-Faithful Reader Labels:** Replace the overloaded `NEW` / `ONGOING` binary with reader-local calendar badges: **`Today`** (occurred today), **`Yesterday · still in coverage`** (occurred yesterday, active press wave today), and **`<Date> · new reaction`** (older event with a concrete new development today).

---

## Annotated Study & Reading List

Grouped in recommended study order so you can go deep on each pillar:

### Intelligence Community Tradecraft & Architecture
1. **Richards J. Heuer Jr. (1999)** — *Psychology of Intelligence Analysis*, Center for the Study of Intelligence, CIA. *(Foundational text on cognitive bias, anchoring, and mental models in analysis; freely available PDF from cia.gov.)*
2. **Peter Pirolli & Stuart Card (2005)** — *"The Sensemaking Process and Leverage Points for Analyst Technology as Identified Through Cognitive Task Analysis,"* Proc. International Conference on Intelligence Analysis. *(The canonical two-loop model of foraging vs. sensemaking.)*
3. **ODNI — ICD 203 (*Analytic Standards*) & ICD 206 (*Sourcing Requirements for Disseminated Analytic Products*, incl. ICS 206-01 for PAI/OSINT)**, Office of the Director of National Intelligence. *(Authoritative U.S. IC standards for uncertainty calibration, transparency, and open-source citation.)*
4. **NATO STANAG 2511 / AJP-2.1** — *Allied Joint Doctrine for Intelligence Procedures* (The Admiralty Source/Information Evaluation Matrix, A1–F6). *(The cleanest mental model for separating source reliability from claim corroboration.)*
5. **Patrick Biltgen & Stephen Ryan (2015/2016)** — *Activity-Based Intelligence: Principles and Applications*, Artech House (alongside DIA's Object-Based Production literature). *(Best practitioner treatise on shifting from document silos to object- and activity-centric multi-source fusion.)*
6. **Richards J. Heuer Jr. & Randolph H. Pherson** — *Structured Analytic Techniques for Intelligence Analysis* (CQ Press). *(Practical playbook for Chronologies, Indicators & Warnings, ACH, and Key Assumptions Checks.)*
7. **Sergio Caltagirone, Andrew Pendergast, & Christopher Betz (2013)** — *The Diamond Model of Intrusion Analysis*; and **OASIS STIX 2.1 Specification** (Domain Objects, Relationship Objects, Sightings, Confidence). *(Concrete schema blueprint for temporal observations and confidence-scored edges.)*

### Decision Science & Visual Analytics
8. **Mica R. Endsley (1995)** — *"Toward a Theory of Situation Awareness in Dynamic Systems,"* *Human Factors*, 37(1), 32–64. *(Level 1 Perception / Level 2 Comprehension / Level 3 Projection and why data overload degrades awareness.)*
9. **Ronald A. Howard (1966)** — *"Information Value Theory,"* *IEEE Transactions on Systems Science and Cybernetics*, 2(1), 22–26. *(Formal foundation of Value of Information: only decision-relevant uncertainty reduction justifies attention or spend.)*
10. **Barbara Mellers, Philip Tetlock, et al. (2014)** — *"Psychological Strategies for Winning a Geopolitical Forecasting Tournament,"* *Psychological Science* (IARPA ACE / Good Judgment Project). *(Empirical evidence on calibrated incremental updating and base-rate thinking.)*
11. **Tamara Munzner (2014)** — *Visualization Analysis and Design*, CRC Press (especially Ch. 9 on network hairballs and visual channels). *(Essential guide to choosing visual idioms that actually support analytical tasks.)*
12. **Matthew Brehmer, Bongshin Lee, Benjamin Bach, Nathalie Henry Riche, & Tamara Munzner (2017)** — *"Timelines Revisited: A Design Space and Considerations for Expressive Storytelling,"* *IEEE Transactions on Visualization and Computer Graphics (TVCG)*. *(Design space for multi-track narrative timelines.)*

### Information Science, Provenance & Temporal Knowledge Graphs
13. **James Allan, Ed. (2002)** — *Topic Detection and Tracking: Event-based Information Organization*, Kluwer Academic Publishers / Springer. *(Foundational IR science of First Story Detection, Story Link Detection, and Topic Tracking.)*
14. **Xin Luna Dong, Laure Berti-Equille, & Divesh Srivastava (2009)** — *"Integrating Conflicting Data: The Role of Source Dependence,"* *Proceedings of the VLDB Endowment (PVLDB)*. *(Formal proof and algorithm for discounting copied/syndicated sources in multi-source fusion.)*
15. **Richard T. Snodgrass (1999)** — *Developing Time-Oriented Database Applications in SQL*, Morgan Kaufmann; paired with **W3C PROV-O** (*The PROV Ontology*, W3C Recommendation). *(Canonical reference for bitemporal valid-time vs. transaction-time modeling and formal data lineage.)*
16. **Willem Robert van Hage et al. (2011)** — *"Design and use of the Simple Event Model (SEM),"* *Journal of Web Semantics*; and **Simon Gottschalk & Elena Demidova (2018)** — *EventKG*. *(Lightweight event-centric graph modeling with minimal semantic commitment.)*
17. **Darren Edge et al. (Microsoft Research, 2024)** — *"From Local to Global: A Graph RAG Approach to Query-Focused Summarization"*; and **Preston Rasmussen et al. (2025)** — *"Zep: A Temporal Knowledge Graph Architecture for Agent Memory"* (Graphiti). *(Modern LLM-graph paradigms—essential for understanding both bitemporal episodic/semantic layering and where pure-LLM extraction becomes cost- or precision-prohibitive.)*
18. **James Pustejovsky et al. (2003)** — *"TimeML: Robust Specification of Event and Temporal Expressions in Text"* (AQUAINT; standardized as ISO-TimeML / ISO 24617-1, introducing **TIMEX3**). *(Foundational specification for separating event occurrence time from document creation time and ordering events chronologically.)*
19. **Jannik Strötgen & Michael Gertz (2010)** — *"HeidelTime: High Quality Rule-Based Extraction and Normalization of Temporal Expressions,"* SemEval-2010 / University of Heidelberg. *(Canonical DCT-anchored temporal tagger for resolving relative news expressions like "yesterday" or "on Tuesday" into ISO dates.)*
