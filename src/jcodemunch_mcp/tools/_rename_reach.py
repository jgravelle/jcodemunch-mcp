"""Which files meet a top-level name when it is renamed.

A direct import is one hop. `pkg/__init__.py` holding `from .core import helper`
passes the name on, and a file that writes `from pkg import helper` never names
`pkg/core.py`: a check that read direct importers called a rename safe over a
file it had not opened, and a plan that walked a fixed number of hops left that
file out of its edits. A Go file calls a function of its own package with no
import at all, so no importer graph holds that edge.

`check_rename_safe` and `plan_refactoring` both ask here.

⚠⚠ A file is reached by what it ASKS FOR, never by distance: it names the old
name in an import from a file that passes the name on, takes everything from
one (`import *`, `export *`), or holds the module and writes the name. An
importer of an importer that never asks is not reached, so there is no hop
limit to choose.

⚠⚠ A file that asks for the name from a file whose supply of it cannot be read
(a module `__getattr__`, a directory scan) is returned as ``unfollowed``. A
caller must not answer "safe" over one.
"""

from __future__ import annotations

import posixpath
import re
from bisect import bisect_right
from collections import deque
from typing import Callable, NamedTuple, Optional

from ..parser.imports import python_star_modules, resolve_specifier, specifier_stem
from ..word_rule import word_left, word_pattern, word_right

_FOLLOWED = frozenset({"python", "javascript", "typescript", "tsx", "jsx"})

#: Text that hands names out in a way the import records do not hold.
_PY_HIDDEN = re.compile(r"^def\s+__getattr__\s*\(|^globals\(\)|^[ \t]*import_module\(|setattr\(", re.M)
#: A default or whole-object export: the importer picks the name.
_JS_ANY_NAME = re.compile(r"\bexport\s+default\b|\bmodule\.exports\s*=|\bas\s+default\b")
#: What holds a whole module under a name, and a word every such line has.
#: ⚠ Every pattern here reads files of a project nobody vouches for: each starts
#: at the start of a word or a line, and none looks ahead without a bound.
_JS_HOLDS = (
    ("from", re.compile(r"""\*\s*as\s+([\w$]+)\s+from\s*['"]([^'"\n]+)['"]""")),
    ("from", re.compile(r"""\bimport\s+([\w$]+)\s*(?:,[^;'"]{0,2000})?from\s*['"]([^'"\n]+)['"]""")),
    ("require", re.compile(r"""(?<![\w$])([\w$]+)\s*=\s*require\s*\(\s*['"]([^'"\n]+)['"]\s*\)""")),
    ("import(", re.compile(r"""(?<![\w$])([\w$]+)\s*=\s*(?:await\s+)?import\s*\(\s*['"]([^'"\n]+)['"]\s*\)""")),
)
_GO_PACKAGE = re.compile(r"^package[ \t]+(\w+)", re.M)

UNFOLLOWED = "reexport_not_followed"


class Reach(NamedTuple):
    #: Every file but the defining one that meets the name, in walk order.
    files: list[str]
    #: ``{"reason", "file", "from", "note"}`` when a file asks for the name and
    #: where it comes from could not be read.
    unfollowed: Optional[dict]


def rename_reach(index, sym: dict, read: Callable[[str], Optional[str]]) -> Reach:
    """The files a rename of top-level *sym* (or of the class that holds it) meets."""
    parent = index.get_symbol(sym["parent"]) if sym.get("parent") else None
    if parent is not None and parent.get("kind") in ("function", "method"):
        return Reach([], None)  # written inside a function: no other file can name it
    owner = _top_level(index, sym)
    language = sym.get("language") or _languages(index).get(sym.get("file"))
    if language not in _FOLLOWED or not getattr(index, "imports", None):
        return Reach([], None)
    walk = _Walk(index, sym["file"], owner.get("name") or "", read)
    return Reach(walk.run(), walk.unfollowed())


def _languages(index) -> dict:
    return getattr(index, "file_languages", None) or {}


def _top_level(index, sym: dict) -> dict:
    seen = set()
    while sym.get("parent") and sym["parent"] not in seen:
        seen.add(sym["parent"])
        parent = index.get_symbol(sym["parent"])
        if parent is None:
            break
        sym = parent
    return sym


class _Walk:
    """One name followed from the file that defines it to every file that takes it."""

    def __init__(self, index, start: str, name: str, read):
        self.name = name
        self.start = start
        self.languages = _languages(index)
        self.source_files = frozenset(index.source_files)
        self.word = re.compile(word_pattern(name))
        self.imports = index.imports
        self._read = read
        self._texts: dict[str, Optional[str]] = {}
        self._held_in: dict[str, dict[str, set[str]]] = {}
        #: Files with a definition of their own under the name.
        self.defined = {
            s.get("file") for s in index.symbols if s.get("name") == name and not s.get("parent")
        }
        alias_map = getattr(index, "alias_map", None) or {}
        psr4_map = getattr(index, "psr4_map", None)
        self.importers: dict[str, list] = {}
        self.records: dict[str, list] = {}
        for src, file_imports in index.imports.items():
            for imp in file_imports:
                target = resolve_specifier(
                    imp["specifier"], src, self.source_files, alias_map, psr4_map
                )
                if target and target != src:
                    self.importers.setdefault(target, []).append((src, imp))
                    self.records.setdefault(src, []).append((target, imp))
        #: Files another file can take the bare name from.
        self.gives: set[str] = {start}
        #: file -> the names under which it holds (and can hand out) a module that gives it.
        self.spaces: dict[str, set[str]] = {}
        self.uses: set[str] = set()
        self.came_from: dict[str, str] = {}

    def text(self, path: str) -> Optional[str]:
        if path not in self._texts:
            self._texts[path] = self._read(path)
        return self._texts[path]

    def python(self, path: str) -> bool:
        return self.languages.get(path) == "python"

    def run(self) -> list[str]:
        queue = deque([self.start])
        while queue:
            target = queue.popleft()
            for src, imp in self.importers.get(target, ()):
                if self._take(src, imp, target):
                    self.came_from.setdefault(src, target)
                    queue.append(src)
        # A file that only passes the name on matters for the files behind it.
        kept = set(self.uses)
        for f in self.uses:
            while f in self.came_from and f != self.start:
                kept.add(f)
                f = self.came_from[f]
        kept.discard(self.start)
        return [f for f in self.came_from if f in kept]

    def _take(self, src: str, imp: dict, target: str) -> bool:
        """Record what *src* gets through *imp*; True when that is new."""
        before = (src in self.gives, len(self.spaces.get(src, ())))
        names = imp.get("names") or []
        body = self.text(src)
        if target in self.gives:
            if self.name in names:
                self.uses.add(src)
                # Its own definition of the name hides an import under an alias.
                aliased = list((imp.get("aliases") or {}).values()).count(self.name)
                if src not in self.defined or names.count(self.name) > aliased:
                    self.gives.add(src)
            elif self.takes_all(src, imp):
                if body is None or self.word.search(body):
                    self.uses.add(src)
                self.gives.add(src)
        taken = self._modules_taken(imp, target)
        holders = self._holders(src, imp, target)
        if holders or taken:
            self.spaces.setdefault(src, set()).update(h for h in holders | taken if "." not in h)
            if (holders and self._writes(body, holders, target)) or (taken and self._writes_on(body, taken)):
                self.uses.add(src)
                if src not in self.defined:
                    self.gives.add(src)
            if holders and target in self.gives and not self.python(src) and _hands_over(body or "", holders, imp["specifier"]):
                self.gives.add(src)
        return before != (src in self.gives, len(self.spaces.get(src, ())))

    def takes_all(self, src: str, imp: dict) -> bool:
        """`import *` or `export *`: the name passes though no file writes it."""
        if self.python(src):
            return not imp.get("names") and imp["specifier"] in python_star_modules(self.text(src) or "")
        body, spec = self.text(src) or "", re.escape(imp["specifier"])
        if imp.get("is_re_export") and imp.get("re_export_kind", "wildcard") == "wildcard":
            return re.search(rf"""export\s*\*\s*from\s*['"]{spec}['"]""", body) is not None
        return _hands_over(body, (), imp["specifier"])

    def _modules_taken(self, imp: dict, target: str) -> set[str]:
        """The names under which a file takes a module that *target* hands out.

        `from pkg import core` where `pkg` holds `core`: the name IS that module,
        so the use is `core.NAME`, with no step in between.
        """
        names, aliases = imp.get("names") or [], imp.get("aliases") or {}
        out: set[str] = set()
        for given in self.spaces.get(target, ()):
            if given in names:
                out |= {a for a, original in aliases.items() if original == given} or {given}
        for origin in imp.get("re_export_origins") or ():
            if origin.get("original") in self.spaces.get(target, ()):
                out.add(origin.get("exposed") or "")
        return out - {""}

    def _holders(self, src: str, imp: dict, target: str) -> set[str]:
        """The names *src* holds *target* itself under."""
        names = imp.get("names") or []
        body, spec = self.text(src) or "", imp["specifier"]
        out = {
            o.get("exposed") or "" for o in imp.get("re_export_origins") or () if o.get("original") == "default"
        }
        if self.python(src):
            last = spec.rsplit(".", 1)[-1]
            if names == [last] and _module_name(target) == last:
                # `from . import core as c`: the alias is on the package's own record.
                # That record resolves to this file itself, so no edge holds it.
                other = {
                    a for r in self.imports.get(src, ())
                    for a, original in (r.get("aliases") or {}).items() if original == last
                }
                out |= other or {last}
            elif not names and not self.takes_all(src, imp):
                for m in re.finditer(rf"^[ \t]*import\b.*?(?<![\w.]){re.escape(spec)}(?![\w.])(?:\s+as\s+(\w+))?", body, re.M):
                    out.add(m.group(1) or spec)
        else:
            out |= self._held(src).get(spec, set())
        return out - {""}

    def _held(self, src: str) -> dict[str, set[str]]:
        """JS: specifier -> the names the file holds that whole module under."""
        if src not in self._held_in:
            body, held = self.text(src) or "", {}
            for word, pattern in _JS_HOLDS:
                if word in body:
                    for m in pattern.finditer(body):
                        held.setdefault(m.group(2), set()).add(m.group(1))
            self._held_in[src] = held
        return self._held_in[src]

    def _writes(self, body: Optional[str], holders: set[str], target: str) -> bool:
        """`ns.NAME`, or `ns.core.NAME` when the held module hands `core` out."""
        if body is None:
            return True
        between = _any_of(self.spaces.get(target, ()))
        if target not in self.gives and not between:
            return False
        middle = rf"(?:\s*\??\.\s*{between})" if between else ""
        if between and target in self.gives:
            middle += "?"
        return self._writes_after(body, holders, middle)

    def _writes_on(self, body: Optional[str], taken: set[str]) -> bool:
        """`core.NAME`, or a module that one hands out in turn."""
        if body is None:
            return True
        every = _any_of(set().union(*self.spaces.values()))
        return self._writes_after(body, taken, rf"(?:\s*\??\.\s*{every})*" if every else "")

    def _writes_after(self, body: str, holders: set[str], middle: str) -> bool:
        if self.name not in body:
            return False
        held = _any_of(holders)
        if re.search(rf"(?<!\.){held}{middle}\s*\??\.\s*{word_pattern(self.name)}", body):
            return True
        # `const { NAME } = ns`
        return any(
            self.word.search(m.group(1)) for m in re.finditer(rf"\{{([^{{}}]*)\}}\s*=\s*{held}", body)
        )

    def unfollowed(self) -> Optional[dict]:
        """The first file that takes the name from one whose supply of it is unknown."""
        for src in sorted(self.records):
            for target, imp in self.records[src]:
                if self.name not in (imp.get("names") or ()) or target in self.gives:
                    continue
                origins = imp.get("re_export_origins")
                if origins and all(o.get("original") != self.name for o in origins):
                    continue
                if self._supplies(target, set()):
                    continue
                return {
                    "reason": UNFOLLOWED,
                    "file": src,
                    "from": target,
                    "note": (
                        f"{src} takes {self.name!r} from {target}, and how {target} gets it could not "
                        "be read (a name handed out at run time). It may be this symbol, so that file "
                        "and any behind it were not checked. Read both before renaming."
                    ),
                }
        return None

    def _supplies(self, path: str, seen: set[str]) -> bool:
        """Is it known where *path* gets the name, and is that some OTHER thing of the name?"""
        if path in self.defined:
            return True
        if path in seen:
            return False
        seen.add(path)
        body = self.text(path)
        if body is None:
            return False
        if self.python(path):
            if posixpath.basename(path) in ("__init__.py", "__init__.pyi"):
                base = posixpath.join(posixpath.dirname(path), self.name)
                if {f"{base}.py", f"{base}.pyi", f"{base}/__init__.py"} & self.source_files:
                    return True  # a submodule of that name
            if _PY_HIDDEN.search(body):
                return False
        elif _JS_ANY_NAME.search(body):
            return True
        if self.word.search(body):
            return True  # its own binding, in a form no symbol holds
        return any(
            self._supplies(t, seen) for t, imp in self.records.get(path, ()) if self.takes_all(path, imp)
        )


def _module_name(path: str) -> str:
    stem = specifier_stem(path)
    return posixpath.basename(posixpath.dirname(path)) if stem == "__init__" else stem


def _any_of(names) -> str:
    """A pattern for any one of *names* as a whole word; empty when there are none."""
    each = "|".join(word_left(n) + re.escape(n) + word_right(n) for n in sorted(names))
    return f"(?:{each})" if each else ""


def _hands_over(body: str, holders, specifier: str) -> bool:
    """JS: does the file export everything the module (or a name holding it) has?"""
    if "export" not in body:
        return False
    one = rf"""require\s*\(\s*['"]{re.escape(specifier)}['"]\s*\)"""
    if holders:
        one += rf"|{_any_of(holders)}(?!\s*[.(])"
    return re.search(
        rf"module\.exports\s*=\s*(?:{one})(?!\s*\.)"
        rf"|\.\.\.\s*(?:{one})"
        rf"|Object\.assign\(\s*(?:module\.)?exports\s*,[^;]{{0,2000}}(?:{one})"
        rf"|__exportStar\(\s*(?:{one})"
        rf"|\bexport\s+default\s+(?:{one})",
        body,
    ) is not None


_RUBY_CLASS = re.compile(r"^[ \t]*class\s+([\w:]+)[ \t]*<[ \t]*([\w:]+)", re.M)
_RUBY_MIXES = re.compile(r"^[ \t]*(?:([\w:]+)\.)?(?:send\s*\(?\s*:)?(?:include|extend|prepend)\b[ \t,(]*((?:::)?[A-Z][\w:]*(?:\s*,\s*(?:::)?[A-Z][\w:]*)*)", re.M)


def ruby_class_spans(
    index, sym: dict, read: Callable[[str], Optional[str]], sure: bool = False
) -> dict[str, list[tuple[int, int]]]:
    """Where a bare call can reach the Ruby method *sym*.

    ``{file: [(first line, last line)]}`` of each class or module that defines
    it, inherits from, mixes in or reopens the one that does, however many
    steps away. An autoloading project writes no `require`, so no import record
    holds this. A class with a method of that name itself is left out, and what
    inherits from it too: its own is called there.

    A class name is resolved as Ruby does it, from the innermost module out.
    One that resolves to nothing stands for every class whose name ends in it;
    with ``sure``, only when there is one such class.
    """
    parent = index.get_symbol(sym["parent"]) if sym.get("parent") else None
    if parent is None:
        return {}
    languages = _languages(index)
    held: dict[str, list[dict]] = {}
    for s in index.symbols:
        if languages.get(s.get("file")) == "ruby" and s.get("kind") not in ("method", "function", "constant") and s.get("line"):
            held.setdefault(s["file"], []).append(s)
    for classes in held.values():
        classes.sort(key=lambda s: s["line"])
    known = {_ruby_name(s) for classes in held.values() for s in classes}
    by_id = {s["id"]: s for classes in held.values() for s in classes}
    start = _ruby_name(parent)
    own = {
        _ruby_name(by_id[s["parent"]]) for s in index.symbols
        if s.get("name") == sym.get("name") and s.get("parent") in by_id
    } - {start}

    def resolve(ref: str, inside: str) -> set[str]:
        path = ref.strip(":").replace("::", ".")
        if not ref.startswith("::"):
            scope = inside
            while scope:
                if f"{scope}.{path}" in known:
                    return {f"{scope}.{path}"}
                scope = scope.rpartition(".")[0]
        if path in known:
            return {path}
        ends = {k for k in known if k.endswith("." + path)}
        return ends if len(ends) == 1 or not sure else set()

    memo = getattr(read, "memo", {})
    if "ruby" not in memo:
        memo["ruby"] = _ruby_relations((f for f in index.source_files if languages.get(f) == "ruby"), read)
    takes: dict[str, set[str]] = {}
    for path, line, who, whose, mixed in memo["ruby"]:
        here = _innermost(held.get(path, []), line)
        inside = _ruby_name(here) if here else ""
        takers = resolve(who, inside) if who else {inside} - {""}
        # A superclass is looked up from outside the class that names it.
        scope = inside if mixed else inside.rpartition(".")[0]
        for given in resolve(whose, scope):
            takes.setdefault(given, set()).update(takers)
    related, queue = {start}, deque([start])
    while queue:
        for taker in takes.get(queue.popleft(), set()) - related - own:
            related.add(taker)
            queue.append(taker)
    out: dict[str, list[tuple[int, int]]] = {}
    for path, classes in held.items():
        spans = [
            part for s in classes if _ruby_name(s) in related for part in _without_nested(s, classes)
        ]
        if spans:
            out[path] = spans
    return out


def _ruby_relations(files, read) -> list[tuple[str, int, str, str, bool]]:
    """``(file, line, taker or "" for the class around it, given, mixed in?)``."""
    out = []
    for path in sorted(files):
        body = read(path) or ""
        for m in _RUBY_CLASS.finditer(body):
            out.append((path, body.count("\n", 0, m.start(1)) + 1, "", m.group(2), False))
        for m in _RUBY_MIXES.finditer(body):
            line, who = body.count("\n", 0, m.start(2)) + 1, m.group(1) or ""
            for ref in m.group(2).split(","):
                out.append((path, line, "" if who == "self" else who, ref.strip(), True))
    return out


def _ruby_name(symbol: dict) -> str:
    return (symbol.get("qualified_name") or symbol.get("name") or "").replace("::", ".")


def _innermost(classes: list[dict], line: int) -> Optional[dict]:
    around = [s for s in classes if s.get("line") and s["line"] <= line <= _end(s)]
    return max(around, key=lambda s: (s["line"], -_end(s)), default=None)


def _end(symbol: dict) -> int:
    return symbol.get("end_line") or symbol["line"]


def _without_nested(symbol: dict, classes: list[dict]) -> list[tuple[int, int]]:
    """The class's lines, less those of the classes written inside it.

    ``classes``: every class of the file, in line order.
    """
    at, last, out = symbol["line"], _end(symbol), []
    for s in classes[bisect_right(classes, at, key=lambda s: s["line"]):]:
        if s["line"] > last:
            break
        if _end(s) < last and s["line"] >= at:
            out.append((at, s["line"] - 1))
            at = _end(s) + 1
    return [(lo, hi) for lo, hi in (*out, (at, last)) if lo <= hi]


def go_package_files(index, sym_file: str, read: Callable[[str], Optional[str]]) -> list[str]:
    """The other files of *sym_file*'s Go package: same folder, same `package` clause."""
    if not sym_file.endswith(".go"):
        return []
    folder = posixpath.dirname(sym_file)
    package = _go_package(read(sym_file))
    return [
        f for f in sorted(index.source_files)
        if f != sym_file and f.endswith(".go") and posixpath.dirname(f) == folder
        and _go_package(read(f)) in (package, None)
    ]


def _go_package(text: Optional[str]) -> Optional[str]:
    m = _GO_PACKAGE.search(text or "")
    return m.group(1) if m else None
