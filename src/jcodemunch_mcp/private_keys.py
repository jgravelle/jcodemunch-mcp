"""Find the private keys in a text, and mask them.

The key is the lines AFTER the BEGIN line, in whatever form a source file holds
them: real or escaped line ends, strings joined on one line or many, one
constant for each line, comments, numbered lines.

⚠⚠ Two questions, two functions. :func:`mask_private_keys` reads one text and
masks what it can recognise there. A reply often holds a PIECE of a file, and a
piece of a key says nothing about itself: no BEGIN line, no neighbours. So the
key text is learned from the whole file (:func:`key_pieces`) and masked wherever
it turns up (:func:`mask_pieces`). A tool therefore searches and compares the
file's own text, and nothing has to be masked before it is cut.

A leaf, stdlib only. The mask keeps the length and the line ends.
"""

from __future__ import annotations

import re
from typing import Iterable, NamedTuple, Optional

MARK = "[REDACTED:private_key]"

#: What may stand between the words of a marker a source file splits over strings.
_JOIN = r"""[\s"'`+.&,\\]"""
_MARKER = re.compile(
    rf"-----{_JOIN}{{0,12}}(?P<edge>BEGIN|END){_JOIN}{{1,12}}"
    rf"(?P<label>[A-Z0-9]{{1,20}}(?:{_JOIN}{{1,12}}[A-Z0-9]{{1,20}}){{0,4}}){_JOIN}{{0,12}}-----"
)
_PRIVATE = re.compile(r"(?:^| )PRIVATE KEY(?: BLOCK)?$")

# One key character as a file can write it: `\/`, `\u002b`, `&#43;`.
_ESCAPED_CHAR = r"\\{1,8}(?:/|u00(?:2[bBfF]|3[dD]))|&#(?:43|47|61);"
_LINE_END = r"\\{1,8}(?:u000[aAdD]|x0[aAdD]|01[25]|[nrt])|%0[aAdD]|&#(?:x0*[aAdD]|1[03]);|<br ?/?>"
_TOKEN = re.compile(rf"(?:{_LINE_END})|(?P<run>(?:[A-Za-z0-9+/=]+|{_ESCAPED_CHAR})+)")
_ESCAPED = re.compile(_ESCAPED_CHAR)

#: A full line of a key. PEM uses 64 characters, OpenSSH 70, some PGP tools 76.
_LINE = 40
#: Shorter lines count when a neighbour is exactly as long: a hand-wrapped key.
_SHORT_LINE = 16
#: A piece shorter than this says nothing about the key.
_PIECE = 8
#: The most that stands between two lines of one key.
_GAP = 200
#: Encryption or PGP headers between BEGIN and the key.
_HEADERS = 800


class _Run(NamedTuple):
    start: int
    end: int
    size: int  # in key characters, not in the characters that write them
    mixed: bool


def _mixed(text: str) -> bool:
    """Upper and lower case and a digit: key text, and hardly ever a name of 40 letters."""
    return (
        any("a" <= c <= "z" for c in text) and any("A" <= c <= "Z" for c in text) and any("0" <= c <= "9" for c in text)
    )


def _runs(text: str, start: int, stop: int) -> list[_Run]:
    out = []
    for found in _TOKEN.finditer(text, start, stop):
        run = found["run"]
        if run is None or not run.strip("+/="):
            continue
        plain = _ESCAPED.sub("+", run) if "\\" in run or "&" in run else run
        out.append(_Run(found.start(), found.end(), len(plain), _mixed(plain)))
    return out


def _full(runs: list[_Run]) -> set[int]:
    """The places in ``runs`` of the full lines of a key."""
    full = {i for i, run in enumerate(runs) if run.mixed and run.size >= _LINE}
    long = [i for i, run in enumerate(runs) if run.mixed and run.size >= _SHORT_LINE]
    for a, b in zip(long, long[1:]):
        if runs[a].size == runs[b].size:
            full |= {a, b}
    return full


def _shape(between: str) -> str:
    """What stands between two lines of a key, without what differs from line to
    line (the 2 of `PART_2`, a line number, the indent)."""
    return re.sub(r"\n+", "\n", re.sub(r"[^\S\n]+", "", re.sub(r"\w+", "w", between)))


def _follows(text: str, runs: list[_Run], last: int, shapes: set[str]) -> Optional[int]:
    """The key's short last line: the first run after the full line ``last`` that
    stands behind it as the full lines stand behind each other."""
    end = runs[last].end
    for i in range(last + 1, len(runs)):
        between = text[end : runs[i].start]
        if len(between) > _GAP:
            return None
        if _shape(between) not in shapes:
            continue
        # Prose under a bare key: `some` in "some words" is no line of a key.
        if not between.strip() and "\n" in between and re.match(r"[ \t]+\w", text[runs[i].end : runs[i].end + 40]):
            return None
        return i
    return None


def _shapes(text: str, runs: list[_Run], full: Iterable[int]) -> set[str]:
    order = sorted(full)
    gaps = [text[runs[a].end : runs[b].start] for a, b in zip(order, order[1:])]
    return {_shape(gap) for gap in gaps if len(gap) <= _GAP}


def _closed(text: str, start: int, stop: int) -> list[_Run]:
    """BEGIN and END are both there: every full line between them, and the last one."""
    runs = _runs(text, start, stop)
    full = _full(runs)
    if not full:
        return []
    keep, last = set(full), max(full)
    tail = _follows(text, runs, last, _shapes(text, runs, full))
    if tail is not None:
        keep.add(tail)
    else:
        keep |= {i for i in range(last + 1, len(runs)) if runs[i].mixed and runs[i].size >= _PIECE}
    return [runs[i] for i in sorted(keep)]


def _chain(text: str, runs: list[_Run], full: set[int], first: int, step: int) -> tuple[list[int], set[str]]:
    """The full lines that stand one behind the other from ``first`` on."""
    order = sorted(full)
    at, chain, shapes = order.index(first), [first], set()
    while 0 <= at + step < len(order):
        a, b = sorted((order[at], order[at + step]))
        between = text[runs[a].end : runs[b].start]
        if len(between) > _GAP or (shapes and _shape(between) not in shapes):
            break
        shapes.add(_shape(between))
        at += step
        chain.append(order[at])
    return sorted(chain), shapes


def _cut_after(text: str, start: int, stop: int) -> list[_Run]:
    """No END: the text was cut inside the key, or only names the marker."""
    runs = _runs(text, start, stop)
    if not runs:
        return []
    full = _full(runs)
    first = min(full) if full else None
    if first is None or runs[first].start - start > _HEADERS:
        only = runs[-1]  # cut inside the first line
        near = only.start - start <= _HEADERS and only.end >= len(text.rstrip(" .\u2026"))
        return [only] if near and only.mixed and only.size >= _PIECE else []
    chain, shapes = _chain(text, runs, full, first, 1)
    tail = _follows(text, runs, chain[-1], shapes)
    if tail is None and chain[-1] + 1 < len(runs):
        after = runs[chain[-1] + 1]
        if not shapes and after.mixed and after.size >= _PIECE and after.start - runs[chain[-1]].end <= _GAP:
            tail = chain[-1] + 1
    return [runs[i] for i in chain + ([tail] if tail is not None else [])]


def _cut_before(text: str, start: int, stop: int) -> list[_Run]:
    """No BEGIN: the lines above END, read upwards."""
    runs = _runs(text, max(start, stop - 200_000), stop)
    full = _full(runs)
    if not full or stop - runs[max(full)].end > 2 * _GAP:
        return []
    last = max(full)
    chain, shapes = _chain(text, runs, full, last, -1)
    keep = set(chain)
    tail = _follows(text, runs, last, shapes)
    if tail is not None:
        keep.add(tail)
    else:
        keep |= {i for i in range(last + 1, len(runs)) if runs[i].mixed and runs[i].size >= _PIECE}
    before = chain[0] - 1
    if before >= 0 and not text[: runs[before].start].strip(" \t\"'`"):  # cut inside a line
        keep.add(before)
    return [runs[i] for i in sorted(keep)]


def _find(text: str) -> tuple[list[tuple[int, int]], list[_Run], int]:
    """``(BEGIN markers, key runs, how many keys)``."""
    if "PRIVATE" not in text or "-----" not in text:
        return [], [], 0
    markers = [(m, re.sub(rf"{_JOIN}+", " ", m["label"])) for m in _MARKER.finditer(text)]
    begins: list[tuple[int, int]] = []
    runs: list[_Run] = []
    count = 0
    for i, (marker, label) in enumerate(markers):
        if not _PRIVATE.search(label):
            continue
        if marker["edge"] == "BEGIN":
            after = markers[i + 1][0] if i + 1 < len(markers) else None
            begins.append(marker.span())
            count += 1
            if after is not None and after["edge"] == "END":
                runs += _closed(text, marker.end(), after.start())
            else:
                runs += _cut_after(text, marker.end(), after.start() if after is not None else len(text))
        elif i == 0 or markers[i - 1][0]["edge"] != "BEGIN":
            found = _cut_before(text, markers[i - 1][0].end() if i else 0, marker.start())
            runs += found
            count += bool(found)
    return begins, runs, count


def _stars(length: int) -> str:
    return MARK + "*" * (length - len(MARK)) if length >= len(MARK) else "*" * length


def _mask(text: str, spans: Iterable[tuple[int, int]]) -> str:
    out, at = [], 0
    for start, end in sorted(spans):
        # A marker split over two source lines keeps its line end.
        out += [text[at:start], re.sub(r"[^\r\n]+", lambda part: _stars(len(part[0])), text[start:end])]
        at = end
    out.append(text[at:])
    return "".join(out)


def mask_private_keys(text: str) -> tuple[str, int]:
    """``text`` with every private key it shows to be one masked, and how many.

    Public keys and certificates are left alone.
    """
    begins, runs, count = _find(text)
    if not begins and not runs:
        return text, 0
    return _mask(text, begins + [(run.start, run.end) for run in runs]), count


class KeyPieces(NamedTuple):
    """The key text of some files, for :func:`mask_pieces`."""

    all: str
    lines: frozenset


NO_KEYS = KeyPieces("", frozenset())


def key_pieces(texts: Iterable[Optional[str]]) -> KeyPieces:
    """The lines of every private key in ``texts``, each a whole file."""
    lines = {text[run.start : run.end] for text in texts if text for run in _find(text)[1]}
    lines = {line for line in lines if len(line) >= _PIECE}
    return KeyPieces("\0".join(sorted(lines)), frozenset(lines)) if lines else NO_KEYS


def may_hold_a_piece(text: str) -> bool:
    """Cheap, and never a claim: is there anything here that looks like key text?"""
    return any(_mixed(run) for run in _LOOKS_LIKE.findall(text))


_LOOKS_LIKE = re.compile(r"[A-Za-z0-9+/=]{12,}")


def mask_pieces(text: str, pieces: KeyPieces) -> tuple[str, int]:
    """``text`` without any part of the keys in ``pieces``, and 1 if it held one."""
    if not pieces.lines:
        return text, 0
    spans = []
    for run in _runs(text, 0, len(text)):
        if run.end - run.start < _PIECE:
            continue
        word = text[run.start : run.end]
        if word in pieces.all:
            spans.append((run.start, run.end))
        elif run.size >= _LINE:  # a line with a `+` or another line joined to it
            spans += [
                (run.start + at, run.start + at + len(line))
                for line in pieces.lines
                if len(line) >= _SHORT_LINE and (at := word.find(line)) >= 0
            ] or [(run.start, run.end) for part in [word.strip("+/=")] if len(part) >= _PIECE and part in pieces.all]
    if not spans:
        return text, 0
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return _mask(text, merged), 1
