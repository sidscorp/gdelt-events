"""Presentation-only overlay of prechecked Global stories. Pure functions, no network."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))

from global_enhancement import Story, merge  # noqa: E402

ALLOWED = {1, 2, 3, 4, 5, 6}


def story(headline, ids, covers=()):
    return Story(headline, ("Officials confirmed it on Monday.",), tuple(ids), tuple(covers))


@pytest.fixture
def baseline():
    return [story(f"Published story {n}", [n], [n]) for n in (1, 2, 3)]


@pytest.mark.parametrize("approved", [
    None, [], (),
    [story("Unknown reference", [99])],
    [story("Unknown cover", [1], [99])],
    [Story("No references", ("Text.",), ())],
    [Story("No sentences", (), (4,))],
    [story("True is not a number", [True])],
    [story("Text is not a number", ["4"])],
    [Story("Unhashable reference", ("Text.",), ([4],))],
    [Story("List references", ("Text.",), [4])],
    [Story("Sentences as one string", "Text.", (4,))],
    [Story("Sentences as a number", 7, (4,))],
    [Story("References as a number", ("Text.",), 4)],
    [Story("Covers missing", ("Text.",), (4,), None)],
    [Story(None, ("Text.",), (4,))],
    [Story("Blank sentence", ("  ",), (4,))],
    [Story("Markup", ("A <b>bold</b> claim.",), (4,))],
    [Story("**Markdown** headline", ("Text.",), (4,))],
    [Story("Two lines", ("First.\nSecond.",), (4,))],
    [None, "story", {"headline": "x"}],
])
def test_nothing_usable_returns_the_same_baseline(baseline, approved):
    assert merge("_all", baseline, approved, ALLOWED) is baseline


@pytest.mark.parametrize("view_id", ["", "us", "all", None])
def test_only_the_global_view_is_enhanced(baseline, view_id):
    assert merge(view_id, baseline, [story("Another", [4])], ALLOWED) is baseline


def test_an_empty_baseline_stays_empty():
    empty = []
    assert merge("_all", empty, [story("Another", [4])], ALLOWED) is empty


@pytest.mark.parametrize("bad", [
    story("No cover", [4]),
    story("Two covers", [4, 5], [4, 5]),
    story("Cover not cited", [4], [5]),
    story("Disallowed", [99], [99]),
    story("Same anchor", [1], [1]),
    Story("Cover as text", ("Text.",), (4,), ("4",)),
    Story("Covers missing", ("Text.",), (4,), None),
    Story(None, ("Text.",), (4,), (4,)),
    None,
])
def test_a_baseline_without_one_clear_anchor_each_is_left_alone(baseline, bad):
    page = baseline + [bad]
    assert merge("_all", page, [story("Another", [6])], ALLOWED) is page


def test_one_replacement_for_two_blocks_keeps_order_and_the_third(baseline):
    joined = story("Two stories together", [2, 1, 4], [2, 1])
    assert merge("_all", baseline, [joined], ALLOWED) == [joined, baseline[2]]
    later = story("Last one rewritten", [3], [3])
    assert merge("_all", baseline, [later, joined], ALLOWED) == [joined, later]


def test_extras_follow_the_published_blocks(baseline):
    first, second = story("Extra one", [4]), story("Extra two", [5])
    assert merge("_all", baseline, [first, second], ALLOWED) == baseline + [first, second]


@pytest.mark.parametrize("proposal", [
    story("Cites a core reference as an extra", [1, 4]),
    story("Claims a block it does not cite", [4], [1]),
    story("Leaves one cited block out", [1, 2], [1]),
    story("Covers twice", [1], [1, 1]),
    story("Published story 2", [4]),
    story("  PUBLISHED STORY 2 ", [1], [1]),
])
def test_a_proposal_that_would_lose_or_double_a_block_is_skipped(baseline, proposal):
    assert merge("_all", baseline, [proposal], ALLOWED) is baseline
    extra = story("Still welcome", [5])
    assert merge("_all", baseline, [proposal, extra], ALLOWED) == baseline + [extra]


def test_repeats_are_not_added_twice(baseline):
    replacement, extra = story("Rewritten", [1], [1]), story("Extra", [4])
    approved = [replacement, replacement, story("Rival rewrite", [1], [1]), extra, extra,
                story("extra ", [5]), story("Reuses a reference", [4, 6])]
    once = merge("_all", baseline, approved, ALLOWED)
    assert once == [replacement, baseline[1], baseline[2], extra]
    assert merge("_all", once, approved, ALLOWED) is once
