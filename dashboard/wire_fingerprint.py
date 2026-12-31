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
_TOKEN_RE = re.compile(r"[^\W_]+")


class Fingerprint:
    """Lazy-shingled article fingerprint for report deduplication.

    Shingles over the 300-char summary are only needed when two articles have
    *different* titles that still share >= 80% of their title tokens. Computing
    them lazily avoids tokenizing summaries for >95% of cluster members while
    producing identical pairwise decisions.
    """
    __slots__ = ("publisher", "title", "title_set", "_desc", "_shingles", "_key")

    def __init__(self, publisher: str, title: tuple, shingles: frozenset | None = None,
                 title_set: frozenset | None = None, _desc: str | None = None):
        self.publisher = publisher
        self.title = title
        self.title_set = title_set if title_set is not None else frozenset(title)
        self._desc = _desc
        self._shingles = shingles
        self._key = (publisher, title, _desc if shingles is None else shingles)

    @property
    def shingles(self) -> frozenset:
        if self._shingles is None:
            summary = _tokens(self._desc) if isinstance(self._desc, str) else ()
            if len(summary) >= 16 and len(set(summary)) >= 10:
                # Separate sequences so punctuation and a publisher suffix cannot
                # create artificial shingles spanning the title/summary boundary.
                self._shingles = frozenset(
                    (kind, words[i:i + 4])
                    for kind, words in enumerate((self.title, summary))
                    for i in range(len(words) - 3)
                )
            else:
                self._shingles = frozenset()
        return self._shingles

    def __hash__(self):
        return hash(self._key)

    def __eq__(self, other):
        return isinstance(other, Fingerprint) and self._key == other._key


def _tokens(text):
    if not isinstance(text, str):
        return ()
    if text.isascii():
        return tuple(_TOKEN_RE.findall(text.lower()))
    return tuple(_TOKEN_RE.findall(unicodedata.normalize("NFKC", text).casefold()))


def _fingerprint(domain, member):
    title = _tokens(member.get("title"))
    title_set = frozenset(title)
    # Short/generic headlines are insufficient even for exact matching.
    if not domain or len(title) < 6 or len(title_set) < 4:
        return None
    # Match build_clusters._meta_from_row even for Daily's supplemental GAL rows.
    description = member.get("desc")
    desc_slice = description[:300] if isinstance(description, str) else ""
    return Fingerprint(_PUBLISHER.get(domain, domain), title, None, title_set, desc_slice)


def _same_report(a, b):
    if a.title == b.title:
        return True
    ta = a.title_set
    tb = b.title_set
    la, lb = len(ta), len(tb)
    max_t = la if la >= lb else lb
    if (la if la <= lb else lb) < 0.8 * max_t:
        return False
    # Check title overlap BEFORE touching summary shingles.
    if len(ta & tb) < 0.8 * max_t:
        return False
    sh_a, sh_b = a.shingles, b.shingles
    if not sh_a or not sh_b:
        return False
    sa, sb = len(sh_a), len(sh_b)
    max_s = sa if sa >= sb else sb
    min_s = sa if sa <= sb else sb
    threshold = 0.90 if a.publisher == b.publisher else 0.94
    if min_s < threshold * max_s:
        return False
    shared = len(sh_a & sh_b)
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
