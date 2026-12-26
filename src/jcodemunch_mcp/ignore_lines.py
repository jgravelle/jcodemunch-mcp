"""Ignore lines (`.gitignore`, `extra_ignore_patterns`) that answer in time.

`pathspec` turns each line into a regular expression and `re` tries it on every
path. With several `*` in one part of the line, `re` goes back over what an
earlier star took, again and again: `*a*a*a*a*a*a*a*a*zz` on one long name did
not end, and `re` lets nothing else run meanwhile. The lines come with the
project, so whoever wrote the project chose them.

A line whose worst case on a path is small stays with `re`. Any other is
followed as a set of places: every place in the path the pattern can have
reached so far, one step of the pattern after the other. That gives the same
yes or no and never goes back. No line is refused.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Iterable

import pathspec

from .bounded_regex import _op, _parser  # type: ignore[attr-defined]

logger = logging.getLogger(__name__)

#: Steps `re` may take at worst on one path; more is followed place by place.
_RE_STEPS = 1e5
#: With this many repeats without an end, `re` is quick on any path: one finds a
#: folder, one a name, and neither can take what the other took.
_ORDINARY = 2


class _NotFollowed(Exception):
    """The pattern holds something `_after` does not know."""


def from_lines(lines: Iterable[str]) -> pathspec.PathSpec:
    """The spec of these ignore lines, as ``pathspec`` reads them."""
    spec = pathspec.PathSpec.from_lines("gitignore", lines)
    for pattern in spec.patterns:
        regex = getattr(pattern, "regex", None)
        if regex is not None and _open_repeats(tree := _parser.parse(regex.pattern, regex.flags)) > _ORDINARY:
            pattern.regex = _Line(regex, tree)  # type: ignore[attr-defined]
    return spec


def _open_repeats(tokens: Any) -> float:
    """How many repeats without an end the pattern has: the power its worst case grows with."""
    count: float = 0
    for op, value in tokens:
        if op is _op.SUBPATTERN:
            count += _open_repeats(value[3])
        elif op is _op.BRANCH:
            count += sum(_open_repeats(inner) for inner in value[1])
        elif op is _op.MAX_REPEAT or op is _op.MIN_REPEAT:
            inside = _open_repeats(value[2])
            if value[1] is _op.MAXREPEAT:
                inside = math.inf if inside else 1  # a repeat of a repeat has no power
            count += inside
    return count


def _fixed_text(tokens: Any) -> set[str]:
    """Texts every match contains: the runs of plain characters outside what is optional."""
    runs, run = set(), ""
    for op, value in tokens:
        if op is _op.LITERAL:
            run += chr(value)
        else:
            runs, run = runs | {run}, ""
    return (runs | {run}) - {""}


class _Line:
    """Stands in for one line's compiled regex; `pathspec` asks it as it asks `re`."""

    def __init__(self, regex: Any, tree: Any):
        self._regex, self._tree = regex, tree
        self.pattern, self.flags = regex.pattern, regex.flags
        self._power = _open_repeats(tree)
        self._fixed = _fixed_text(tree)

    def __eq__(self, other: object) -> bool:
        return self._regex == (other._regex if isinstance(other, _Line) else other)

    def __hash__(self) -> int:
        return hash(self._regex)

    def _ask(self, text: str, starts: Iterable[int], plain: Any) -> Any:
        if any(fixed not in text for fixed in self._fixed):
            return None
        if self._power is not math.inf and math.comb(len(text) + int(self._power), int(self._power)) <= _RE_STEPS:
            return plain(text)
        try:
            return True if _after(self._tree, text, set(starts)) else None
        except _NotFollowed:
            logger.debug("an ignore line is left to re: %r", self.pattern, exc_info=True)
            return plain(text)

    # `pathspec` uses one or the other, by its version.
    def search(self, text: str) -> Any:
        return self._ask(text, range(len(text) + 1), self._regex.search)

    def match(self, text: str) -> Any:
        return self._ask(text, (0,), self._regex.match)


def _after(tokens: Any, text: str, places: set[int]) -> set[int]:
    """Every place in *text* the *tokens* can end at when they start at one of *places*."""
    size = len(text)
    for op, value in tokens:
        if not places:
            return places
        if op is _op.AT:
            if value is _op.AT_BEGINNING or value is _op.AT_BEGINNING_STRING:
                places = places & {0}
            elif value is _op.AT_END:
                places = places & ({size, size - 1} if text.endswith("\n") else {size})
            elif value is _op.AT_END_STRING:
                places = places & {size}
            else:
                raise _NotFollowed(value)
        elif op is _op.SUBPATTERN:
            _group, add, remove, inner = value
            if add or remove:
                raise _NotFollowed(op)
            places = _after(inner, text, places)
        elif op is _op.BRANCH:
            places = set().union(*(_after(inner, text, places) for inner in value[1]))
        elif op is _op.MAX_REPEAT or op is _op.MIN_REPEAT:
            least, most, inner = value
            for _ in range(least):
                places = _after(inner, text, places)
            new, turns = places, least
            while new and (most is _op.MAXREPEAT or turns < most):
                new = _after(inner, text, new) - places
                places, turns = places | new, turns + 1
        else:
            takes = _one_character(op, value)
            places = {p + 1 for p in places if p < size and takes(text[p])}
    return places


def _one_character(op: Any, value: Any) -> Any:
    """The test for a token that takes exactly one character."""
    if op is _op.LITERAL:
        return lambda c: ord(c) == value
    if op is _op.NOT_LITERAL:
        return lambda c: ord(c) != value
    if op is _op.ANY:
        return lambda c: c != "\n"
    if op is _op.IN:
        items = list(value)
        refuses = bool(items) and items[0][0] is _op.NEGATE
        ranges = []
        for kind, what in items[1:] if refuses else items:
            if kind is _op.LITERAL:
                ranges.append((what, what))
            elif kind is _op.RANGE:
                ranges.append(what)
            else:
                raise _NotFollowed(kind)
        return lambda c: any(low <= ord(c) <= high for low, high in ranges) is not refuses
    raise _NotFollowed(op)
