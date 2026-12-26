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
_CLASS_SELF = re.compile(r"\bclass[ \t]*<<")
#: What defines a method from the name it is given, and which of the names on the line it defines.
_DEFINES_FIRST = re.compile(
    r"\b(?:define_method|define_singleton_method|alias_method)\b[ \t(]*[:'\"]([\w?!=]+)|\balias[ \t]+:?([\w?!=]+)"
)
_DEFINES_ALL = re.compile(r"\b(?:delegate|def_\w*delegators?|attr_reader|attr_accessor)\b(.*)")
_SYMBOL = re.compile(r"(?<![\w:]):([A-Za-z_]\w*[?!=]?)")

#: A bare call means a method of the objects of a class, or one of the class itself.
OBJECT, CLASS = "object", "class"
_BOTH = (OBJECT, CLASS)

Span = tuple[int, int]
State = tuple[str, str]


class RubyReach(NamedTuple):
    #: file -> side -> the lines where a bare call on that side IS this method.
    sure: dict[str, dict[str, list[Span]]]
    #: file -> the lines where it can be, on either side. Spans are in order and apart.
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
        self._resolved: dict[tuple, Optional[str]] = {}
        #: given -> {(taker, how, is it sure)}. A taker that is no class: ``*M`` is
        #: whatever takes M, ``?X`` a name that fits several classes X, ``!X`` each
        #: of those, ``@path`` the classes a file reopens. One node for many edges:
        #: a line for each pair made a file of such lines quadratic.
        self.takers: dict[str, set[tuple[str, str, bool]]] = {}
        #: method -> the classes a line of text defines it in: (class, file, line)
        self.made: dict[str, list[tuple[str, str, int]]] = {}
        self._opens: dict[str, bool] = {}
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

    def resolve(self, ref: str, chain: tuple[str, ...]) -> Optional[str]:
        """The class *ref* is, ``?ref`` when it can be several, None when it is none of the index."""
        key = ref, chain
        if key not in self._resolved:
            self._resolved[key] = self._resolve(ref, chain)
        return self._resolved[key]

    def _resolve(self, ref: str, chain: tuple[str, ...]) -> Optional[str]:
        path = ref.strip(":").replace("::", ".")
        for scope in () if ref.startswith("::") else chain:
            if f"{scope}.{path}" in self.known:
                return f"{scope}.{path}"
        if path in self.known:
            return path
        fits = self.ending.get(path, ())
        if len(fits) < 2:
            return next(iter(fits), None)
        for one in fits if f"!{path}" not in self.takers else ():
            self._edge(one, f"?{path}", "inherit", False)
            self._edge(f"!{path}", one, "inherit", False)
        return f"?{path}"

    def _edge(self, given: str, taker: str, how: str, sure: bool) -> None:
        self.takers.setdefault(given, set()).add((taker, how, sure))

    # ── The text ──────────────────────────────────────────────────────────

    def _read_relations(self, path: str) -> None:
        body = self.read(path) or ""
        statements = _statements(body)
        if not statements:
            return
        opens = self._opens_self(path)
        at_line = {(s["line"], full_name(s).rpartition(".")[2]): s for s in self.by_file.get(path, ())}
        firsts, found = self.segments.get(path, ([], []))

        def around(line: int) -> Optional[dict]:
            i = bisect_right(firsts, line) - 1
            return found[i][2] if i >= 0 and found[i][1] >= line else None

        def loose(ref: str, chain: tuple[str, ...]) -> None:
            given = self.resolve(ref, chain)
            if given is not None:
                self.loose_in.setdefault(given, set()).add(path)

        def takes(taker: str, given: Optional[str], how: str, sure: bool = True) -> None:
            if given is not None:
                self._edge(given, taker, how, sure and given[0] != "?")

        for line, text in statements:
            for m in _CLASS_EVAL.finditer(text):
                name = self.resolve(m.group(1), self.chain(around(line)))
                if name is not None:
                    self._edge(f"@{path}", name.replace("?", "!"), "inherit", False)
        for line, text in statements:
            it = around(line)
            chain = self.chain(it)
            if it is not None:
                for name in _defined_by(text):
                    self.made.setdefault(name, []).append((chain[0], path, line))
            for m in _CLASS.finditer(text):
                made = at_line.get((line, m.group(1).rpartition(":")[2]))
                if made is None:
                    loose(m.group(2), ())
                else:
                    # A superclass is looked up from outside the class that names it.
                    takes(full_name(made), self.resolve(m.group(2), self.chain(made)[1:]), "inherit")
            for m in _MIXED_IN.finditer(text):
                how = "extend" if "extend" in m.group() else "include"
                for ref in _split(m.group(1)):
                    if it is not None:
                        # In a `class << self` an `include` is an `extend`.
                        takes(chain[0], self.resolve(ref, chain), how, sure=not opens)
                        continue
                    loose(ref, ())
                    if f"@{path}" in self.takers:
                        takes(f"@{path}", self.resolve(ref, ()), how, sure=False)
            for m in _CLASS_NEW.finditer(text):
                loose(m.group(1), chain)
            for m in _MIXED_INTO.finditer(text):
                who = m.group(1)
                how = "extend" if "extend" in m.group() else "include"
                for ref in _split(m.group(2)):
                    given = self.resolve(ref, chain)
                    if who == "self":
                        continue
                    if who[0] == ":" or who[0].isupper():
                        into = self.resolve(who, chain)
                        if into is not None:
                            takes(into.replace("?", "!"), given, how, sure=into[0] != "?")
                    elif it is not None:
                        # `def self.included(base) base.extend ClassMethods`
                        takes("*" + chain[0], given, how, sure=False)
                    elif given is not None:
                        self.anywhere.add(given)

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
            if (
                s.get("name") == name and s.get("parent") in self.by_id and s["id"] != sym["id"]
                and "attr_writer" not in (s.get("signature") or "")  # that one is `name=`
            ):
                defining.setdefault(full_name(self.by_id[s["parent"]]), []).append(s)
        others = {c: found for c, found in defining.items() if c != start}
        made = [m for m in self.made.get(name or "", ()) if m[0] != start]
        # A `def self.helper` does not stand in the way of an instance's own.
        stops = {
            c for c, found in others.items()
            if any(_is_own(s) == _is_own(sym) for s in found) and not any(self._opens_self(s["file"]) for s in found)
        }
        side = self._side_of(sym)
        # Where another method of the name answers, by class and side.
        taken = {(c, one) for c, found in others.items() for s in found for one in self._sides(s)}
        below = self._down({start})
        related = self._down({start}, stops)
        surely = self._states((start, side), taken) if side else set()
        family = below | self._up(related)
        # Another module with the method, mixed into the same class: which one
        # answers depends on an order that is not read.
        doubtful = self._down((set(others) | {m[0] for m in made}) - self._up({start})) - {start}
        surely = {state for state in surely if state[0] not in doubtful}
        loose = set().union(*(self.loose_in.get(c, ()) for c in related))
        if related & self.anywhere:
            loose |= set(self.files)
        meets = self._states((start, side), (), sure=False) if side else {(c, one) for c in below for one in _BOTH}
        over = [
            s for c in sorted(others) if c in below for s in others[c]
            if any((c, one) in meets for one in self._sides(s))
        ]
        over += [{"file": f, "line": line} for c, f, line in made if c in below]
        sure: dict[str, dict[str, list[Span]]] = {}
        for one in _BOTH:
            for path, spans in self._spans({c for c, its in surely if its == one}).items():
                sure.setdefault(path, {})[one] = spans
        return RubyReach(sure, self._spans(related), frozenset(loose), frozenset(family), over)

    def _opens_self(self, path: str) -> bool:
        """Is there a `class << x` in *path*? What is in one is of the other side."""
        if path not in self._opens:
            self._opens[path] = _CLASS_SELF.search(self.read(path) or "") is not None
        return self._opens[path]

    def _sides(self, symbol: dict) -> tuple[str, ...]:
        if _is_own(symbol):
            return (CLASS,)
        return _BOTH if self._opens_self(symbol["file"]) else (OBJECT,)

    def _side_of(self, sym: dict) -> Optional[str]:
        """The side the renamed method is on, None when it cannot be told."""
        sides = self._sides(sym)
        if len(sides) == 1:
            return sides[0]
        from ._name_nodes import occurrences  # noqa: PLC0415

        body = self.read(sym["file"]) or ""
        found = {
            occ.side for occ in occurrences(body, "ruby", sym.get("name") or "", sources=True)
            if occ.defines and occ.line == sym.get("line")
        }
        return found.pop() if len(found) == 1 else None

    def _states(self, start: State, stops: Iterable[State], sure: bool = True) -> set[State]:
        """Each class that has the method, with the side it has it on.

        `include` gives a module's methods to the objects, `extend` to the class.
        """
        seen, queue = {start}, deque([start])
        while queue:
            here, side = queue.popleft()
            for taker, how, known in self.takers.get(here.lstrip("*"), ()):
                if sure and not known:
                    continue
                its = side
                if how != "inherit" and here[0] != "*":
                    if side == CLASS:
                        continue
                    its = CLASS if how == "extend" else OBJECT
                state = taker, its
                if state not in seen and state not in stops:
                    seen.add(state)
                    queue.append(state)
        return {s for s in seen if s[0][0] not in _NO_CLASS}

    def _down(self, start: set[str], stops: Iterable[str] = ()) -> set[str]:
        """*start* and everything that takes from it, however many steps away."""
        seen, queue = set(start), deque(start)
        while queue:
            here = queue.popleft()
            # `*M` is whatever takes M.
            for taker, _how, _sure in self.takers.get(here.lstrip("*"), ()):
                if taker not in seen and taker not in stops:
                    seen.add(taker)
                    queue.append(taker)
        return seen

    def _up(self, start: set[str]) -> set[str]:
        """*start* and everything it takes from."""
        if not self._from:
            for given, takers in self.takers.items():
                for taker, _how, _sure in takers:
                    self._from.setdefault(taker, set()).add(given)
        seen, queue = set(start), deque(start)
        while queue:
            here = queue.popleft()
            for above in self._from.get(here, ()):
                # `*M` is what a module hands to whatever takes it.
                for given in (above, "*" + above):
                    if given not in seen:
                        seen.add(given)
                        queue.append(given)
        return seen

    def _spans(self, names: set[str]) -> dict[str, list[Span]]:
        out: dict[str, list[Span]] = {}
        for path, (_starts, found) in self.segments.items():
            spans = merged((lo, hi) for lo, hi, s in found if full_name(s) in names)
            if spans:
                out[path] = spans
        return out


#: The first character of a node that stands for something else than one class.
_NO_CLASS = "*?!@"


def merged(spans: Iterable[Span]) -> list[Span]:
    """*spans* in order and apart, for :func:`inside`."""
    out: list[Span] = []
    for lo, hi in sorted(spans):
        if out and lo <= out[-1][1] + 1:
            out[-1] = out[-1][0], max(hi, out[-1][1])
        else:
            out.append((lo, hi))
    return out


def inside(line: int, spans: list[Span]) -> bool:
    """Is *line* in one of *spans*, which :func:`merged` made?"""
    i = bisect_right(spans, (line, 1 << 60)) - 1
    return i >= 0 and spans[i][1] >= line


def _defined_by(text: str) -> list[str]:
    """The methods a line defines from their names: `define_method(:x)`, `delegate :x, to: :y`."""
    out = [m.group(1) or m.group(2) for m in _DEFINES_FIRST.finditer(text)]
    m = _DEFINES_ALL.search(text)
    if m and "prefix:" not in m.group(1):
        out += _SYMBOL.findall(m.group(1).partition(" to:")[0])
    return out


def _split(refs: str) -> list[str]:
    return [r.strip() for r in refs.split(",")]


#: One of these is in every line that says what a class takes.
_WORDS = ("class", "Class.new", "include", "extend", "prepend", "_eval", "_exec", "define_", "alias", "delegat", "attr_")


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
