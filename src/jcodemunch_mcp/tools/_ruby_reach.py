"""Where a bare call can reach a Ruby method.

`helper` with no receiver is a method call, and the class it is written in has
the method by inheritance, by a mixed-in module or by being reopened. An
autoloading project writes no `require`, so no import record holds any of that:
the class statements and the `include` lines are read here.

⚠⚠ TWO answers, never one. ``sure`` is where the call can only mean this
method, and a plan edits there. ``maybe`` and ``loose`` are where it can, and a
check may not answer "safe" over them. A name that fits two classes, a mixin
handed to a variable, a module included outside any class: each is in the
second and never in the first.

⚠⚠ The text comes from a project nobody vouches for: every step here is a
look-up by name or by line, never a scan of one list for each entry of another.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import deque
from typing import Callable, Iterable, NamedTuple, Optional

_REF = r"(?:::)?[A-Z][\w:]*"
_REFS = rf"({_REF}(?:\s*,\s*{_REF})*)"
_MIX = r"(?:include|extend|prepend)\b[ \t,(]*"
#: `class B < A`, `class B < Class.new(A)`
_CLASS = re.compile(
    rf"(?:^|;)[ \t]*class[ \t]+([\w:]+)[ \t]*<[ \t]*(?:(?:::)?Class\.new[ \t]*\([ \t]*)?({_REF})", re.M
)
#: `include M`, on its own or after a `;`
_MIXED_IN = re.compile(rf"(?:^|;)[ \t]*(?:self\.)?(?:send[ \t]*\(?[ \t]*:)?{_MIX}{_REFS}", re.M)
#: `B.include M`, `base.extend M`
_MIXED_INTO = re.compile(rf"(?<![\w:.@])([\w:]+)\.(?:(?:public_)?send[ \t]*\(?[ \t]*:)?{_MIX}{_REFS}")
#: `B = Class.new(A) do`: a class no symbol holds
_CLASS_NEW = re.compile(rf"(?<![\w:.])(?:::)?Class\.new[ \t]*\(?[ \t]*({_REF})")
_CLASS_EVAL = re.compile(rf"(?<![\w:.])({_REF})\.(?:class_eval|class_exec|instance_eval|instance_exec)\b")
_COMMENT = re.compile(r"(?:^|(?<=[ \t;,(]))#(?!\{)[^\n]*", re.M)
_CLASS_SELF = re.compile(r"\bclass[ \t]*<<[ \t]*self\b")

Span = tuple[int, int]


class RubyReach(NamedTuple):
    #: file -> the lines where a bare call IS this method.
    sure: dict[str, list[Span]]
    #: file -> the lines where it can be, ``sure`` among them.
    maybe: dict[str, list[Span]]
    #: Files that take it outside any class the index holds: anywhere in them.
    loose: frozenset[str]
    #: Every class that has the method, what they have methods from, and what
    #: inherits past a class with a method of that name itself.
    family: frozenset[str]
    #: Methods of the old name in a class below: they answer in its place.
    overriding: list[dict]


NOWHERE = RubyReach({}, {}, frozenset(), frozenset(), [])


def ruby_reach(index, sym: dict, read: Callable[[str], Optional[str]]) -> RubyReach:
    """Where Ruby method *sym* is met with no receiver. Asked once per call of a tool."""
    memo = getattr(read, "memo", {})
    if ("ruby reach", sym["id"]) not in memo:
        classes = memo.get("ruby classes")
        if classes is None:
            classes = memo["ruby classes"] = _Classes(index, read)
        memo["ruby reach", sym["id"]] = classes.reach(sym)
    return memo["ruby reach", sym["id"]]


def full_name(symbol: dict) -> str:
    return (symbol.get("qualified_name") or symbol.get("name") or "").replace("::", ".")


def _is_own(symbol: dict) -> bool:
    """`def self.count`: a method of the class itself, not of its objects."""
    return (symbol.get("signature") or "").startswith("def self.")


class _Classes:
    """Every Ruby class of a project and what each takes methods from."""

    def __init__(self, index, read):
        self.index = index
        self.read = read
        languages = getattr(index, "file_languages", None) or {}
        self.files = [f for f in sorted(index.source_files) if languages.get(f) == "ruby"]
        ruby = set(self.files)
        self.by_id: dict[str, dict] = {}
        self.by_file: dict[str, list[dict]] = {}
        for s in index.symbols:
            if s.get("file") in ruby and s.get("kind") in ("class", "type") and s.get("line"):
                self.by_id[s["id"]] = s
                self.by_file.setdefault(s["file"], []).append(s)
        self.known: set[str] = set()
        self.ending: dict[str, set[str]] = {}
        for s in self.by_id.values():
            name = full_name(s)
            if name not in self.known:
                self.known.add(name)
                parts = name.split(".")
                for n in range(1, min(len(parts), 6) + 1):
                    self.ending.setdefault(".".join(parts[-n:]), set()).add(name)
        self.segments = {f: _segments(classes) for f, classes in self.by_file.items()}
        self._chains: dict[str, tuple[str, ...]] = {}
        self._resolved: dict[tuple, frozenset[str]] = {}
        #: given -> takers; a taker ``*M`` stands for whatever takes M
        self.takers: dict[str, set[str]] = {}
        self.sure_takers: dict[str, set[str]] = {}
        self.loose_in: dict[str, set[str]] = {}
        #: Handed to something no text names, so any class may have it.
        self.anywhere: set[str] = set()
        #: ``takers`` the other way round, filled when first asked for.
        self._from: dict[str, set[str]] = {}
        for path in self.files:
            self._read_relations(path)

    # ── Names ─────────────────────────────────────────────────────────────

    def chain(self, symbol: Optional[dict]) -> tuple[str, ...]:
        """The names Ruby looks a constant up in, from inside *symbol* out.

        `class X::B` looks in `X::B` and then at the top: never in `X`.
        """
        if symbol is None:
            return ()
        if symbol["id"] not in self._chains:
            out, seen, here = [], set(), symbol
            while here is not None and here["id"] not in seen:
                seen.add(here["id"])
                out.append(full_name(here))
                here = self.by_id.get(here.get("parent") or "")
            self._chains[symbol["id"]] = tuple(out)
        return self._chains[symbol["id"]]

    def resolve(self, ref: str, chain: tuple[str, ...]) -> frozenset[str]:
        """The classes *ref* can be; one when it is known."""
        key = ref, chain
        if key not in self._resolved:
            self._resolved[key] = self._resolve(ref, chain)
        return self._resolved[key]

    def _resolve(self, ref: str, chain: tuple[str, ...]) -> frozenset[str]:
        path = ref.strip(":").replace("::", ".")
        for scope in () if ref.startswith("::") else chain:
            if f"{scope}.{path}" in self.known:
                return frozenset({f"{scope}.{path}"})
        return frozenset({path} if path in self.known else self.ending.get(path, ()))

    # ── The text ──────────────────────────────────────────────────────────

    def _read_relations(self, path: str) -> None:
        statements = _statements(self.read(path) or "")
        if not statements:
            return
        at_line = {(s["line"], full_name(s).rpartition(".")[2]): s for s in self.by_file.get(path, ())}
        firsts, found = self.segments.get(path, ([], []))

        def around(line: int) -> Optional[dict]:
            i = bisect_right(firsts, line) - 1
            return found[i][2] if i >= 0 and found[i][1] >= line else None

        def loose(ref: str, chain: tuple[str, ...]) -> None:
            for given in self.resolve(ref, chain):
                self.loose_in.setdefault(given, set()).add(path)

        def takes(taker: str, given: frozenset[str], sure: bool = True) -> None:
            for one in given:
                self.takers.setdefault(one, set()).add(taker)
                if sure and len(given) == 1:
                    self.sure_takers.setdefault(one, set()).add(taker)

        reopened = {
            name for line, text in statements for m in _CLASS_EVAL.finditer(text)
            for name in self.resolve(m.group(1), self.chain(around(line)))
        }
        for line, text in statements:
            it = around(line)
            chain = self.chain(it)
            for m in _CLASS.finditer(text):
                made = at_line.get((line, m.group(1).rpartition(":")[2]))
                if made is None:
                    loose(m.group(2), ())
                else:
                    # A superclass is looked up from outside the class that names it.
                    takes(full_name(made), self.resolve(m.group(2), self.chain(made)[1:]))
            for m in _MIXED_IN.finditer(text):
                for ref in _split(m.group(1)):
                    if it is not None:
                        takes(full_name(it), self.resolve(ref, chain))
                        continue
                    loose(ref, ())
                    for name in reopened:
                        takes(name, self.resolve(ref, ()), sure=False)
            for m in _CLASS_NEW.finditer(text):
                loose(m.group(1), chain)
            for m in _MIXED_INTO.finditer(text):
                who = m.group(1)
                for ref in _split(m.group(2)):
                    given = self.resolve(ref, chain)
                    if who == "self":
                        continue
                    if who[0] == ":" or who[0].isupper():
                        into = self.resolve(who, chain)
                        for name in into:
                            takes(name, given, sure=len(into) == 1)
                    elif it is not None:
                        # `def self.included(base) base.extend ClassMethods`
                        takes("*" + chain[0], given, sure=False)
                    else:
                        self.anywhere |= given

    # ── One method ────────────────────────────────────────────────────────

    def reach(self, sym: dict) -> RubyReach:
        parent = self.by_id.get(sym.get("parent") or "")
        name = sym.get("name")
        if parent is None:
            # A method of no class the index holds: every object has it, or a
            # class made by `Struct.new do` has, and who takes that is not read.
            return RubyReach({}, {}, frozenset(self.files) - {sym.get("file")}, frozenset(), [])
        start = full_name(parent)
        defining: dict[str, list[dict]] = {}
        for s in self.index.symbols:
            if s.get("name") == name and s.get("parent") in self.by_id and s["id"] != sym["id"]:
                defining.setdefault(full_name(self.by_id[s["parent"]]), []).append(s)
        others = {c: found for c, found in defining.items() if c != start}
        # A `def self.helper` does not stand in the way of an instance's own.
        stops = {
            c for c, found in others.items()
            if any(_is_own(s) == _is_own(sym) for s in found) and not self._class_self(found)
        }
        below = self._down({start}, self.takers)
        related = self._down({start}, self.takers, stops)
        surely = self._down({start}, self.sure_takers, set(others))
        family = below | self._up(related)
        # Another module with the method, mixed into the same class: which one
        # answers depends on an order that is not read.
        surely -= self._down(set(others) - self._up({start}), self.takers) - {start}
        loose = set().union(*(self.loose_in.get(c, ()) for c in related))
        if related & self.anywhere:
            loose |= set(self.files)
        return RubyReach(
            self._spans(surely), self._spans(related), frozenset(loose), frozenset(family),
            [s for c in sorted(others) if c in below for s in others[c]],
        )

    def _class_self(self, symbols: Iterable[dict]) -> bool:
        return any(_CLASS_SELF.search(self.read(s["file"]) or "") for s in symbols)

    def _down(self, start: set[str], edges: dict[str, set[str]], stops: Iterable[str] = ()) -> set[str]:
        """*start* and everything that takes from it, however many steps away."""
        seen, queue = set(start), deque(start)
        while queue:
            here = queue.popleft()
            # `*M` is whatever takes M.
            for taker in edges.get(here.lstrip("*"), ()):
                if taker not in seen and taker not in stops:
                    seen.add(taker)
                    queue.append(taker)
        return {c for c in seen if c[0] != "*"}

    def _up(self, start: set[str]) -> set[str]:
        """*start* and everything it takes from."""
        if not self._from:
            for given, takers in self.takers.items():
                for taker in takers:
                    self._from.setdefault(taker, set()).add(given)
        seen, queue = set(start), deque(start)
        while queue:
            here = queue.popleft()
            above = self._from.get(here, set())
            # What a module hands to whatever takes it.
            for given in [*above, *(g for a in above for g in self._from.get("*" + a, ()))]:
                if given not in seen:
                    seen.add(given)
                    queue.append(given)
        return seen

    def _spans(self, names: set[str]) -> dict[str, list[Span]]:
        out: dict[str, list[Span]] = {}
        for path, (_starts, found) in self.segments.items():
            spans = [(lo, hi) for lo, hi, s in found if full_name(s) in names]
            if spans:
                out[path] = spans
        return out


def _split(refs: str) -> list[str]:
    return [r.strip() for r in refs.split(",")]


#: One of these is in every line that says what a class takes.
_WORDS = ("class", "Class.new", "include", "extend", "prepend", "_eval", "_exec")


def _statements(body: str) -> list[tuple[int, str]]:
    """``(line, text)`` of each line that may say what a class takes, its comment gone.

    A line that ends in a comma or a bracket goes on in the next.
    """
    words = [w for w in _WORDS if w in body]
    if not words:
        return []
    out = []
    lines = _without_blocks(body).split("\n")
    at, count = 0, len(lines)
    while at < count:
        text = lines[at]
        at += 1
        if not any(w in text for w in words):
            continue
        first, parts = at, [_COMMENT.sub("", text)]
        while at < count and parts[-1].rstrip()[-1:] in (",", "("):
            parts.append(_COMMENT.sub("", lines[at]))
            at += 1
        out.append((first, " ".join(parts)))
    return out


def _without_blocks(body: str) -> str:
    """*body* with its `=begin` comments gone and every line where it was."""
    text = "\n" + body
    if "\n=begin" not in text:
        return body
    out, at = [], 0
    while (lo := text.find("\n=begin", at)) >= 0:
        hi = text.find("\n=end", lo)
        hi = len(text) if hi < 0 else hi
        out += [text[at:lo], "\n" * text.count("\n", lo, hi)]
        at = hi
    return "".join([*out, text[at:]])[1:]


def _segments(classes: list[dict]) -> tuple[list[int], list[tuple[int, int, dict]]]:
    """Each line that is in a class, with the innermost one: ``(starts, [(first, last, class)])``."""
    out: list[tuple[int, int, dict]] = []
    open_: list[dict] = []
    at = 1

    def close(until: int) -> None:
        nonlocal at
        while open_ and _end(open_[-1]) < until:
            top = open_.pop()
            if at <= _end(top):
                out.append((at, _end(top), top))
            at = max(at, _end(top) + 1)

    for s in sorted(classes, key=lambda s: (s["line"], -_end(s))):
        close(s["line"])
        if open_ and at < s["line"]:
            out.append((at, s["line"] - 1, open_[-1]))
        if open_ and _end(open_[-1]) == s["line"] == open_[-1]["line"]:
            out.append((s["line"], s["line"], open_[-1]))  # two classes on one line
        at = s["line"]
        open_.append(s)
    close(1 << 60)
    return [lo for lo, _hi, _s in out], out


def _end(symbol: dict) -> int:
    return max(symbol.get("end_line") or 0, symbol["line"])
