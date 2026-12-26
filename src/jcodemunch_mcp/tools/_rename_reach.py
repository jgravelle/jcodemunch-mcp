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

⚠⚠ Every text here comes from a project nobody vouches for. A file is read into
tables ONCE (:class:`_Text`) with patterns that never look back over what they
passed, and each import record is a look-up in them. A pattern built per record
and run over the file made one long line, or one long import list, take minutes.
"""

from __future__ import annotations

import posixpath
import re
from collections import deque
from typing import Callable, NamedTuple, Optional

from ..parser.imports import python_star_modules, resolve_specifier, specifier_stem
from ..parser.symbols import MEMBER_KINDS, STATE_KINDS
from ..word_rule import word_pattern

_FOLLOWED = frozenset({"python", "javascript", "typescript", "tsx", "jsx"})

#: Text that hands names out in a way the import records do not hold. A class's
#: own `__getattr__(self, ...)` is not one.
_PY_HIDDEN = re.compile(
    r"\bdef\s+__getattr__\s*\(\s*(?!self\b|cls\b)|^[ \t]*__getattr__\s*[,=]|\bglobals\(\)|\bvars\(\)\["
    r"|\bimport_module\(|\bsetattr\(|\b__import__\(|\bexec\(",
    re.M,
)
_JS_HIDDEN = re.compile(
    r"""\breaddir(?:Sync)?\b|\b(?:require|import)\s*\(\s*(?!\s|['"])|\bimport\.meta\.glob|\brequire\.context\b"""
)
# ⚠ Every importer is read for these, so each pattern starts with a word the
# search can skip to (the check for a longer word comes after it), or is tried
# only where a word it needs is written.
_CALLS_REQUIRE = re.compile(r"require\s*\(")
_CALLS_IMPORT = re.compile(r"import\s*\(")
#: What holds a whole module under a name, and what a file with one has.
_JS_HOLDS = (
    (re.compile("from"), re.compile(r"""\*\s*as\s+([\w$]+)\s+from\s*['"]([^'"\n]+)['"]""")),
    (re.compile("from"), re.compile(r"""import(?<![\w$]import)\s+([\w$]+)\s*(?:,[^;'"]{0,2000})?from\s*['"]([^'"\n]+)['"]""")),
    (_CALLS_REQUIRE, re.compile(r"""(?<![\w$])([\w$]+)\s*[=:]\s*require\s*\(\s*['"]([^'"\n]+)['"]\s*\)(?!\s*\??\.)""")),
    (_CALLS_IMPORT, re.compile(r"""(?<![\w$])([\w$]+)\s*=\s*(?:await\s+)?import\s*\(\s*['"]([^'"\n]+)['"]\s*\)(?!\s*\??\.)""")),
)
#: `import('./x').then((m) =>`: `m` holds the module.
_JS_THEN = re.compile(
    r"""import(?<![\w$]import)\s*\(\s*['"]([^'"\n]+)['"]\s*\)\s*\.\s*then\s*\(\s*(?:async\s+)?\(?\s*(?:([\w$]+)|\{([^{}]*)\})"""
)
#: `{ name } = await import('./x')`: the record of a dynamic import holds no names.
_JS_AWAITED = re.compile(r"""\{([^{}]*)\}\s*=\s*await\s+import\s*\(\s*['"]([^'"\n]+)['"]\s*\)""")
#: `require('./x').name`, `(await import('./x')).name`
_JS_INLINE = re.compile(
    r"""\b(?:require|import)\s*\(\s*['"]([^'"\n]+)['"]\s*\)\s*\)?\s*\??\.\s*([\w$]+)"""
)
_JS_STAR = re.compile(r"""export(?<![\w$]export)\s*(?:type\s*)?\*\s*from\s*['"]([^'"\n]+)['"]""")
_ONE = r"""(?:require\s*\(\s*['"]([^'"\n]+)['"]\s*\)(?!\s*\??\.)|([\w$]+)(?![\w$])(?!\s*\??[.(]))"""
_JS_HANDS_ON = re.compile(
    rf"(?:\bmodule\.exports\s*=|\.\.\.|\b__exportStar\s*\(|\bexport\s+default\b)\s*{_ONE}"
)
_JS_ASSIGN = re.compile(r"Object\.assign\s*\(\s*(?:module\.)?exports\s*,([^;]{0,2000})")
_JS_ANY_ONE = re.compile(rf"(?<![\w$.]){_ONE}")
_PY_IMPORT = re.compile(r"^(?:[^\n#;'\"]*;)?[ \t]*import[ \t]+([^\n#;]+)", re.M)
_CHAIN = re.compile(r"(?<![\w$.])[\w$]+(?:\s*\??\.\s*[\w$]+)+")
_PART = re.compile(r"[\w$]+")
#: `{ a, b: c } = x.y`
_TAKEN_APART = re.compile(r"\{([^{}]*)\}\s*=\s*([\w$]+(?:\s*\??\.\s*[\w$]+)*)(?!\s*\()")

#: The file hands on an object, so a key written in it can be what others read.
_HANDS_OBJECT = re.compile(r"\bexports\b|\bexport\s*(?:default\b|=)")
_BRACED = re.compile(r"\{([^{}]*)\}\s*=(?!=)")

UNFOLLOWED = "reexport_not_followed"


class Reach(NamedTuple):
    #: Every file but the defining one that meets the name, in walk order.
    files: list[str]
    #: ``{"reason", "file", "from", "note"}`` when a file asks for the name and
    #: where it comes from could not be read.
    unfollowed: Optional[dict]
    #: file -> how it holds the name.
    how: dict[str, Held]
    #: Files that hold the module and write the name off something else
    #: (`q = core; q.NAME()`): file -> the first such line.
    beside: dict[str, int]


class Held:
    """How one file holds the name."""

    __slots__ = ("bare", "star", "sources", "modules", "direct", "via", "every", "hands_on", "handed", "looked")

    def __init__(self, every: set[str]):
        #: The bare name in this file IS the one renamed.
        self.bare = False
        #: It comes with everything a module gives, and nothing here spells it.
        self.star = False
        #: The specifiers it is taken through.
        self.sources: set[str] = set()
        #: The specifiers a module that gives it, or leads to one, is taken through.
        self.modules: set[str] = set()
        #: What `X.NAME` may start with: a module that gives the name.
        self.direct: set[tuple[str, ...]] = set()
        #: ... and one that gives a module that does.
        self.via: set[tuple[str, ...]] = set()
        #: The names any file hands such a module out under.
        self.every = every
        #: It writes `exports.NAME`, so that is this name as well.
        self.hands_on = False
        #: The variables (and modules) it hands on whole: `module.exports = api`.
        self.handed: set[str] = set()
        #: How many names ``every`` had when the file was last read for a use.
        self.looked = 0

    def size(self) -> tuple[int, ...]:
        return self.bare, len(self.sources), len(self.direct), len(self.via), self.hands_on

    def means_it(self, origin: Optional[str]) -> bool:
        """Is `origin.NAME` (or a name taken from *origin*) the one renamed?"""
        if not origin:
            return False
        if origin in self.sources:
            return True
        if self.hands_on and origin in ("exports", "module.exports"):
            return True
        if "(" in origin:
            quoted = re.search(r"""\b(?:require|import)\(['"]([^'"]+)['"]\)\)?$""", origin)
            return quoted is not None and quoted.group(1) in self.sources
        parts = tuple(origin.split("."))
        return parts in self.direct or any(
            parts[:n] in self.via and all(p in self.every for p in parts[n:]) for n in range(1, len(parts))
        )


def rename_reach(index, sym: dict, read: Callable[[str], Optional[str]]) -> Reach:
    """The files a rename of top-level *sym* (or of the class that holds it) meets."""
    parent = index.get_symbol(sym["parent"]) if sym.get("parent") else None
    if parent is not None and parent.get("kind") in ("function", "method"):
        return Reach([], None, {}, {})  # written inside a function: no other file can name it
    owner = _top_level(index, sym)
    language = sym.get("language") or _languages(index).get(sym.get("file"))
    if language not in _FOLLOWED or not getattr(index, "imports", None):
        return Reach([], None, {}, {})
    walk = _Walk(index, sym["file"], owner.get("name") or "", read)
    return Reach(walk.run(), walk.unfollowed(), walk.how, walk.beside(sym.get("name") or ""))


def uses_of(held: Held, text: str, language: str, name: str, member: bool) -> tuple[dict[int, str], list[int]]:
    """``(where to edit, lines not sure)`` for *name* in a file that holds it as *held*.

    The first maps a character offset to what goes in front of the new name
    there: `{ helper }` in an object is `{ helper: compute }` after the rename.
    A file can write the name for something else beside this one
    (`args.helper`, a parameter called `helper` under an import that is
    renamed), so each occurrence is read by its scope. ``member``: the name is
    a method's and *held* is how the file holds its class; what an object is an
    instance of is not read, so every `x.NAME` counts, as in a file that
    imports the class directly. A key of an object is no member of it.
    """
    from ._name_nodes import BARE, MEMBER, _parse, occurrences  # noqa: PLC0415
    from ._name_scopes import Scopes  # noqa: PLC0415

    edit: dict[int, str] = {}
    unsure: list[int] = []
    root = _parse(text, language)
    found = occurrences(text, language, name, sources=True, root=root)
    if member or root is None:
        for occ in found:
            if member and (
                (occ.kind == MEMBER and not occ.maybe_key) or not occ.certain or (occ.defines and occ.class_body is not None)
            ):
                edit[occ.at] = ""
            elif not member:
                unsure.append(occ.line)
        return edit, unsure
    places = _Places(held, Scopes(root, text, language), name)
    # ⚠ By what the file does, not by how the key is spelled: `{ NAME: NAME }`,
    # `Object.freeze({ NAME })`, `{ NAME() {} }` and `static NAME = NAME` each
    # left a caller that is edited with a supplier that is not.
    hands = language != "python" and bool(places.good) and _HANDS_OBJECT.search(text) is not None
    for occ in found:
        answer = places.bare(occ) if occ.kind == BARE else places.member(occ)
        if answer is None:
            unsure.append(occ.line)
        elif answer is not False:
            edit[occ.at] = f"{name}: " if answer == "key" else ""
        if hands and (answer == "key" or (answer is False and occ.origin == "")):
            unsure.append(occ.line)
    if held.modules:
        # `ns["NAME"]`, `{ "NAME": x } = ns`
        quoted = f"'{name}'", f'"{name}"'
        m = re.search(rf"""\[\s*['"]{re.escape(name)}['"]\s*\]""", text) or (language != "python" and next(
            (m for m in _BRACED.finditer(text) if any(q in m.group(1) for q in quoted)), None
        ))
        if m:
            unsure.append(text.count("\n", 0, m.start()) + 1)
    return edit, sorted(unsure)


#: How many names of modules are looked up in one file.
_HOLDERS = 50


class _Places:
    """Is an occurrence in one file the name renamed? Yes, no, or None for not known."""

    def __init__(self, held: Held, scopes, name: str):
        self.held = held
        self.scopes = scopes
        self.name = name
        self.names = scopes.names(name)
        self.asked: set[str] = set()
        top = scopes.root.id
        self.good = {s for s, binds in self.names.binds.items() if any(map(self._ours, binds))}
        if held.star and top not in self.names.binds:
            self.good.add(top)
        #: Scopes where it may be this name, by a way that is not read.
        self.open = {s for s, binds in self.names.binds.items() if any(b.unknown for b in binds)}
        if held.bare and not self.good:
            self.open.add(top)
        self.top = top

    def _ours(self, bind) -> bool:
        return not bind.whole and bind.original == self.name and self._means_it(bind.origin, bind.at)

    def _means_it(self, origin: Optional[str], at: int) -> bool:
        """`origin.NAME`, with the scope the receiver is read in asked too."""
        if not self.held.means_it(origin):
            return False
        first = _PART.match(origin or "")
        if (
            at < 0 or first is None or "(" in (origin or "") or origin in self.held.sources
            or first.group() in ("exports", "module")
        ):
            return True
        word = first.group()
        if word not in self.asked and len(self.asked) >= _HOLDERS:
            return False
        self.asked.add(word)
        names = self.scopes.names(word)
        use = names.uses.get(at)
        return use is not None and any(map(self._a_module, names.binds.get(use.scope, ())))

    def _a_module(self, bind) -> bool:
        origin = bind.origin or ""
        quoted = re.search(r"""\b(?:require|import)\(['"]([^'"]+)['"]\)\)?$""", origin)
        origin = quoted.group(1) if quoted else origin
        last = bind.original or ""
        return not {origin, f"{origin}.{last}", origin + last}.isdisjoint(self.held.modules)

    def bare(self, occ):
        use = self.names.uses.get(occ.byte) if occ.certain else None
        if use is None:
            return None
        bind = use.bind
        if use.short == "from":
            return True if self._ours(bind) else (None if bind.unknown else False)
        if use.scope in self.good:
            if bind is not None and bind.spells and not self._ours(bind):
                return None  # `except ImportError: from .other import NAME`
            return "key" if use.short == "key" and use.into not in self.held.handed else True
        if (bind is not None and bind.unknown) or use.scope in self.open:
            return None
        return False

    def member(self, occ):
        if self._means_it(occ.origin, occ.origin_at):
            return True
        if occ.origin in ("exports", "module.exports") and self.top in self.good:
            return True
        if occ.kind == "source" and occ.origin_at < 0:
            return False
        return False if occ.origin == "" or occ.on_self else None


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


class _Text:
    """What one file's text says about modules and ONE name, read once."""

    def __init__(self, body: Optional[str], python: bool, name: str):
        self.body = body
        text = body or ""
        self.has_name = body is None or re.search(word_pattern(name), text) is not None
        #: specifier -> the names the file holds that whole module under
        self.holds: dict[str, set[str]] = {}
        #: specifiers everything is taken or handed on from
        self.stars: set[str] = set()
        #: specifiers and names handed on whole: `module.exports = X`
        self.handed: set[str] = set()
        #: specifier -> names read straight off it: `require('./x').name`
        self.inline: dict[str, set[str]] = {}
        #: `a.b.NAME`, as parts, and `{ NAME } = a.b` with NAME last, by first part
        self.chains: dict[str, list[tuple[str, ...]]] = {}
        #: Python: original name -> its aliases, filled when first asked for
        self.aliases: Optional[dict[str, set[str]]] = None
        #: `NAME = something.NAME` in a statement, or `NAME` taken apart from something
        self.rebinds = False
        #: `exports.NAME = something.NAME`
        self.exports = False
        if python:
            self._python(text)
        else:
            self._javascript(text, name)
        if self.has_name and body is not None:
            self._name(text, name, python)

    def _python(self, text: str) -> None:
        self.stars = set(python_star_modules(text)) if "*" in text else set()
        if "import" not in text:
            return
        for m in _PY_IMPORT.finditer(text.replace("\\\n", " ")):
            for one in m.group(1).split(","):
                words = one.split()
                if words:
                    held = words[2] if len(words) > 2 and words[1] == "as" else words[0]
                    self.holds.setdefault(words[0], set()).add(held)

    def _javascript(self, text: str, name: str) -> None:
        for has_one, pattern in _JS_HOLDS:
            if has_one.search(text):
                for m in pattern.finditer(text):
                    self.holds.setdefault(m.group(2), set()).add(m.group(1))
        if _CALLS_REQUIRE.search(text) or _CALLS_IMPORT.search(text):
            for m in _JS_INLINE.finditer(text):
                self.inline.setdefault(m.group(1), set()).add(m.group(2))
            for m in _JS_AWAITED.finditer(text):
                self.inline.setdefault(m.group(2), set()).update(_PART.findall(m.group(1)))
            for m in _JS_THEN.finditer(text):
                if m.group(2):
                    self.holds.setdefault(m.group(1), set()).add(m.group(2))
                else:
                    self.inline.setdefault(m.group(1), set()).update(_PART.findall(m.group(3)))
        if "export" not in text:
            return
        self.stars = {m.group(1) for m in _JS_STAR.finditer(text)}
        if "module.exports" in text or "__exportStar" in text or "default" in text:
            for m in _JS_HANDS_ON.finditer(text):
                self.handed.add(m.group(1) or m.group(2))
        for m in _JS_ASSIGN.finditer(text):
            self.handed.update(one.group(1) or one.group(2) for one in _JS_ANY_ONE.finditer(m.group(1)))

    def _name(self, text: str, name: str, python: bool) -> None:
        if re.search(rf"\.\s*{word_pattern(name)}", text):
            for m in _CHAIN.finditer(text):
                if name in m.group():
                    parts = tuple(_PART.findall(m.group()))
                    if name in parts:
                        self.chains.setdefault(parts[0], []).append(parts)
        for m in _TAKEN_APART.finditer(text):
            if name in m.group(1) and name in _PART.findall(m.group(1)):
                parts = (*_PART.findall(m.group(2)), name)
                self.chains.setdefault(parts[0], []).append(parts)
                self.rebinds = True
        word = word_pattern(name)
        gets = rf"[^=\n]{{0,200}}=(?!=)[^\n]{{0,300}}?\.[ \t]*{word}"
        before = r"^[ \t]*(?:[\w \t,]{1,200},[ \t]*)?" if python else r"\b(?:const|let|var)[ \t]+"
        self.rebinds = self.rebinds or re.search(before + word + gets, text, re.M) is not None
        self.exports = not python and re.search(rf"\bexports\.{word}" + gets, text) is not None

    def reads(self, name: str, direct: set[tuple[str, ...]], via: set[tuple[str, ...]], every: set[str]) -> bool:
        """`X.NAME` with X in *direct*, or X in *via* and only *every* between."""
        for held in direct:
            n = len(held)
            if any(len(p) > n and p[n] == name and p[:n] == held for p in self.chains.get(held[0], ())):
                return True
        for held in via:
            n = len(held)
            for parts in self.chains.get(held[0], ()):
                if parts[:n] != held:
                    continue
                for i in range(n, len(parts)):
                    if i > n and parts[i] == name:
                        return True
                    if parts[i] not in every:
                        break
        return False


#: State a module binds: a constant or a variable, never a member of a class.
_BOUND_KINDS = frozenset(STATE_KINDS) - MEMBER_KINDS


class _Walk:
    """One name followed from the file that defines it to every file that takes it."""

    def __init__(self, index, start: str, name: str, read):
        self.name = name
        self.start = start
        self.languages = _languages(index)
        self.source_files: set[str] = set(index.source_files)
        self.imports = index.imports
        self._read = read
        self._texts: dict[str, _Text] = {}
        #: Files with a definition of their own under the name. A constant or a variable is
        #: none: `const helper = core.helper` is this very name, bound again.
        self.defined = {
            s.get("file") for s in index.symbols
            if s.get("name") == name and not s.get("parent") and s.get("kind") not in _BOUND_KINDS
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
        #: Every name in ``spaces``.
        self.every: set[str] = set()
        self.uses: set[str] = set()
        self.how: dict[str, Held] = {}
        self.came_from: dict[str, str] = {}

    def text(self, path: str) -> _Text:
        if path not in self._texts:
            self._texts[path] = _Text(self._read(path), self.python(path), self.name)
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

    def _state(self, src: str) -> tuple:
        # ⚠ `uses` counts: a file that gives the name before it is seen to use
        # it (its own definition beside a module it holds) was dropped.
        return src in self.gives, src in self.uses, len(self.spaces.get(src, ())), self.how[src].size()

    def _take(self, src: str, imp: dict, target: str) -> bool:
        """Record what *src* gets through *imp*; True when that is new."""
        held = self.how.setdefault(src, Held(self.every))
        before = self._state(src)
        text = self.text(src)
        held.handed = text.handed
        if target in self.gives:
            wanted, bare = self._asks(imp)
            if wanted:
                self.uses.add(src)
                held.sources.add(imp["specifier"])
                if bare:
                    held.bare = True
                    self.gives.add(src)
            elif self.takes_all(src, imp):
                held.bare = held.star = True
                if text.has_name:
                    self.uses.add(src)
                self.gives.add(src)
            elif self.name in text.inline.get(imp["specifier"], ()):
                self.uses.add(src)
                held.sources.add(imp["specifier"])
                self._handed_on(src, held, text)
        taken = self._modules_taken(imp, target)
        holders = self._holders(src, imp, target)
        if holders or taken:
            held.modules.add(imp["specifier"])
            names = {h for h in holders | taken if "." not in h}
            self.spaces.setdefault(src, set()).update(names)
            self.every |= names
            near = {tuple(h.split(".")) for h in (holders if target in self.gives else set()) | taken}
            far = {tuple(h.split(".")) for h in (holders if self.spaces.get(target) else set()) | taken}
            # Only what the last look at this file did not have.
            near -= held.direct
            far = far - held.via if held.looked == len(self.every) else far
            held.looked = len(self.every)
            held.direct |= near
            held.via |= far
            if text.body is None or text.reads(self.name, near, far, self.every):
                self.uses.add(src)
                self._handed_on(src, held, text)
            if holders and target in self.gives and not self.python(src) and text.handed & (holders | {imp["specifier"]}):
                self.gives.add(src)
        return before != self._state(src)

    def _handed_on(self, src: str, held: Held, text: _Text) -> None:
        """*src* reads the name off a module: does it bind it, for others to take?"""
        if text.body is None:
            self.gives.add(src)
        elif src not in self.defined and (text.rebinds or text.exports):
            held.bare = held.bare or text.rebinds
            held.hands_on = held.hands_on or text.exports
            self.gives.add(src)

    def _asks(self, imp: dict) -> tuple[bool, bool]:
        """``(is the name taken by this import, is it bound, or handed on, as itself)``."""
        names = imp.get("names") or ()
        if self.name not in names:
            return False, False
        exposed = imp.get("re_export_origins") or ()
        if exposed:
            # `export { other as NAME }` is another thing under the name.
            origins = [o for o in exposed if o.get("original") in (self.name, "default")]
            named = any(o.get("exposed") == self.name for o in origins)
            return named or any(o.get("original") == self.name for o in origins), named
        renamed = sum(
            original == self.name and alias != self.name for alias, original in (imp.get("aliases") or {}).items()
        )
        return True, names.count(self.name) > renamed

    def takes_all(self, src: str, imp: dict) -> bool:
        """`import *`, `export *` or `module.exports = require()`: the name passes though no file writes it."""
        text, spec = self.text(src), imp["specifier"]
        return spec in text.stars or spec in text.handed

    def _modules_taken(self, imp: dict, target: str) -> set[str]:
        """The names under which a file takes a module that *target* hands out.

        `from pkg import core` where `pkg` holds `core`: the name IS that module,
        so the use is `core.NAME`, with no step in between.
        """
        given = self.spaces.get(target)
        if not given:
            return set()
        names, aliases = imp.get("names") or (), imp.get("aliases") or {}
        renamed = {alias: original for alias, original in aliases.items() if original in given}
        out = set(renamed) | {n for n in names if n in given and n not in renamed.values()}
        out |= {o.get("exposed") or "" for o in imp.get("re_export_origins") or () if o.get("original") in given}
        return out - {""}

    def _holders(self, src: str, imp: dict, target: str) -> set[str]:
        """The names *src* holds *target* itself under."""
        names, spec = imp.get("names") or [], imp["specifier"]
        out = {
            o.get("exposed") or "" for o in imp.get("re_export_origins") or () if o.get("original") == "default"
        }
        if self.python(src):
            last = spec.rsplit(".", 1)[-1]
            if names == [last] and _module_name(target) == last:
                # `from . import core as c`: the alias is on the package's own record.
                # That record resolves to this file itself, so no edge holds it.
                out |= self._python_aliases(src).get(last) or {last}
            elif not names and spec not in self.text(src).stars:
                out |= self.text(src).holds.get(spec, set())
        else:
            out |= self.text(src).holds.get(spec, set())
        return out - {""}

    def _python_aliases(self, src: str) -> dict[str, set[str]]:
        """original name -> the aliases *src* imports it under."""
        text = self.text(src)
        if text.aliases is None:
            text.aliases = {}
            for record in self.imports.get(src, ()):
                for alias, original in (record.get("aliases") or {}).items():
                    text.aliases.setdefault(original, set()).add(alias)
        return text.aliases

    def beside(self, name: str) -> dict[str, int]:
        """The files that hold the module and write *name* off something the walk does not know."""
        out = {}
        for src, held in self.how.items():
            if not held.modules or src in self.uses or src == self.start:
                continue
            body = self.text(src).body or ""
            if name not in body:
                continue
            edit, unsure = uses_of(held, body, self.languages.get(src, ""), name, False)
            lines = [body.count("\n", 0, min(edit)) + 1] if edit else []
            if lines or unsure:
                out[src] = min(lines + unsure[:1])
        return out

    # ── A file whose supply of the name is not known ──────────────────────

    def unfollowed(self) -> Optional[dict]:
        """The first file that takes the name from one whose supply of it is unknown."""
        asked = [
            (src, target) for src in sorted(self.records) for target, imp in self.records[src]
            if target not in self.gives and self._by_name(src, imp)
        ]
        if not asked:
            return None
        behind = self._behind(self.start)
        clean: set[str] = set()
        known: dict[str, bool] = {}
        for src, target in asked:
            if target not in known:
                # A file that never writes the name has it by some route, and no
                # record holds one.
                known[target] = self._its_own(target) or (
                    self.text(target).has_name
                    and target not in behind and not self._leads_to_hidden(target, clean)
                )
            if not known[target]:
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

    def _by_name(self, src: str, imp: dict) -> bool:
        """Does *src* ask for the NAME, not for a whole module it calls that?"""
        origins = imp.get("re_export_origins")
        if self.name not in (imp.get("names") or ()):
            return bool(not self.python(src) and self.name in self.text(src).inline.get(imp["specifier"], ()))
        if origins:
            return any(o.get("original") == self.name for o in origins)
        return self.python(src) or self.name not in self.text(src).holds.get(imp["specifier"], ())

    def _its_own(self, path: str) -> bool:
        """Does *path* bind the name to some OTHER thing, in plain sight?"""
        if path in self.defined:
            return True
        text = self.text(path)
        if text.body is None:
            return False
        python = self.python(path)
        if python and posixpath.basename(path) in ("__init__.py", "__init__.pyi"):
            base = posixpath.join(posixpath.dirname(path), self.name)
            if {f"{base}.py", f"{base}.pyi", f"{base}/__init__.py"} & self.source_files:
                return True  # a submodule of that name
        if not text.has_name:
            return False
        for imp in self.imports.get(path, ()):
            if (
                self.name in (imp.get("aliases") or {}) or self._asks(imp)[1]
                or any(o.get("exposed") == self.name for o in imp.get("re_export_origins") or ())
            ):
                return True  # taken from somewhere, and that step is asked about itself
        from ._name_nodes import BARE, occurrences  # noqa: PLC0415

        lines = None
        for occ in occurrences(text.body, self.languages.get(path, ""), self.name):
            if occ.kind != BARE or not occ.defines or not (occ.binds_module or not python):
                continue
            lines = lines or text.body.split("\n")
            line = lines[occ.line - 1]
            if (python or not line[:1].isspace()) and not re.search(
                rf"\.\s*{word_pattern(self.name)}|\b(?:require|import|import_module)\s*\(", line
            ):
                return True
        return False

    def _behind(self, start: str) -> set[str]:
        """Every file with an import path to *start*."""
        seen, queue = {start}, deque([start])
        while queue:
            for src, _imp in self.importers.get(queue.popleft(), ()):
                if src not in seen:
                    seen.add(src)
                    queue.append(src)
        return seen

    def _leads_to_hidden(self, path: str, clean: set[str]) -> bool:
        """Is *path*, or a file it imports, one that hands names out at run time?

        ``clean``: the files already found not to, for all the calls of one walk.
        """
        stack = [path]
        while stack:
            here = stack.pop()
            if here in clean:
                continue
            clean.add(here)
            body = self.text(here).body
            if body is None or (_PY_HIDDEN if self.python(here) else _JS_HIDDEN).search(body):
                return True
            stack.extend(target for target, _imp in self.records.get(here, ()))
        return False


def _module_name(path: str) -> str:
    stem = specifier_stem(path)
    return posixpath.basename(posixpath.dirname(path)) if stem == "__init__" else stem


# ── Go: a package is one set of names, in as many files as it likes ────────

_GO_SKIP = re.compile(r"\s+|//[^\n]*|/\*.*?\*/", re.S)
_GO_PACKAGE = re.compile(r"package\s+(\w+)")
_GO_DOT = re.compile(r"""^[ \t]*(?:import[ \t]+)?\.[ \t]*["`]([^"`\n]+)["`]""", re.M)
_GO_IGNORE = re.compile(r"^//(?:go:build[ \t]+ignore|[ \t]*\+build[ \t]+ignore)\b", re.M)


def go_package_files(index, sym_file: str, read: Callable[[str], Optional[str]]) -> list[str]:
    """The other files of *sym_file*'s Go package: same folder, same `package` clause.

    A file marked `//go:build ignore` is a program of its own.
    """
    if not sym_file.endswith(".go"):
        return []
    folder = posixpath.dirname(sym_file)
    package, alone = _go_package(read(sym_file))
    if alone:
        return []
    return [
        f for f in sorted(index.source_files)
        if f != sym_file and f.endswith(".go") and posixpath.dirname(f) == folder
        and _go_package(read(f)) in ((package, False), (None, False))
    ]


def go_dot_importers(index, sym_file: str, read: Callable[[str], Optional[str]]) -> list[str]:
    """Files of OTHER packages that `import . "x"` where x is *sym_file*'s folder.

    A test in `package lib_test` beside the code is the common one. The path is
    matched by its end: the module's own name is in a `go.mod`, which is not
    read, so one that fits by chance is named as well. ⚠ The import extractor
    has no record of a dot import on a line of its own (ledger L-512), so the
    files of the folder are read whatever the records say.
    """
    if not sym_file.endswith(".go"):
        return []
    folder = posixpath.dirname(sym_file)
    package = _go_package(read(sym_file))[0]
    records = getattr(index, "imports", None) or {}

    def is_it(path: str) -> bool:
        return not folder or path == folder or path.endswith("/" + folder)

    out = []
    for f in sorted(index.source_files):
        if not f.endswith(".go"):
            continue
        beside = posixpath.dirname(f) == folder
        if not beside and (not folder or not any(is_it(imp["specifier"]) for imp in records.get(f, ()))):
            continue
        text = read(f) or ""
        if any(is_it(m.group(1)) for m in _GO_DOT.finditer(text)) and _go_package(text)[0] != package:
            out.append(f)
    return out


def _go_package(text: Optional[str]) -> tuple[Optional[str], bool]:
    """``(the package's name, is the file built on its own)``.

    ⚠ Read past the comments in front of it: "package lib is an example" at the
    start of a comment's line is no clause.
    """
    text = (text or "").lstrip("\ufeff")
    at = 0
    while m := _GO_SKIP.match(text, at):
        at = m.end()
    clause = _GO_PACKAGE.match(text, at)
    return clause.group(1) if clause else None, _GO_IGNORE.search(text, 0, at) is not None
