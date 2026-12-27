"""Deterministic tests for the evidence-first Now pipeline.

No model calls: ``generate`` takes a chat callable, so every stage boundary is
testable. These lock the contract that the 29 Nov evaluation settled:

  * the server owns the temporal label
  * a story without facts is a pipeline error, not a thin briefing
  * the significance floor never shrinks the briefing to nothing
  * the writer cannot cite or invent a story that was not selected
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "dashboard"))

import briefing_evidence as be  # noqa: E402


NOW = datetime(2026, 11, 29, 18, 0, 0)
WINDOW_START = NOW - timedelta(hours=24)
STAMP = lambda dt: int(dt.strftime("%Y%m%d%H%M%S"))  # noqa: E731


def candidate(n, title="A story", first=None, sources=1, desc="Something happened.",
              members=None):
    return {
        "n": n,
        "title": title,
        "description": desc,
        "outlet": "Wire",
        "n_sources": sources,
        "link": f"https://example.test/{n}",
        "first_seen": STAMP(first or (NOW - timedelta(hours=1))),
        "latest_seen": STAMP(NOW - timedelta(minutes=5)),
        "new_coverage": members or [],
        "latest_coverage": members or [],
    }


def ev(n, salience=4, facts=None, uncertainty="corroborated", change=None, claims=None,
       numbers=None):
    return {
        "id": n,
        "summary": "summary",
        "facts": facts if facts is not None else [{"text": "A fact.", "basis": "corroborated"}],
        "claims": claims or [],
        "numbers": numbers or [],
        "uncertainty": uncertainty,
        "material_change": change,
        "salience": salience,
        "related": [],
    }


# --------------------------------------------------------------------------
# selection
# --------------------------------------------------------------------------
def test_parse_selection_orders_by_priority_and_drops_non_included():
    cands = [candidate(1), candidate(2), candidate(3)]
    raw = json.dumps([
        {"id": 3, "include": True, "priority": 1, "reason": "lead"},
        {"id": 1, "include": False, "priority": 2, "reason": "filler"},
        {"id": 2, "include": True, "priority": 2, "reason": "second"},
    ])
    selected, verdicts = be.parse_selection(raw, cands)
    assert [c["n"] for c in selected] == [3, 2]
    assert len(verdicts) == 3


def test_parse_selection_ignores_unknown_ids_and_caps_stories():
    cands = [candidate(i) for i in range(1, 21)]
    raw = json.dumps([{"id": i, "include": True, "priority": i} for i in range(1, 21)]
                     + [{"id": 999, "include": True, "priority": 1}])
    selected, _ = be.parse_selection(raw, cands)
    assert len(selected) == be.MAX_STORIES
    assert 999 not in [c["n"] for c in selected]


def test_parse_selection_tolerates_code_fence_and_prose():
    cands = [candidate(1)]
    raw = 'Here you go:\n```json\n[{"id": 1, "include": true, "priority": 1}]\n```'
    selected, _ = be.parse_selection(raw, cands)
    assert [c["n"] for c in selected] == [1]


# --------------------------------------------------------------------------
# consolidation
# --------------------------------------------------------------------------
def test_parse_evidence_reports_stories_without_facts():
    selected = [candidate(1), candidate(2)]
    raw = json.dumps([ev(1), {"id": 2, "facts": [], "summary": "x", "salience": 3}])
    evidence, missing = be.parse_evidence(raw, selected)
    assert sorted(evidence) == [1]
    assert missing == [2]


def test_parse_evidence_reports_stories_it_never_saw():
    selected = [candidate(1), candidate(2)]
    evidence, missing = be.parse_evidence(json.dumps([ev(1)]), selected)
    assert sorted(evidence) == [1]
    assert missing == [2]


def test_generate_retries_consolidation_once_then_drops_the_story():
    events = [candidate(1), candidate(2)]
    responses = [
        json.dumps([{"id": 1, "include": True, "priority": 1},
                    {"id": 2, "include": True, "priority": 2}]),
        json.dumps([ev(1), {"id": 2, "facts": [], "summary": "x", "salience": 3}]),
        json.dumps([{"id": 2, "facts": [], "summary": "x", "salience": 3}]),  # still no facts
        json.dumps(payload()),          # writer, one story
    ]
    chat, calls = scripted(responses)
    result = be.generate(events, "Global News", "", 24, None, None, chat, now=NOW)
    assert len(calls) == 4
    assert [c["n"] for c in result["selected"]] == [1]
    assert result["meta"]["stories_without_facts"] == [{"n": 2, "title": "A story"}]


def test_generate_recovers_when_the_correction_supplies_the_facts():
    events = [candidate(1), candidate(2)]
    responses = [
        json.dumps([{"id": 1, "include": True, "priority": 1},
                    {"id": 2, "include": True, "priority": 2}]),
        json.dumps([ev(1)]),
        json.dumps([ev(2)]),
        json.dumps(payload()),
    ]
    chat, calls = scripted(responses)
    result = be.generate(events, "Global News", "", 24, None, None, chat, now=NOW)
    assert len(calls) == 4
    assert sorted(c["n"] for c in result["selected"]) == [1, 2]
    assert "stories_without_facts" not in result["meta"]


def test_parse_evidence_normalises_salience_and_uncertainty():
    selected = [candidate(1)]
    raw = json.dumps([dict(ev(1), salience="5", uncertainty="Single-Source ")])
    parsed, missing = be.parse_evidence(raw, selected)
    assert not missing
    assert parsed[1]["salience"] == 5
    assert parsed[1]["uncertainty"] == "single-source"


# --------------------------------------------------------------------------
# significance floor
# --------------------------------------------------------------------------
def test_salience_floor_drops_low_salience_when_enough_remain():
    selected = [candidate(i) for i in range(1, 10)]
    evidence = {i: {"salience": 5 if i <= 7 else 1} for i in range(1, 10)}
    kept = be.apply_salience_floor(selected, evidence)
    assert [c["n"] for c in kept] == list(range(1, 8))


def test_salience_floor_does_not_pad_a_quiet_briefing():
    """One real story plus three empty ones is how the Europe briefing ended up
    describing its own thinness; a short briefing is the honest answer."""
    selected = [candidate(i) for i in range(1, 5)]
    evidence = {1: {"salience": 4}, 2: {"salience": 1}, 3: {"salience": 1},
                4: {"salience": 1}}
    kept = be.apply_salience_floor(selected, evidence)
    assert [c["n"] for c in kept] == [1]


def test_salience_floor_falls_back_to_one_story_when_none_clear_the_bar():
    selected = [candidate(1, sources=1), candidate(2, sources=9)]
    evidence = {1: {"salience": 1}, 2: {"salience": 2}}
    kept = be.apply_salience_floor(selected, evidence)
    assert [c["n"] for c in kept] == [2], "highest salience, then widest coverage"


def test_salience_floor_keeps_editor_order():
    selected = [candidate(3), candidate(1), candidate(2)]
    evidence = {1: {"salience": 5}, 2: {"salience": 4}, 3: {"salience": 4}}
    kept = be.apply_salience_floor(selected, evidence)
    assert [c["n"] for c in kept] == [3, 1, 2]


# --------------------------------------------------------------------------
# temporal, server owned
# --------------------------------------------------------------------------
def test_temporal_label_is_derived_from_first_seen():
    fresh = candidate(1, first=NOW - timedelta(hours=2))
    old = candidate(2, first=NOW - timedelta(hours=30))
    assert be.temporal_label(fresh, ev(1), WINDOW_START) == "BROKE_IN_WINDOW"
    assert be.temporal_label(old, ev(2), WINDOW_START) == "ONGOING"
    assert be.temporal_label(old, ev(2, change="A new ruling"), WINDOW_START) == \
        "MATERIAL_UPDATE"


def test_temporal_label_survives_a_missing_first_seen():
    event = candidate(1)
    event["first_seen"] = None
    assert be.temporal_label(event, ev(1, change="x"), WINDOW_START) == "MATERIAL_UPDATE"


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------
def payload(**over):
    base = {
        "big_picture": [{"text": "Lead paragraph.", "cites": [1]}],
        "what_matters_now": [
            {"id": 1, "headline": "A story", "what_happened": "It happened, per the wire.",
             "why_it_matters": "It could matter.", "temporal": "BROKE_IN_WINDOW",
             "uncertainty": "corroborated", "cites": [1]}],
        "what_changed": [],
    }
    base.update(over)
    return base


def test_validate_accepts_a_minimal_valid_payload():
    selected = [candidate(1, title="A story")]
    problems, _flags = be.validate(payload(), selected, {1: ev(1)}, WINDOW_START)
    assert problems == []


def test_validate_rejects_unselected_citation():
    selected = [candidate(1)]
    bad = payload()
    bad["what_matters_now"][0]["cites"] = [1, 9]
    problems, _ = be.validate(bad, selected, {1: ev(1)}, WINDOW_START)
    assert any("unselected" in p for p in problems)


def test_validate_allows_an_empty_explanation_only_without_full_text():
    empty = payload()
    empty["what_matters_now"][0]["why_it_matters"] = "  "
    problems, _ = be.validate(empty, [candidate(1)], {1: ev(1)}, WINDOW_START)
    assert not any("why_it_matters" in p for p in problems)
    grounded = dict(candidate(1), bodies=[{"url": "u", "text": "t"}])
    problems, _ = be.validate(empty, [grounded], {1: ev(1)}, WINDOW_START)
    assert any("empty why_it_matters" in p for p in problems)


@pytest.mark.parametrize(("field", "value"), [
    ("why_it_matters", None), ("why_it_matters", 3), ("what_happened", ""), ("what_happened", ["x"]),
])
def test_validate_rejects_missing_or_malformed_analysis(field, value):
    bad = payload()
    bad["what_matters_now"][0][field] = value
    if value is None:
        del bad["what_matters_now"][0][field]
    problems, _ = be.validate(bad, [candidate(1)], {1: ev(1)}, WINDOW_START)
    assert any(f"empty {field}" in p for p in problems)


@pytest.mark.parametrize("why", ["", "  ", "The  bridge CLOSED."])
def test_an_empty_or_repeated_explanation_is_not_printed(why):
    said = payload()
    said["what_matters_now"][0].update(what_happened="The bridge closed.", why_it_matters=why)
    page = be.render(said, "Global News", 24, [candidate(1)], {1: ev(1)}, WINDOW_START, None)
    line = next(line for line in page.splitlines() if line.startswith("- **"))
    assert line.endswith("The bridge closed. [1]") and line.lower().count("bridge closed") == 1


def test_validate_rejects_duplicate_story_ids():
    selected = [candidate(1), candidate(2)]
    dup = payload()
    dup["what_matters_now"].append(dict(dup["what_matters_now"][0]))
    problems, _ = be.validate(dup, selected, {1: ev(1), 2: ev(2)}, WINDOW_START)
    assert any("duplicate story id" in p for p in problems)


def test_validate_caps_big_picture_paragraphs():
    selected = [candidate(1)]
    too_many = payload(big_picture=[{"text": "p", "cites": [1]} for _ in range(4)])
    problems, _ = be.validate(too_many, selected, {1: ev(1)}, WINDOW_START)
    assert any("max 3" in p for p in problems)


def test_validate_rejects_change_without_a_new_fact():
    selected = [candidate(1, first=NOW - timedelta(hours=30))]
    bad = payload(what_changed=[{"id": 1, "headline": "A story", "change": "same as before",
                                 "cites": [1]}])
    problems, _ = be.validate(bad, selected, {1: ev(1, change=None)}, WINDOW_START)
    assert any("without a new fact" in p for p in problems)


def test_validate_flags_but_does_not_block_missing_attribution():
    """The attribution word list is a heuristic; a single miss must not cost the
    reader the whole briefing (it did on a real supply-chain run)."""
    selected = [candidate(1)]
    item = payload()
    item["what_matters_now"][0]["what_happened"] = "It definitely happened yesterday."
    problems, flags = be.validate(item, selected, {1: ev(1, uncertainty="party_claim")},
                                  WINDOW_START)
    assert problems == []
    assert any("not reflected" in f for f in flags)


def test_validate_flags_an_invented_number_instead_of_blocking():
    selected = [candidate(1, title="A story", desc="Damage was reported.")]
    item = payload()
    item["what_matters_now"][0]["headline"] = "A story kills 4,500 people"
    problems, flags = be.validate(item, selected, {1: ev(1)}, WINDOW_START)
    assert problems == []
    assert any("headline number" in f for f in flags)


def test_validate_rejects_a_lead_that_mentions_unlisted_stories():
    """The Europe briefing appended 'other reports ... no verifiable details' about
    three stories it had chosen not to itemise. The lead may only cite what it lists."""
    selected = [candidate(1, title="Storm warning"), candidate(2, title="Lottery result")]
    item = payload(big_picture=[{"text": "Other reports broke, without detail.",
                                 "cites": [1, 2]}],
                   what_matters_now=[payload()["what_matters_now"][0]])
    problems, _ = be.validate(item, selected, {1: ev(1), 2: ev(2)}, WINDOW_START)
    assert any("what_matters_now omits" in p for p in problems)


def test_validate_rejects_a_briefing_that_describes_its_own_thinness():
    selected = [candidate(1)]
    item = payload()
    item["big_picture"][0]["text"] = ("Other reports broke but provided no verifiable "
                                      "factual details.")
    problems, _ = be.validate(item, selected, {1: ev(1)}, WINDOW_START)
    assert any("describes missing detail" in p for p in problems)


def test_a_source_withholding_detail_is_not_flagged():
    """Legitimate journalism about a source must stay allowed."""
    selected = [candidate(1, title="Police statement")]
    item = payload()
    item["what_matters_now"][0]["what_happened"] = ("Police said the man was charged and "
                                                    "provided no further details.")
    problems, _ = be.validate(item, selected, {1: ev(1)}, WINDOW_START)
    assert not any("describes missing detail" in p for p in problems)


def test_the_window_phrase_is_not_treated_as_an_unsourced_number():
    selected = [candidate(1)]
    item = payload()
    item["big_picture"][0]["text"] = "In the last 24 hours the storm warning was issued."
    _problems, flags = be.validate(item, selected, {1: ev(1)}, WINDOW_START)
    assert not any("24" in f for f in flags)


def test_validate_flags_a_relationship_between_unrelated_stories():
    selected = [candidate(1, title="Storm warning"), candidate(2, title="Lottery result")]
    item = payload(big_picture=[{"text": "The storm follows the lottery, says Detroit.",
                                 "cites": [1]}],
                   what_matters_now=[payload()["what_matters_now"][0],
                                     {"id": 2, "headline": "Lottery result",
                                      "what_happened": "A ticket was sold.",
                                      "why_it_matters": "It could matter.",
                                      "uncertainty": "corroborated", "cites": [2]}])
    problems, flags = be.validate(item, selected, {1: ev(1), 2: ev(2)}, WINDOW_START)
    assert problems == []
    assert any("Detroit" in f for f in flags)


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
def test_render_uses_the_server_label_not_the_writers():
    selected = [candidate(1, first=NOW - timedelta(hours=30))]
    item = payload()
    item["what_matters_now"][0]["temporal"] = "BROKE_IN_WINDOW"
    out = be.render(item, "Global News", 24, selected, {1: ev(1)}, WINDOW_START, None)
    assert "[ONGOING]" in out
    assert "[NEW]" not in out


def test_render_says_so_when_there_is_no_baseline():
    selected = [candidate(1)]
    out = be.render(payload(), "Global News", 24, selected, {1: ev(1)}, WINDOW_START, None)
    assert "baseline" in out.lower()
    assert "Nothing material changed" not in out


def test_render_truncates_a_long_headline():
    selected = [candidate(1)]
    item = payload()
    item["what_matters_now"][0]["headline"] = "word " * 40
    out = be.render(item, "Global News", 24, selected, {1: ev(1)}, WINDOW_START, None)
    line = [l for l in out.splitlines() if l.startswith("- **")][0]
    headline = line.split("**")[1]
    assert len(headline) <= be.MAX_HEADLINE_CHARS


# --------------------------------------------------------------------------
# end to end, with a scripted model
# --------------------------------------------------------------------------
def scripted(responses):
    calls = []

    def chat(prompt, max_tokens=4000, temperature=0.2):
        calls.append(prompt)
        return responses[len(calls) - 1], {"prompt_tokens": 10, "completion_tokens": 5}

    return chat, calls


def test_generate_end_to_end():
    events = [candidate(1), candidate(2)]
    responses = [
        json.dumps([{"id": 1, "include": True, "priority": 1},
                    {"id": 2, "include": True, "priority": 2}]),
        json.dumps([ev(1), ev(2)]),
        json.dumps(payload(what_matters_now=[
            payload()["what_matters_now"][0],
            {"id": 2, "headline": "A story", "what_happened": "It happened.",
             "why_it_matters": "It could matter.", "uncertainty": "corroborated",
             "cites": [2]}])),
    ]
    chat, calls = scripted(responses)
    result = be.generate(events, "Global News", "", 24, None, None, chat, now=NOW)
    assert len(calls) == 3, "happy path must be exactly three model calls"
    assert result["briefing"].startswith("## Global News — Now")
    assert result["meta"]["writer_attempts"] == 1
    assert result["meta"]["counts"]["what_changed"] == 0


def test_generate_allows_exactly_one_correction():
    events = [candidate(1)]
    broken = payload()
    broken["what_matters_now"][0]["cites"] = [1, 7]  # unselected citation
    responses = [
        json.dumps([{"id": 1, "include": True, "priority": 1}]),
        json.dumps([ev(1)]),
        json.dumps(broken),
        json.dumps(payload()),
    ]
    chat, calls = scripted(responses)
    result = be.generate(events, "Global News", "", 24, None, None, chat, now=NOW)
    assert len(calls) == 4
    assert result["meta"]["writer_attempts"] == 2


def test_generate_fails_after_a_second_invalid_writer_response():
    events = [candidate(1)]
    broken = payload()
    broken["what_matters_now"][0]["cites"] = [1, 7]
    responses = [
        json.dumps([{"id": 1, "include": True, "priority": 1}]),
        json.dumps([ev(1)]),
        json.dumps(broken),
        json.dumps(broken),
    ]
    chat, _ = scripted(responses)
    try:
        be.generate(events, "Global News", "", 24, None, None, chat, now=NOW)
    except be.PipelineError as exc:
        assert "failed validation" in str(exc)
    else:
        raise AssertionError("a second invalid body must not be stored")


def test_generate_sends_the_baseline_when_there_is_one():
    events = [candidate(1, first=NOW - timedelta(hours=30))]
    responses = [
        json.dumps([{"id": 1, "include": True, "priority": 1}]),
        json.dumps([ev(1, change="A court ruled")]),
        json.dumps(payload(what_changed=[{"id": 1, "headline": "A story",
                                          "change": "A court ruled.", "cites": [1]}])),
    ]
    chat, calls = scripted(responses)
    result = be.generate(events, "Global News", "", 24,
                         ["Earlier headline"], "2026-11-29 09:00:00", chat, now=NOW)
    assert "PREVIOUS BRIEFING" in calls[1]
    assert "Earlier headline" in calls[1]
    assert result["meta"]["counts"]["what_changed"] == 1
    assert "Nothing material changed" not in result["briefing"]


# --------------------------------------------------------------------------
# source freshness policy
# --------------------------------------------------------------------------
def _verdict(**kw):
    base = {"fresh": False, "reason": "stale_publication", "published_at": "2024-04-05"}
    base.update(kw)
    return lambda url: base


def test_stale_one_source_story_is_rejected():
    selected = [candidate(1), candidate(2)]
    kept, rejected = be.filter_stale_sources(selected, _verdict())
    assert kept == []
    assert len(rejected) == 2
    assert "2024-04-05" in rejected[0]["why"]


def test_multi_source_story_bypasses_the_page_check():
    selected = [candidate(1, sources=4)]
    kept, rejected = be.filter_stale_sources(selected, _verdict())
    assert kept and not rejected


def test_undated_singleton_is_kept_but_can_never_be_new():
    selected = [candidate(1, first=NOW - timedelta(hours=1))]
    kept, rejected = be.filter_stale_sources(
        selected, _verdict(reason="no_date", published_at=None))
    assert kept and not rejected
    assert kept[0]["_undated"] is True
    assert be.temporal_label(kept[0], ev(1), WINDOW_START) == "ONGOING"


def test_fetch_failure_keeps_the_story():
    def boom(url):
        raise RuntimeError("network down")

    selected = [candidate(1)]
    kept, rejected = be.filter_stale_sources(selected, boom)
    assert kept and not rejected


def test_fresh_singleton_is_kept():
    selected = [candidate(1)]
    kept, rejected = be.filter_stale_sources(selected, _verdict(fresh=True, reason="current"))
    assert kept and not rejected


# --------------------------------------------------------------------------
# gateway throttling
# --------------------------------------------------------------------------
def test_chat_retries_a_throttled_call(monkeypatch):
    """A 429 from the gateway used to surface as a 500 on the page."""
    import io
    import urllib.error
    import urllib.request

    import briefing

    calls = {"n": 0}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    body = json.dumps({"choices": [{"message": {"content": "ok"}}],
                       "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode()

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "slow down", {}, None)
        return Resp(body)

    monkeypatch.setattr(briefing, "_get_openrouter_key", lambda: "k")
    monkeypatch.setattr(briefing, "_briefing_gateway_url", lambda: "https://example.test/v1")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(briefing.time, "sleep", lambda s: None)

    text, usage = briefing._chat("prompt", max_tokens=10, temperature=0.2)
    assert text == "ok"
    assert calls["n"] == 2
    assert usage["completion_tokens"] == 1


def test_an_editor_that_finds_nothing_still_produces_a_briefing():
    """A quiet feed is not a failure. The pool is importance-ordered, so the top
    candidate is the defensible one-story briefing instead of a permanent 503."""
    events = [candidate(1), candidate(2)]
    responses = [
        json.dumps([{"id": 1, "include": False}, {"id": 2, "include": False}]),
        json.dumps([ev(1)]),
        json.dumps(payload()),
    ]
    chat, calls = scripted(responses)
    result = be.generate(events, "Global News", "", 24, None, None, chat, now=NOW)
    assert result["meta"]["editor_empty_fallback"] is True
    assert [c["n"] for c in result["selected"]] == [1]
    assert result["briefing"].startswith("## Global News — Now")


def test_an_empty_writer_answer_fails_without_spending_the_correction():
    events = [candidate(1)]
    empty = {"big_picture": [], "what_matters_now": [], "what_changed": []}
    responses = [
        json.dumps([{"id": 1, "include": True, "priority": 1}]),
        json.dumps([ev(1)]),
        json.dumps(empty),
    ]
    chat, calls = scripted(responses)
    try:
        be.generate(events, "Global News", "", 24, None, None, chat, now=NOW)
    except be.PipelineError as exc:
        assert "nothing to substantiate" in str(exc)
    else:
        raise AssertionError("an empty answer must fail closed")
    assert len(calls) == 3, "the correction call must not be spent"


# --------------------------------------------------------------------------
# consequence ordering and the lead
# --------------------------------------------------------------------------
def test_stories_are_ordered_by_salience_not_editor_order():
    selected = [candidate(1), candidate(2), candidate(3)]
    evidence = {1: {"salience": 3}, 2: {"salience": 5}, 3: {"salience": 3}}
    ordered = be.sort_by_salience(selected, evidence)
    assert [c["n"] for c in ordered] == [2, 1, 3]
    assert be.sort_by_salience(selected, {1: {"salience": 3}, 2: {"salience": 3},
                                         3: {"salience": 3}})[0]["n"] == 1


def test_wider_coverage_breaks_a_salience_tie():
    selected = [candidate(1, sources=1), candidate(2, sources=9)]
    evidence = {1: {"salience": 4}, 2: {"salience": 4}}
    assert [c["n"] for c in be.sort_by_salience(selected, evidence)] == [2, 1]


def test_lead_must_open_on_one_of_the_most_salient_stories():
    selected = [candidate(i) for i in range(1, 5)]
    evidence = {1: {"salience": 5}, 2: {"salience": 4}, 3: {"salience": 4},
                4: {"salience": 1}}
    item = payload(big_picture=[{"text": "A minor thing leads.", "cites": [4]}],
                   what_matters_now=[{"id": 4, "headline": "Minor",
                                      "what_happened": "It happened.",
                                      "why_it_matters": "It could matter.", "cites": [4]}])
    problems, _ = be.validate(item, selected, evidence, WINDOW_START)
    assert any("must open on one of the three most salient" in p for p in problems)

    item["big_picture"][0]["cites"] = [1]
    problems, _ = be.validate(item, selected, evidence, WINDOW_START)
    assert not any("most salient" in p for p in problems)


def test_generate_hands_the_writer_a_salience_ordered_list():
    events = [candidate(1), candidate(2)]
    responses = [
        json.dumps([{"id": 1, "include": True, "priority": 1},
                    {"id": 2, "include": True, "priority": 2}]),
        json.dumps([ev(1, salience=3), ev(2, salience=5)]),
        json.dumps(payload(big_picture=[{"text": "Lead.", "cites": [2]}],
                           what_matters_now=[{"id": 2, "headline": "A story",
                                              "what_happened": "It happened.",
                                              "why_it_matters": "It could matter.",
                                              "cites": [2]}])),
    ]
    chat, calls = scripted(responses)
    result = be.generate(events, "Global News", "", 24, None, None, chat, now=NOW)
    assert [c["n"] for c in result["selected"]] == [2, 1]
    assert "[LEAD CANDIDATE: highest salience]" in calls[2]


@pytest.mark.parametrize("reply", ["[]", '[{"id":1,"include":"false"}]'])
def test_fulltext_requires_actual_editor_picks(monkeypatch, reply):
    monkeypatch.setenv("GDELT_BRIEFING_FULLTEXT", "1")
    chat, calls = scripted([reply, json.dumps([ev(1)]), json.dumps(payload())])
    with pytest.raises(be.PipelineError, match="no editor picks"):
        be.generate([candidate(1)], "Global News", "", 24, None, None, chat, now=NOW)
    assert len(calls) == 1
