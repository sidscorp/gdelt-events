"""Story-aware Now briefing enrichment & strict validation (Milestone C).

Controlled by environment variables (safe defaults: disabled):
  * ``GDELT_STORY_CONTEXT_MODE=off|shadow|on`` (default ``off``)
  * ``GDELT_STORY_CONTEXT_VIEWS=global,public-health`` (default ``global,public-health``)
  * ``GDELT_STORY_CONTEXT_LLM=0|1`` (default ``0`` — deterministic safe phrasing
    with zero extra LLM calls; set ``1`` to enable one bounded rewrite batch for
    affected stories only)

Design guarantees:
  * ``briefing_cache.briefing`` ALWAYS stores the untouched baseline briefing.
  * Validated enrichments are stored in ``story_memory.db::story_context_sidecar``
    keyed strictly by ``edition_digest`` (SHA-256 of the baseline briefing).
  * In ``shadow`` mode, reader responses, public APIs, cache prose, RSS, and
    social inputs never change; comparison records stay private in the sidecar.
  * In ``on`` mode, read paths check ``edition_digest`` before serving enriched
    prose — flipping ``GDELT_STORY_CONTEXT_MODE=off`` immediately restores plain
    baseline output even on warm caches.
  * Never accepts raw URLs, raw HTML, invented citations, or unsupported status
    shifts from any model output. Every internal ``/event/<cluster_id>`` URL is
    constructed server-side from validated cluster IDs only.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from pipeline import story_memory as sm

DEFAULT_MODE = "off"
DEFAULT_VIEWS = "global,public-health"
MAX_LINKS_PER_STORY = 2
MAX_CONTEXT_SENTENCE_CHARS = 260

_VALID_MODES = {"off", "shadow", "on"}
_RAW_URL_RE = re.compile(r"https?://|javascript:|data:|//", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[a-zA-Z!/][^>]*>")
_CITE_BRACKET_RE = re.compile(r"\[\d+\]")
_INTERNAL_MD_LINK_RE = re.compile(
    r"\[([^\]\n]+)\]\(/event/(c[0-9a-fA-F]{6,32})(?:\?from=[a-z0-9-]+)?\)"
)
_NUM_RE = re.compile(r"\b\d[\d,.]*\b")
_BREACH_RE = re.compile(r"\b(?:breach(?:ed|es)?|violat(?:ed|es|ion|ions)|broke the (?:truce|ceasefire))\b", re.I)
_SIGNED_RE = re.compile(r"\b(?:signed into law|enacted|now law|took effect)\b", re.I)
_CONVICTED_RE = re.compile(r"\b(?:convicted|sentenced|found guilty)\b", re.I)


def _file_config() -> dict:
    """Optional runtime config at DATA_DIR/.story_context.json (subordinate to env vars).

    Allows clean per-instance mode toggles and instant zero-restart rollback on
    Windows scheduled tasks that launch serve.py directly without wrapper env vars.
    """
    try:
        from _paths import DATA_DIR
        cfg_path = Path(DATA_DIR) / ".story_context.json"
        if not cfg_path.exists():
            return {}
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_mode() -> str:
    env_val = os.environ.get("GDELT_STORY_CONTEXT_MODE")
    if env_val is not None and env_val.strip():
        raw = env_val.strip().lower()
    else:
        raw = str(_file_config().get("mode") or DEFAULT_MODE).strip().lower()
    return raw if raw in _VALID_MODES else "off"


def get_enabled_views() -> set[str]:
    env_val = os.environ.get("GDELT_STORY_CONTEXT_VIEWS")
    if env_val is not None:
        return {sm.normalize_view(part) for part in env_val.split(",") if part.strip()}
    cfg_views = _file_config().get("views")
    if isinstance(cfg_views, list) and cfg_views:
        return {sm.normalize_view(str(v)) for v in cfg_views if str(v).strip()}
    if isinstance(cfg_views, str) and cfg_views.strip():
        return {sm.normalize_view(part) for part in cfg_views.split(",") if part.strip()}
    return {sm.normalize_view(part) for part in DEFAULT_VIEWS.split(",") if part.strip()}


def is_view_enabled(view_id: str | None) -> tuple[str, bool]:
    mode = get_mode()
    if mode == "off":
        return "off", False
    cview = sm.normalize_view(view_id)
    return mode, cview in get_enabled_views()


def should_serve_enriched(view_id: str | None) -> bool:
    mode, enabled = is_view_enabled(view_id)
    return mode == "on" and enabled


def strip_internal_links(text: str | None) -> str:
    """Convert internal ``[anchor](/event/cid)`` links to plain anchor text for RSS/plain text."""
    return _INTERNAL_MD_LINK_RE.sub(r"\1", text or "")


def _fmt_short_date(iso_date: str | None) -> str:
    if not iso_date or not re.match(r"^\d{4}-\d{2}-\d{2}", iso_date):
        return ""
    try:
        dt = datetime.strptime(iso_date[:10], "%Y-%m-%d")
        return f"{dt.strftime('%b')} {dt.day}"
    except ValueError:
        return ""


def _anchor_text_for_link(link: dict, max_len: int = 62) -> str:
    """Build a crisp, safe descriptive anchor label from verified event metadata."""
    title = sm._sanitize_anchor_title(link.get("dst_title") or "", max_len=max_len)
    if not title:
        title = link.get("forward_label") or "earlier event"
    return title


def _deterministic_context_sentence(
    accepted: list[dict], *, from_view: str | None = None
) -> tuple[str, list[dict]]:
    """Build one concise, strictly verified context sentence with <=2 /event/ links."""
    chosen = accepted[:MAX_LINKS_PER_STORY]
    if not chosen:
        return "", []

    from_suffix = ""
    if from_view and from_view != "global" and re.match(r"^[a-z0-9-]+$", from_view):
        from_suffix = f"?from={from_view}"

    link_specs: list[dict] = []
    parts: list[str] = []
    for item in chosen:
        cid = sm.validate_cluster_id(item.get("dst_cluster_id"))
        if not cid:
            continue
        anchor = _anchor_text_for_link(item)
        url = f"/event/{cid}{from_suffix}"
        d_lbl = _fmt_short_date(item.get("dst_date"))
        date_suffix = f" ({d_lbl})" if d_lbl else ""
        parts.append(f"[{anchor}]({url}){date_suffix}")
        link_specs.append({
            "cluster_id": cid,
            "anchor_text": anchor,
            "url": url,
            "relation": item.get("relation") or "related_background",
            "forward_label": item.get("forward_label") or "Related background",
            "prior_date": item.get("dst_date"),
            "attribution": item.get("attribution") or "earlier_reporting",
        })

    if not parts:
        return "", []

    primary_rel = link_specs[0]["relation"]
    if len(parts) == 1:
        if primary_rel == "changed_action":
            sentence = f"Earlier reporting covered {parts[0]}."
        elif primary_rel == "added_consequence":
            sentence = f"Follows earlier reporting on {parts[0]}."
        else:
            sentence = f"Related earlier coverage: {parts[0]}."
    else:
        sentence = f"Earlier coverage includes {parts[0]} and {parts[1]}."

    return sentence, link_specs


def validate_context_sentence(
    sentence: str,
    story: dict,
    allowed_links: list[dict],
) -> tuple[bool, str | None]:
    """Strictly validate an enrichment sentence before weaving it into prose.

    Rejects raw URLs, raw HTML, invented citation markers, unapproved /event/ IDs,
    forbidden legal/diplomatic certainty shifts, and ungrounded numbers.
    """
    s = (sentence or "").strip()
    if not s:
        return False, "empty_sentence"
    if len(s) > MAX_CONTEXT_SENTENCE_CHARS:
        return False, "too_long"
    if _RAW_URL_RE.search(s):
        return False, "raw_url_forbidden"
    if _HTML_TAG_RE.search(s):
        return False, "raw_html_forbidden"
    if _CITE_BRACKET_RE.search(s):
        return False, "invented_citation_marker"

    allowed_cids = {sm.validate_cluster_id(l.get("cluster_id")) for l in allowed_links}
    allowed_cids.discard(None)
    found_links = _INTERNAL_MD_LINK_RE.findall(s)
    if not found_links:
        return False, "no_verified_event_link"
    if len(found_links) > MAX_LINKS_PER_STORY:
        return False, "too_many_links"
    for anchor, cid in found_links:
        if cid not in allowed_cids:
            return False, f"unapproved_cluster_id:{cid}"
        if not anchor.strip():
            return False, "empty_anchor"

    # Strip link targets before checking prose content
    plain = strip_internal_links(s)
    cur_text = f"{story.get('title') or ''} {story.get('description') or ''}"
    prior_text = " ".join(
        f"{l.get('anchor_text') or ''} {l.get('dst_title') or ''} {l.get('prior_date') or ''}"
        for l in allowed_links
    )
    allowed_corpus = f"{cur_text} {prior_text}"

    # Certainty / legal-status shift guards
    if _BREACH_RE.search(plain) and not _BREACH_RE.search(allowed_corpus):
        return False, "unsupported_breach_claim"
    if _SIGNED_RE.search(plain) and not _SIGNED_RE.search(allowed_corpus):
        return False, "unsupported_signed_claim"
    if _CONVICTED_RE.search(plain) and not _CONVICTED_RE.search(allowed_corpus):
        return False, "unsupported_conviction_claim"

    # Reject invented numbers (e.g. fabricated death deltas like 6,959 -> +41)
    allowed_nums = {n.replace(",", "") for n in _NUM_RE.findall(allowed_corpus)}
    # Allow day-of-month numbers 1..31 from dates
    allowed_nums |= {str(d) for d in range(1, 32)}
    for num in _NUM_RE.findall(plain):
        if num.replace(",", "") not in allowed_nums:
            return False, f"unsupported_number:{num}"

    return True, None


def _optional_llm_rewrite_batch(
    eligible_items: list[dict],
    chat: Callable,
) -> tuple[dict[int, str], dict]:
    """Optional single bounded LLM rewrite batch for affected stories only.

    Uses opaque keys (E1, E2) so the model can NEVER emit raw URLs or cluster IDs.
    Returns ``({story_n: rendered_sentence}, usage_dict)``.
    """
    if not eligible_items or chat is None:
        return {}, {"calls": 0, "tokens_in": 0, "tokens_out": 0}

    prompt_blocks = []
    key_map_by_story: dict[int, dict[str, dict]] = {}
    for item in eligible_items:
        n = item["n"]
        kmap: dict[str, dict] = {}
        ev_lines = []
        for idx, lk in enumerate(item["links"], 1):
            key = f"E{idx}"
            kmap[key] = lk
            d_lbl = _fmt_short_date(lk.get("prior_date"))
            ev_lines.append(
                f"  - {key}: title={lk['anchor_text']!r}, date={d_lbl or 'unknown'}, "
                f"relation={lk['relation']}, attribution={lk['attribution']}"
            )
        key_map_by_story[n] = kmap
        prompt_blocks.append(
            f"STORY {n}:\n"
            f"  Current headline: {item['story'].get('title') or ''}\n"
            f"  Allowed prior events (use ONLY these opaque tokens like {{{{E1}}}}):\n"
            + "\n".join(ev_lines)
        )

    prompt = (
        "Write at most ONE concise historical-context sentence (<=180 chars) per story below "
        "connecting today's coverage to the allowed prior event(s).\n"
        "HARD RULES:\n"
        "1. Refer to each prior event ONLY with its opaque token {{E1}} or {{E2}} — never write URLs, HTML, or [N] citations.\n"
        "2. Never invent facts, numbers, deltas, causes, or legal/diplomatic status changes (e.g., never turn a proposal into an agreement or a post-expiry event into a breach).\n"
        "3. Never claim an earlier briefing 'said' something unless attribution is 'published_edition'; otherwise use neutral wording like 'Earlier reporting'.\n"
        "4. Return ONLY a JSON array: [{\"id\": <int>, \"sentence\": \"...\"}].\n\n"
        + "\n\n".join(prompt_blocks)
    )
    try:
        raw, usage = chat(prompt, max_tokens=900, temperature=0.1)
    except Exception:
        return {}, {"calls": 1, "tokens_in": 0, "tokens_out": 0, "error": "chat_failed"}

    usage_meta = {
        "calls": 1,
        "tokens_in": (usage or {}).get("prompt_tokens") or 0,
        "tokens_out": (usage or {}).get("completion_tokens") or 0,
    }
    try:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip())
        arr = json.loads(cleaned)
        if not isinstance(arr, list):
            return {}, usage_meta
    except Exception:
        return {}, usage_meta

    out: dict[int, str] = {}
    for entry in arr:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), int):
            continue
        n = entry["id"]
        sent = (entry.get("sentence") or "").strip()
        kmap = key_map_by_story.get(n)
        if not sent or not kmap:
            continue
        # Substitute opaque {{E1}} tokens server-side with validated markdown links
        for key, lk in kmap.items():
            token = "{{" + key + "}}"
            if token in sent:
                sent = sent.replace(token, f"[{lk['anchor_text']}]({lk['url']})", 1)
        # Reject if any unresolved {{...}} token remains
        if "{{" in sent or "}}" in sent:
            continue
        out[n] = sent
    return out, usage_meta


def _weave_into_briefing(baseline_briefing: str, sentences_by_n: dict[int, str]) -> str:
    """Weave validated context sentences into matching what_matters_now bullet lines.

    Preserves current story [N] citation ownership by keeping [N] attached to today's
    sentence and appending the context sentence (with its /event/ links) right after.
    """
    if not sentences_by_n:
        return baseline_briefing

    lines = baseline_briefing.splitlines()
    in_matters = False
    out_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.lower().startswith("**what matters now**"):
            in_matters = True
            out_lines.append(line)
            continue
        if in_matters and stripped.lower().startswith("**what changed"):
            in_matters = False
            out_lines.append(line)
            continue

        if in_matters and stripped.startswith("- **"):
            # Find citation numbers at the end of this bullet
            cites = [int(m.group(1)) for m in re.finditer(r"\[(\d+)\]", stripped)]
            matched_n = next((n for n in cites if n in sentences_by_n), None)
            if matched_n is not None:
                ctx = sentences_by_n[matched_n].strip()
                if ctx:
                    # Normalize end of current bullet so "[1]" stays attached to today's fact:
                    # "...today's fact. [1]" -> "...today's fact[1]. <ctx>"
                    base = re.sub(
                        r"([.!?])[ \t]*((?:\[\d+\])+)[ \t]*$",
                        r"\2\1",
                        line.rstrip(),
                    )
                    if not base.endswith((".", "!", "?")):
                        base += "."
                    out_lines.append(f"{base} {ctx}")
                    continue
        out_lines.append(line)

    result = "\n".join(out_lines)
    if baseline_briefing.endswith("\n") and not result.endswith("\n"):
        result += "\n"
    return result


def build_live_target_checker(duckdb_con=None) -> Callable[[str], bool]:
    """Snapshot live/archived cluster existence in memory so DuckDB is never held later."""
    live_cache: dict[str, bool] = {}

    def _check(cluster_id: str) -> bool:
        cid = sm.validate_cluster_id(cluster_id)
        if not cid:
            return False
        if cid in live_cache:
            return live_cache[cid]
        found = False
        if duckdb_con is not None:
            try:
                row = duckdb_con.execute(
                    "SELECT 1 FROM clusters WHERE cluster_id = ? LIMIT 1", [cid]
                ).fetchone()
                if row:
                    found = True
            except Exception:
                pass
        if not found:
            try:
                from social_store import published_context
                if published_context(cid):
                    found = True
            except Exception:
                pass
        live_cache[cid] = found
        return found

    return _check


def enrich_now_edition(
    data_dir: Path,
    *,
    view_id: str | None,
    baseline_briefing: str,
    selected: list[dict],
    generated_at: str,
    cutoff_at: datetime | str,
    mode: str | None = None,
    is_live_target: Callable[[str], bool] | None = None,
    chat: Callable | None = None,
    use_llm_rewrite: bool | None = None,
) -> dict:
    """Run batch retrieval, validation, connection persistence, and sidecar storage.

    Never mutates ``baseline_briefing``. Safe to run in ``shadow`` or ``on`` mode;
    on any retrieval/storage failure returns cleanly with fallback diagnostics.
    """
    t0 = time.monotonic()
    eff_mode = mode or get_mode()
    cview = sm.normalize_view(view_id)
    digest = sm.content_digest(baseline_briefing)
    cutoff_dt = sm.parse_utc(cutoff_at) or datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff_str = sm.fmt_utc_stamp(cutoff_dt) or sm.utc_now_iso()

    if eff_mode == "off":
        return {
            "mode": "off",
            "edition_digest": digest,
            "enriched_briefing": None,
            "links": [],
            "diagnostics": {"skipped": "mode_off"},
        }

    retrieved = sm.retrieve_for_stories(
        data_dir,
        selected,
        cutoff_at=cutoff_dt,
        is_live_target=is_live_target,
    )

    all_verdicts: list[dict] = []
    src_title_by_cid: dict[str, str] = {}
    src_date_by_cid: dict[str, str] = {}
    eligible_for_rewrite: list[dict] = []
    det_sentences: dict[int, tuple[str, list[dict]]] = {}
    accepted_total = 0
    rejected_total = 0
    candidate_total = 0
    rejected_reasons: dict[str, int] = {}

    story_by_n = {s["n"]: s for s in selected if "n" in s}
    for s in selected:
        cid = sm.validate_cluster_id(s.get("cluster_id")) or sm.validate_cluster_id(s.get("event_url"))
        if cid:
            src_title_by_cid[cid] = s.get("title") or ""
            src_date_by_cid[cid] = (s.get("event_date") or cutoff_str[:10])[:10]

    for n, bucket in retrieved.items():
        candidate_total += bucket.get("candidate_count", 0)
        acc = bucket.get("accepted") or []
        rej = bucket.get("rejected") or []
        accepted_total += len(acc)
        rejected_total += len(rej)
        all_verdicts.extend(acc)
        all_verdicts.extend(rej)
        for r in rej:
            reason = r.get("rejection_reason") or "unknown"
            rejected_reasons[reason] = rejected_reasons.get(reason, 0) + 1
        if acc:
            sent, links = _deterministic_context_sentence(acc, from_view=cview)
            if sent and links:
                det_sentences[n] = (sent, links)
                eligible_for_rewrite.append({
                    "n": n,
                    "story": story_by_n[n],
                    "links": links,
                })

    llm_enabled = (
        use_llm_rewrite
        if use_llm_rewrite is not None
        else (os.environ.get("GDELT_STORY_CONTEXT_LLM", "0").strip() == "1")
    )
    llm_sentences: dict[int, str] = {}
    llm_usage = {"calls": 0, "tokens_in": 0, "tokens_out": 0}
    if llm_enabled and chat is not None and eligible_for_rewrite:
        llm_sentences, llm_usage = _optional_llm_rewrite_batch(eligible_for_rewrite, chat)

    final_sentences: dict[int, str] = {}
    final_links: list[dict] = []
    validation_fallbacks: list[dict] = []

    for n, (det_sent, links) in det_sentences.items():
        story = story_by_n[n]
        chosen_sent = det_sent
        if n in llm_sentences:
            ok, reason = validate_context_sentence(llm_sentences[n], story, links)
            if ok:
                chosen_sent = llm_sentences[n]
            else:
                validation_fallbacks.append({"story_n": n, "source": "llm", "reason": reason})

        ok_final, reason_final = validate_context_sentence(chosen_sent, story, links)
        if not ok_final:
            validation_fallbacks.append({"story_n": n, "source": "deterministic", "reason": reason_final})
            continue

        final_sentences[n] = chosen_sent
        for lk in links:
            final_links.append({"story_n": n, **lk})

    enriched_briefing = (
        _weave_into_briefing(baseline_briefing, final_sentences)
        if final_sentences
        else None
    )

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    diagnostics = {
        "mode": eff_mode,
        "canonical_view": cview,
        "edition_digest": digest,
        "eligible_stories": len(selected),
        "candidates_considered": candidate_total,
        "accepted_matches": accepted_total,
        "rejected_matches": rejected_total,
        "rejected_reasons": rejected_reasons,
        "stories_enriched": len(final_sentences),
        "reader_links": len(final_links),
        "validation_fallbacks": validation_fallbacks,
        "llm_usage": llm_usage,
        "elapsed_ms": elapsed_ms,
    }

    try:
        sm.persist_connections(
            data_dir,
            all_verdicts,
            src_title_by_cid=src_title_by_cid,
            src_date_by_cid=src_date_by_cid,
            reference_version=digest,
        )
        sm.save_context_sidecar(
            data_dir,
            edition_digest=digest,
            canonical_view=cview,
            mode=eff_mode,
            generated_at=generated_at,
            cutoff_at=cutoff_str,
            baseline_briefing=baseline_briefing,
            enriched_briefing=enriched_briefing,
            links=final_links,
            diagnostics=diagnostics,
        )
    except Exception as exc:
        diagnostics["storage_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"

    return {
        "mode": eff_mode,
        "edition_digest": digest,
        "enriched_briefing": enriched_briefing,
        "links": final_links,
        "diagnostics": diagnostics,
    }


def resolve_now_briefing(
    data_dir: Path | None,
    view_id: str | None,
    cached_briefing: str | None,
) -> tuple[str | None, list[dict]]:
    """Read-time digest-checked resolver for Now briefings.

    Returns ``(briefing_to_serve, links)``. When ``GDELT_STORY_CONTEXT_MODE != 'on'``
    or view is outside ``GDELT_STORY_CONTEXT_VIEWS`` or the sidecar digest doesn't
    match ``cached_briefing``, returns ``(cached_briefing, [])`` untouched.
    """
    if not cached_briefing or data_dir is None:
        return cached_briefing, []
    if not should_serve_enriched(view_id):
        return cached_briefing, []

    digest = sm.content_digest(cached_briefing)
    sidecar = sm.load_context_sidecar(data_dir, digest)
    if not sidecar:
        return cached_briefing, []
    if sidecar.get("edition_digest") != digest:
        return cached_briefing, []
    if sidecar.get("canonical_view") != sm.normalize_view(view_id):
        return cached_briefing, []
    enriched = sidecar.get("enriched_briefing")
    if not enriched or not isinstance(enriched, str):
        return cached_briefing, []
    return enriched, list(sidecar.get("links") or [])
