"""A caller's regular expression, searched inside a time budget it cannot leave.

Python's `re` takes no timeout and holds the interpreter lock for one match, so
a clock read between lines cannot stop a line that never comes back:
`(a|aa)+$` on one long line of `a`, but also plain `\\w+zz` on a line of a
minified file. No thread can interrupt it either.

A search whose worst case is small runs here, as it always did. One that could
run long goes to a child process, which ends itself when the time is up. The
child is started on the first line that needs it and ends with the search.

⚠⚠ The worst case is computed from the parsed pattern and the LENGTH of the
line, never from a list of bad spellings: a guard on `(a+)+` alone is what let
`(a|aa)+` through. What the computation does not know for certain (a scoped
flag, an ASCII-only class, a construct not named in `_Cost`) goes to the child.
"""

from __future__ import annotations

import json
import logging
import math
import re
import subprocess
import sys
import threading
import time
from typing import Iterator, Optional, Sequence

try:
    from re import _constants as _op  # type: ignore[attr-defined]
    from re import _parser as _parser  # type: ignore[attr-defined]
except ImportError:  # Python 3.10
    import sre_constants as _op  # type: ignore[no-redef]
    import sre_parse as _parser  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

#: Steps one text may take at worst and still be searched in this process.
#: Measured at 10 to 130 ns a step, so 1.3 seconds at worst and mostly far less.
_INLINE_STEPS = 1e7
#: Steps between two looks at the clock.
_CLOCK_STEPS = 1e6
_CHUNK = 256
_HOPELESS = 1e12
#: A longer pattern goes to the child without being costed: that takes time too.
_MAX_COSTED = 1000
#: How long after its time a child that did not end itself is stopped from here.
_GRACE = 2.0

# ⚠ `dump_traceback_later(exit=True)` ends the child from a C thread that needs
# no interpreter lock, so it works inside a match and when this process is gone.
_CHILD = """
import faulthandler, json, os, re, sys
null = open(os.devnull, "w")
read, write = sys.stdin.buffer, sys.stdout.buffer
source, flags = json.loads(read.readline())
pattern = re.compile(source, flags)
for request in read:
    seconds, texts = json.loads(request)
    faulthandler.dump_traceback_later(seconds, exit=True, file=null)
    for i, text in enumerate(texts):
        if pattern.search(text):
            write.write(b"%d\\n" % i)
            write.flush()
    faulthandler.cancel_dump_traceback_later()
    write.write(b"end\\n")
    write.flush()
"""


class RegexBudgetExceeded(Exception):
    """The time for this search is used up; what came before stands."""


class BoundedRegex:
    """One pattern and the helper process it may need. Close it when done.

    ``seconds``: the matching time :meth:`matching` may use over all its calls.
    """

    def __init__(self, source: str, flags: int = 0, seconds: float = 0.0):
        self.source, self.flags, self._left = source, flags, seconds
        self._pattern = re.compile(source, flags)
        self._child: Optional[subprocess.Popen] = None
        self._costs: dict[int, float] = {}
        #: Set when :meth:`matching` ran out of time: what it returned is not all.
        self.cut = False
        self._tree = None
        try:
            if len(source) <= _MAX_COSTED:
                self._tree = _parser.parse(source, flags)
        except Exception:
            logger.debug("no parse tree for a regex; it runs in the child", exc_info=True)

    def __del__(self) -> None:
        if getattr(self, "_child", None) is not None:
            self.close()

    def close(self) -> None:
        child, self._child = self._child, None
        if child is None:
            return
        child.kill()
        for pipe in (child.stdin, child.stdout):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                logger.debug("regex child pipe already gone", exc_info=True)
        child.wait()

    def steps(self, length: int) -> float:
        """At most how many steps a search of a text of *length* takes."""
        if self._tree is None or self._pattern.flags & (re.ASCII | re.LOCALE):
            return math.inf
        # `(?i)` in the pattern counts as much as the flag beside it.
        cost = _Cost(length + 1, self._pattern.flags)
        try:
            return (length + 1) * max(1.0, cost.of(self._tree)[1])
        except RecursionError:
            logger.debug("a regex is nested too deep to cost; it runs in the child", exc_info=True)
            return math.inf

    def matching(self, texts: Sequence[str]) -> list[int]:
        """The indexes that match, charged to the ``seconds`` this pattern was given.

        When those run out, the ones found until then, and :attr:`cut` is set.
        """
        began = time.perf_counter()
        found: list[int] = []
        try:
            for index in self.hits(texts, began + self._left):
                found.append(index)
        except RegexBudgetExceeded:
            self.cut = True
        self._left -= time.perf_counter() - began
        return found

    def hits(self, texts: Sequence[str], deadline: float) -> Iterator[int]:
        """The indexes of the texts that match, in order.

        Raises :class:`RegexBudgetExceeded` when *deadline* (a
        ``time.perf_counter()`` value) passes first, after what was found.
        """
        search = self._pattern.search
        for at in range(0, len(texts), _CHUNK):
            if time.perf_counter() > deadline:
                raise RegexBudgetExceeded
            chunk = texts[at:at + _CHUNK]
            worst = self._worst(max(map(len, chunk)))
            if worst > _INLINE_STEPS:
                found, ended = self._ask_child(chunk, deadline)
                for index in found:
                    yield at + index
                if not ended:
                    raise RegexBudgetExceeded
                continue
            look = max(1, int(_CLOCK_STEPS / worst))
            for offset, text in enumerate(chunk):
                if offset % look == look - 1 and time.perf_counter() > deadline:
                    raise RegexBudgetExceeded
                if search(text):
                    yield at + offset

    def _worst(self, length: int) -> float:
        """:meth:`steps`, rounded up to a length that is kept: asked for every chunk of every file."""
        size = 1 << max(5, (length - 1).bit_length())
        size = min((s for s in (size, size * 3 // 4) if s >= length))
        if size not in self._costs:
            self._costs[size] = self.steps(size)
        cost = self._costs[size]
        if cost <= _INLINE_STEPS or math.isinf(cost):
            return cost
        # The rounding alone must not send a line to the helper.
        if length not in self._costs:
            self._costs[length] = self.steps(length)
        return self._costs[length]

    def _ask_child(self, texts: Sequence[str], deadline: float) -> tuple[list[int], bool]:
        """The indexes the child found, and whether it got through all of *texts*."""
        left = deadline - time.perf_counter()
        found: list[int] = []
        if left <= 0:
            return found, False
        # The child ends itself. This is for a program that is not our child at
        # all (`sys.executable` can be an application that embeds Python) and
        # so neither answers nor ends.
        stop = threading.Timer(left + _GRACE, self._stop_child)
        stop.daemon = True
        stop.start()
        try:
            if self._child is None:
                self._child = subprocess.Popen(
                    [sys.executable, "-I", "-S", "-c", _CHILD],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self._send([self.source, int(self.flags)])
            self._send([left, list(texts)])
            for answer in iter(self._child.stdout.readline, b""):  # type: ignore[union-attr]
                if answer.strip() == b"end":
                    return found, True
                found.append(int(answer))
        except (OSError, TypeError, ValueError):
            # No interpreter to start, a pattern it cannot be given, an answer
            # that is not one: the search is cut, never run here instead.
            logger.warning("the regex helper process could not be used", exc_info=True)
        finally:
            stop.cancel()
        self.close()
        return found, False

    def _stop_child(self) -> None:
        child = self._child
        if child is not None:
            child.kill()

    def _send(self, message) -> None:
        pipe = self._child.stdin  # type: ignore[union-attr]
        pipe.write(json.dumps(message).encode("ascii") + b"\n")  # type: ignore[union-attr]
        pipe.flush()  # type: ignore[union-attr]


_REPEATS = frozenset(
    getattr(_op, name) for name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT") if hasattr(_op, name)
)
_ATOMIC = getattr(_op, "ATOMIC_GROUP", None)

#: The tokens whose cost depends on what follows them.
_CAN_REPEAT = _REPEATS | {_op.SUBPATTERN, _op.BRANCH, _ATOMIC}

# The characters a token can start with: ASCII code points, and three marks for
# everything past ASCII ("w" a word character, "s" a space, "x" neither).
_ASCII = frozenset(range(128))
_ALL = _ASCII | {"w", "s", "x"}
_WORD = frozenset(c for c in _ASCII if chr(c).isalnum() or c == 95) | {"w"}
_SPACE = frozenset(c for c in _ASCII if chr(c).isspace()) | {"s"}
_DIGIT = frozenset(c for c in _ASCII if chr(c).isdigit()) | {"w"}
_CATEGORIES = {
    _op.CATEGORY_WORD: _WORD, _op.CATEGORY_NOT_WORD: (_ALL - _WORD),
    _op.CATEGORY_SPACE: _SPACE, _op.CATEGORY_NOT_SPACE: (_ALL - _SPACE),
    _op.CATEGORY_DIGIT: _DIGIT, _op.CATEGORY_NOT_DIGIT: _ALL - (_DIGIT - {"w"}),
}


class _Cost:
    """The worst case of a parsed pattern on *n* characters.

    ``of(tokens)`` is ``(ways, steps)``: how many ways the tokens can match from
    one place, and the steps to try them all. What follows a token is tried
    once for each way of the token, which is where a search blows up.

    ⚠ ``x*y`` has ONE way when nothing that starts ``y`` can start another
    ``x``: spaces and then "=" never come back. Without that rule half the ordinary
    searches of code would be sent to the helper. Every place ``x*`` can give
    back is still TRIED, so what stands before ``y`` and takes no character
    (``\\B``, an optional part) is paid once a place.

    *follow* is that: ``(what can start after the tokens, the steps spent at a
    place where none of it stands)``.
    """

    #: Nothing is known about what follows.
    ANYTHING: "tuple[frozenset, float]" = (_ALL, math.inf)

    def __init__(self, n: int, flags: int):
        self.n = n
        self.ignore_case = bool(flags & re.IGNORECASE)

    def of(self, tokens, follow=(frozenset(), 1.0)) -> tuple[float, float]:
        """The default *follow* is the end of the pattern: nothing after it can fail."""
        ways, steps = 1.0, 0.0
        tokens = list(tokens)
        for i in range(len(tokens) - 1, -1, -1):
            follow_here = self.ahead(tokens[i + 1:], follow) if tokens[i][0] in _CAN_REPEAT else self.ANYTHING
            own_ways, own_steps = self.token(*tokens[i], follow_here)
            steps = own_steps + own_ways * steps
            ways *= own_ways
            if ways > _HOPELESS or steps > _HOPELESS:
                return math.inf, math.inf  # it goes to the child; the rest need not be costed
        return ways, steps

    def token(self, op, arg, follow) -> tuple[float, float]:
        if op in _REPEATS:
            low, high, body = arg
            low, high = int(low), int(high)
            if body.getwidth()[0] > 0:
                high = min(high, self.n)
                low = min(low, high)
            else:
                # An empty turn uses no text, and every turn asked for is taken.
                high = low + min(high - low, self.n)
            ways, steps = self.of(body, self.ANYTHING if high > 1 else follow)
            if ways > 1:
                if high <= 1:
                    return 1 + ways, 1 + steps
                if high * math.log2(ways) > 60:
                    return math.inf, math.inf
                return ways ** high * high, steps * ways ** high * high
            if low == high:
                return 1.0, high * max(1.0, steps)
            letters, refused = follow
            if self.first(body, _ALL) & letters:
                return high - low + 1.0, high * max(1.0, steps)
            return 1.0, high * (max(1.0, steps) + refused)
        if op is _op.SUBPATTERN:
            if arg[1] or arg[2]:
                return math.inf, math.inf  # `(?i:...)`: other rules inside than outside
            return self.of(arg[-1], follow)
        if op is _ATOMIC:
            return self.of(arg, follow)
        if op is _op.BRANCH:
            each = [self.of(branch, follow) for branch in arg[1]]
            ways = [w for w, _s in each]
            return (max(ways) if self.apart(arg[1]) else sum(ways)), 1 + sum(s for _w, s in each)
        if op in (_op.ASSERT, _op.ASSERT_NOT):
            # A look around is entered once and never re-entered: it adds steps, not ways.
            return 1.0, 1 + self.of(arg[1], self.ANYTHING)[1]
        if op is _op.GROUPREF:
            return 1.0, float(self.n)
        if op is _op.IN:
            return 1.0, 1.0 + len(arg) // 16  # a long list of ranges is walked
        if op in (_op.LITERAL, _op.NOT_LITERAL, _op.ANY, _op.AT):
            return 1.0, 1.0
        return math.inf, math.inf

    def ahead(self, tokens, follow) -> tuple[frozenset, float]:
        """The *follow* of what stands before *tokens*."""
        return self.first(tokens, follow[0]), self.refusal(tokens, follow[1])

    def refusal(self, tokens, after: float) -> float:
        """The steps the tokens take at a place where nothing they can start with stands.

        Each one fails on its first character, so only what can take none is
        passed; *after* is the same for what follows them all.
        """
        steps = 0.0
        for op, arg in tokens:
            if op in _REPEATS:
                steps += 1.0 + self.refusal(arg[2], 0.0)
                empty = int(arg[0]) == 0 or arg[2].getwidth()[0] == 0
                if int(arg[0]) > 1 and arg[2].getwidth()[0] == 0:
                    return math.inf
            elif op is _op.SUBPATTERN:
                steps += 1.0 + self.refusal(arg[-1], 0.0)
                empty = arg[-1].getwidth()[0] == 0
            elif op is _op.BRANCH:
                steps += 1.0 + sum(self.refusal(branch, 0.0) for branch in arg[1])
                empty = any(branch.getwidth()[0] == 0 for branch in arg[1])
            else:
                steps += max(1.0, self.token(op, arg, self.ANYTHING)[1])
                empty = op is _op.AT
            if not empty:
                return steps
        return steps + after

    def first(self, tokens, follow) -> frozenset:
        """What the tokens can start with; *follow* shows through what can be empty."""
        out: frozenset = frozenset()
        for op, arg in tokens:
            if op is _op.AT:
                continue
            if op in (_op.LITERAL, _op.IN):
                return out | self.letters(op, arg)
            if op in _REPEATS:
                out |= self.first(arg[2], _ALL)
                if int(arg[0]) > 0:
                    return out
                continue
            if op is _op.SUBPATTERN:
                return out | self.first(arg[-1], self.first(tokens[_at(tokens, arg) + 1:], follow))
            return _ALL
        return out | follow

    def letters(self, op, arg) -> frozenset:
        if op is _op.LITERAL:
            return self.letter(arg)
        out: frozenset = frozenset()
        for kind, value in arg:
            if kind is _op.NEGATE:
                return _ALL
            if kind is _op.LITERAL:
                out |= self.letter(value)
            elif kind is _op.RANGE:
                for code in range(value[0], min(value[1], 127) + 1):
                    out |= self.letter(code)
                if value[1] > 127:
                    out |= self.letter(value[1])
            elif kind is _op.CATEGORY:
                out |= _CATEGORIES.get(value, _ALL)
            else:
                return _ALL
        return out

    def letter(self, code: int) -> frozenset:
        if code > 127:
            return frozenset({"w", "s", "x"}) if not self.ignore_case else _ALL
        if not self.ignore_case:
            return frozenset({code})
        letter = chr(code)
        # Some letters past ASCII are a case of an ASCII one (U+212A is "k").
        return frozenset({ord(letter.lower()), ord(letter.upper()), *("w" if letter.isalpha() else "")})

    def apart(self, branches) -> bool:
        """Can only one of the alternatives match at any one place?"""
        words = []
        for branch in branches:
            # Past ASCII, `re` calls more letters the same than `casefold` does.
            if not all(op is _op.LITERAL and (arg < 128 or not self.ignore_case) for op, arg in branch):
                break
            word = "".join(chr(arg) for _op_, arg in branch)
            words.append(word.casefold() if self.ignore_case else word)
        else:
            return not any(a.startswith(b) for i, a in enumerate(words) for j, b in enumerate(words) if i != j)
        seen: frozenset = frozenset()
        for branch in branches:
            letters = self.first(branch, _ALL)
            if letters & seen:
                return False
            seen |= letters
        return True


def _at(tokens, arg) -> int:
    return next(i for i, (_op_, a) in enumerate(tokens) if a is arg)
