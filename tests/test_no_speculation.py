"""The speculative claim must occur in the selected supporting passage itself."""
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
from briefing_entailment import gate  # noqa: E402


@pytest.mark.parametrize("modal", [
    "could", "may", "might", "is likely to", "risks", "would", "is expected to",
])
def test_modal_requires_its_own_citation_and_claim(modal):
    claim = f"The closure {modal} {'delaying' if modal == 'risks' else 'delay'} deliveries"
    draft = f"## Daily\n{claim}[1]. {claim}. {claim}[2]."
    selected = [
        {"n": 1, "bodies": [{"url": "https://one.test/", "text": f"{claim}."}]},
        {"n": 2, "bodies": [{"url": "https://two.test/", "text": f"The strike {modal} delay deliveries."}]},
    ]
    # Even an overly permissive judge cannot transfer a different subject or
    # borrow a passage from the first sentence to excuse the second.
    judge = Mock(return_value=(json.dumps({"1": "1.1.1", "2": "1.1.1", "3": "2.1.1"}), {}))
    text, audit = gate(draft, selected, [{}, {}], judge)
    assert text == f"## Daily\n\n{claim}[1]."
    assert audit["speculation_rejections"] == audit["removed_sentences"] == 2


def test_now_rejects_invented_implication_and_preserves_calendar_date():
    selected = [{"n": 1, "bodies": [{"url": "https://one.test/",
                                      "text": "The opening was scheduled for May 3."}]}]
    payload = {"big_picture": [{"text": "It opens May 3. This could raise costs.", "cites": [1]}]}
    judge = Mock(return_value=('{"1":"1.1.1","2":"1.1.1"}', {}))
    text, audit = gate("## Now", selected, [{}], judge, payload)
    assert "May 3[1]" in text and "costs" not in text
    assert audit["speculation_rejections"] == 1
