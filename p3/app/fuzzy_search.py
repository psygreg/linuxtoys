"""Typo-tolerant fallback matching for the catalog and installed-feature searches.

Direct (exact/substring) search remains authoritative. Callers use this module
only after their direct pass returned nothing, so matching can stay
conservative: every query token must match the same field, tokens shorter than
three characters never take part in approximate matches, and the allowed edit
distance grows with token length.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

MIN_QUERY_CHARS = 3

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _max_distance(left: int, right: int) -> int:
    longest = max(left, right)
    if longest <= 3:
        return 0
    if longest <= 6:
        return 1
    if longest <= 10:
        return 2
    return 3


def _osa_distance(left: str, right: str) -> int:
    """Optimal-string-alignment distance (Levenshtein plus transpositions)."""
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)

    width = len(right)
    before_previous = [0] * (width + 1)
    previous = list(range(width + 1))
    for row, left_char in enumerate(left, 1):
        current = [0] * (width + 1)
        current[0] = row
        for column, right_char in enumerate(right, 1):
            cost = 0 if left_char == right_char else 1
            value = min(
                current[column - 1] + 1,
                previous[column] + 1,
                previous[column - 1] + cost,
            )
            if (
                row > 1
                and column > 1
                and left_char == right[column - 2]
                and left[row - 2] == right_char
            ):
                value = min(value, before_previous[column - 2] + 1)
            current[column] = value
        before_previous, previous = previous, current
    return previous[-1]


def _token_score(token: str, candidate: str, weight: int) -> int:
    if token == candidate:
        return weight
    if candidate.startswith(token):
        return weight * 9 // 10
    if token in candidate:
        return weight * 4 // 5

    token_len = len(token)
    candidate_len = len(candidate)
    if token_len < MIN_QUERY_CHARS or candidate_len == 0:
        return 0
    allowed = _max_distance(token_len, candidate_len)
    if allowed == 0 or abs(token_len - candidate_len) > allowed:
        return 0
    distance = _osa_distance(token, candidate)
    if distance > allowed:
        return 0
    longest = max(token_len, candidate_len)
    similarity = 1.0 - distance / longest
    if similarity < 0.6:
        return 0
    return round(weight * similarity * 0.8)


class FuzzyQuery:
    """Prepared query reused across every candidate in one fallback search."""

    def __init__(self, query: str):
        self.text = str(query or "").strip().casefold()
        self.tokens = tuple(_TOKEN_RE.findall(self.text))
        self.eligible = len(self.text) >= MIN_QUERY_CHARS and bool(self.tokens)

    def score_field(self, value: object, weight: int) -> int:
        """Score one field, requiring every query token to match it."""
        if not self.eligible or value is None:
            return 0
        text = str(value).casefold()
        if not text:
            return 0
        candidates = tuple(_TOKEN_RE.findall(text))
        if not candidates:
            return 0

        text_len = len(text)
        total = 0
        for token in self.tokens:
            best = 0
            for candidate in candidates:
                best = max(best, _token_score(token, candidate, weight))
            # Compare against the complete field too, so a query typed without
            # separators ("obsstudio") still finds "OBS Studio". Long
            # descriptions are skipped to keep the fallback cheap.
            if text_len <= 80:
                best = max(best, _token_score(token, text, weight))
            if best == 0:
                return 0
            total += best
        return total // len(self.tokens)

    def score(self, fields: Iterable[tuple[object, int]]) -> int:
        """Add the scores of every weighted ``(field, weight)`` pair."""
        if not self.eligible:
            return 0
        return sum(self.score_field(value, weight) for value, weight in fields)

    def score_identity(
        self,
        identity: Iterable[tuple[object, int]],
        description: object = "",
        description_weight: int = 30,
    ) -> int:
        """Score the best identity field, falling back to the description.

        A repeated application name in a description must not outrank the
        application itself, so the description only contributes when none of
        the identity fields matched.
        """
        if not self.eligible:
            return 0
        best = max(
            (self.score_field(value, weight) for value, weight in identity),
            default=0,
        )
        if best > 0:
            return best
        return self.score_field(description, description_weight)


__all__ = ["FuzzyQuery", "MIN_QUERY_CHARS"]
