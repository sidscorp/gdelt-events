"""Overlay prechecked Global stories on a published page without losing any of it.

Opt-in, and for English blocks that have already been checked: nothing here
verifies facts.
"""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Story:
    headline: str
    sentences: tuple[str, ...]
    ids: tuple[int, ...]
    covers: tuple[int, ...] = ()


def _anchored(story, allowed):
    """A baseline block stands for exactly one allowed reference of its own."""
    if not (isinstance(story, Story) and isinstance(story.headline, str)
            and isinstance(story.ids, tuple) and isinstance(story.covers, tuple)):
        return False
    if len(story.covers) != 1 or type(story.covers[0]) is not int:
        return False
    return story.covers[0] in story.ids and story.covers[0] in allowed


def _well_formed(story, allowed):
    if not (isinstance(story, Story) and isinstance(story.ids, tuple) and isinstance(story.covers, tuple)
            and isinstance(story.sentences, tuple) and story.ids and story.sentences):
        return False
    if any(type(n) is not int or n not in allowed for n in story.ids + story.covers):
        return False
    return all(isinstance(t, str) and t.strip() and not re.search(r"[\r\n<>*]", t)
               for t in (story.headline,) + story.sentences)


def merge(view_id, baseline, approved, allowed):
    """Overlay prechecked proposals only. Preserve every baseline anchor or return baseline unchanged."""
    if view_id != "_all" or not approved or not baseline:
        return baseline
    if not all(_anchored(b, allowed) for b in baseline):
        return baseline
    anchors = [b.covers[0] for b in baseline]
    if len(set(anchors)) != len(anchors):
        return baseline

    occupied, accepted = set(), set()
    chosen, extras = {}, []
    titles = {b.headline.casefold().strip(): n for n, b in zip(anchors, baseline)}
    for proposal in approved:
        if not _well_formed(proposal, allowed):
            continue
        key = proposal.headline.casefold().strip()
        cover = set(proposal.covers)
        # A proposal that cites a baseline reference must say it replaces that block.
        if (len(cover) != len(proposal.covers) or cover != set(proposal.ids).intersection(anchors)
                or occupied.intersection(proposal.ids) or key in accepted
                or (key in titles and titles[key] not in cover)):
            continue
        accepted.add(key)
        occupied.update(proposal.ids)
        if cover:
            chosen[next(n for n in anchors if n in cover)] = proposal
        else:
            extras.append(proposal)
    if not accepted:
        return baseline

    result = [chosen.get(n, b) for n, b in zip(anchors, baseline) if n in chosen or n not in occupied] + extras
    return result if sorted(n for b in result for n in b.covers) == sorted(anchors) else baseline
