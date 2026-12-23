"""Offline checks for sentence-level evidence in both full-text products."""
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
from routes.pages import _render_briefing_markdown  # noqa: E402

REPORT = "The bridge reopened on Friday."
PICKS = [{"n": 1, "bodies": [{"text": REPORT, "url": "https://paper.test/news"}]},
         {"n": 2, "bodies": [{"text": "A different report.", "url": "https://other.test/"}]}]


def run_gate(draft, verdicts, payload=None):
    from briefing_entailment import gate
    chat = Mock(return_value=(json.dumps(verdicts), {}))
    sources = [{"n": 1}, {"n": 2}]
    text, audit = gate("## Report\n\n" + draft, PICKS, sources, chat, payload)
    return text, audit, sources, chat


def test_daily_per_sentence_support_and_dangling_ids():
    draft = ("The bridge reopened Friday. [1] The bridge collapsed[1]. "
             "Invented.[99] Uncited. A different report[2].")
    text, audit, sources, chat = run_gate(draft, {"1": "1.1.1", "2": None, "5": "2.1.1"})
    assert "reopened Friday[1]." in text and "different report[2]." in text
    assert "collapsed" not in text and "Invented" not in text and "Uncited" not in text
    assert audit["removed_sentences"] == 3 and draft in audit["pre_gate"]
    assert sources[0]["passages"][0]["text"] == REPORT
    chat.assert_called_once()
    assert "Invented" not in chat.call_args.args[0]


def test_now_separates_headline_and_each_claim():
    payload = {"big_picture": [{"text": "Unsupported. The bridge reopened.", "cites": [1]}],
               "what_matters_now": [{"id": 1, "headline": "Fake", "what_happened": "Friday reopening.",
                                     "why_it_matters": "Fabrication.", "cites": [1]}],
               "what_changed": [{"headline": "X", "change": "Bad.", "cites": [2]}]}
    text, audit, _, _ = run_gate("original", {"2": "1.1.1", "4": "1.1.1"}, payload)
    assert text.count("[1]") == 2
    assert "Fake" not in text and "Bad" not in text and "Fabrication" not in text
    assert audit["removed_sentences"] == 5


@pytest.mark.parametrize("bad", [None, True, "1.1.99", "2.1.1"])
def test_missing_invalid_or_cross_event_support_is_rejected(bad):
    from briefing import BriefingGenerationError
    with pytest.raises(BriefingGenerationError, match="entailment"):
        run_gate("The bridge reopened[1].", {"1": bad})


def test_passages_render_safely_and_missing_passage_is_suppressed():
    good = {"passages": [{"url": "https://news.test/", "text": "A <report>."}]}
    empty = {"passages": []}
    args = [{"sources": [s]} for s in (good, empty)]
    client = json.loads(subprocess.check_output(
        ["node", str(ROOT / "tests/js/citation_links.mjs"), json.dumps(args)]))
    server = [_render_briefing_markdown("[1]", [s]) for s in (good, empty)]
    for found, missing in (client, server):
        assert "A &lt;report&gt;." in found and "https://news.test/" in found
        assert "popovertarget" in found
        assert "[1]" not in missing and "popover" not in missing
