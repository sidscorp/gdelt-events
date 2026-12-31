"""Estimate original reports within one event from GAL titles and summaries.

Full bodies are unavailable at ranking time. A domain is its own publisher
except for www aliases and the BBC's UK/international editions. Common ownership
can corroborate a near-copy, never merge two distinct stories on its own.
"""
import math
import re
import unicodedata
from typing import NamedTuple

_PUBLISHER = {"bbc.co.uk": "bbc.com"}


class Fingerprint(NamedTuple):
    publisher: str
    title: tuple
    shingles: frozenset
    title_set: frozenset = frozenset()


def _tokens(text):
    if not isinstance(text, str):
        return ()
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))


def _fingerprint(domain, member):
    title = _tokens(member.get("title"))
    title_set = frozenset(title)
    # Short/generic headlines are insufficient even for exact matching.
    if not domain or len(title) < 6 or len(title_set) < 4:
        return None
    # Match build_clusters._meta_from_row even for Daily's supplemental GAL rows.
    description = member.get("desc")
    summary = _tokens(description[:300]) if isinstance(description, str) else ()
    shingles = frozenset()
    if len(summary) >= 16 and len(set(summary)) >= 10:
        # Separate sequences so punctuation and a publisher suffix cannot
        # create artificial shingles spanning the title/summary boundary.
        shingles = frozenset((kind, words[i:i + 4])
                             for kind, words in enumerate((title, summary))
                             for i in range(len(words) - 3))
    return Fingerprint(_PUBLISHER.get(domain, domain), title, shingles, title_set)


def _same_report(a, b):
    if a.title == b.title:
        return True
    if not a.shingles or not b.shingles:
        return False
    ta = a.title_set or frozenset(a.title)
    tb = b.title_set or frozenset(b.title)
    la, lb = len(ta), len(tb)
    max_t = la if la >= lb else lb
    if (la if la <= lb else lb) < 0.8 * max_t:
        return False
    sa, sb = len(a.shingles), len(b.shingles)
    max_s = sa if sa >= sb else sb
    min_s = sa if sa <= sb else sb
    threshold = 0.90 if a.publisher == b.publisher else 0.94
    if min_s < threshold * max_s:
        return False
    # A shared boilerplate summary alone cannot establish a match.
    if len(ta & tb) < 0.8 * max_t:
        return False
    shared = len(a.shingles & b.shingles)
    return shared >= threshold * (sa + sb - shared)


def count_reports(by_url, domain_for):
    """Require pairwise agreement within each report. Never chain A≈B≈C."""
    reports: list[set[Fingerprint]] = []
    by_token: dict[str, set[int]] = {}
    for url in sorted(by_url):
        member = by_url[url]
        fingerprint = _fingerprint(domain_for(member), member)
        if fingerprint is None:
            return None
        tset = fingerprint.title_set or frozenset(fingerprint.title)
        # Pigeonhole filter: any matching report must share >= ceil(0.8 * len(tset))
        # title tokens, so it must hit at least one of the k rarest tokens.
        k = len(tset) - math.ceil(0.8 * len(tset)) + 1
        rarest = sorted(tset, key=lambda tok: len(by_token.get(tok, ())))[:k]
        candidates: set[int] = set()
        for tok in rarest:
            bucket = by_token.get(tok)
            if bucket:
                candidates.update(bucket)

        match_idx = None
        for idx in sorted(candidates):
            group = reports[idx]
            if fingerprint in group:
                if match_idx is not None:
                    return None
                match_idx = idx
                continue
            any_agree = False
            all_agree = True
            for other in group:
                if _same_report(fingerprint, other):
                    any_agree = True
                else:
                    all_agree = False
                if any_agree and not all_agree:
                    return None
            if not any_agree:
                continue
            if match_idx is not None:
                return None
            match_idx = idx

        if match_idx is None:
            idx = len(reports)
            reports.append({fingerprint})
            for tok in tset:
                by_token.setdefault(tok, set()).add(idx)
        else:
            if fingerprint not in reports[match_idx]:
                reports[match_idx].add(fingerprint)
                for tok in tset:
                    by_token.setdefault(tok, set()).add(match_idx)
    return len(reports)
