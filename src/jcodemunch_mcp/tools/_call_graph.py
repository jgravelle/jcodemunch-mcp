"""Shared AST-derived call-graph computation.

Strategy
--------
call_references (v8+): Store call sites in the index. When available,
use _callers_by_name (caller lookup) and sym.call_references (callee lookup)
for precise AST-derived call graphs.

Fallback (v7 and earlier): No call-site data is stored in the index. Callers
and callees are derived at query time using text heuristics:

Callers (who calls symbol X?):
  1. Find files that import X's defining file (import graph, same as blast radius).
  2. Within each importer, check which indexed symbols' source bodies mention
     X's name as a word token.

Callees (what does symbol X call?):
  1. Extract X's source body (by line range from file content).
  2. Find files that X's file imports (import graph).
  3. Within each imported file, check which indexed symbols' names appear in
     X's body.

Fallback heuristics are approximate (no type resolution, no dynamic dispatch
awareness), consistent with the rest of jCodemunch's AST-level analysis.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import deque
from typing import TYPE_CHECKING, Optional

# THE word rule lives in a leaf every layer can import; never rebuild it here.
from ..word_rule import word_pattern

if TYPE_CHECKING:
    from ..storage import IndexStore
    from ..storage.index_store import CodeIndex


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _word_match(content: str, name: str) -> bool:
    """Return True if *name* appears as a word token in *content*."""
    return bool(re.search(word_pattern(name), content))


def _word_starts(content: str, name: str) -> list[int]:
    """Offsets in *content* where *name* starts as a word token, in one scan.

    Occurrences that overlap an earlier one are not listed; they share a
    character with it, so a caller that maps offsets to lines loses nothing.
    """
    return [m.start() for m in re.finditer(word_pattern(name), content)]


_WORD_RE = re.compile(r"\w+")
_WORD_ONLY_RE = re.compile(r"\w+")
# Every character ``str.splitlines`` cuts on. A name holding one can match
# across two lines of the text, which a per-line index cannot see.
_LINE_SEP_RE = re.compile("[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


def words_of(text: str) -> list[str]:
    """Each ``\\w+`` run of *text*, in order."""
    return _WORD_RE.findall(text)


def is_one_word(name: str) -> bool:
    """True if *name* is made of word characters only (a plain identifier)."""
    return _WORD_ONLY_RE.fullmatch(name) is not None


def adjacent_word_pairs(text: str) -> list[tuple[str, str, str]]:
    """``(word, separator, next word)`` for each two adjacent ``\\w+`` runs of *text*."""
    pairs: list[tuple[str, str, str]] = []
    previous, previous_end = None, 0
    for match in _WORD_RE.finditer(text):
        if previous is not None:
            pairs.append((previous, text[previous_end:match.start()], match.group()))
        previous, previous_end = match.group(), match.end()
    return pairs


class FileWords:
    """Which lines of one file name what, from ONE pass over its text.

    For a caller that asks ``_word_match`` about many names against the same
    file (LEDGER L-150: one question per function, each a whole-file search).
    ``lines_naming(name)`` is the ascending list of line indices where
    ``_word_match(line, name)`` holds. Every line separator is a non-word
    character, so for a name that holds none that is the same answer a search
    over any subset of the lines joined by ``"\\n"`` gives.

    ⚠ **Precondition: the name holds no line separator.** ``spans_lines(name)``
    says whether it does; such a name can match across two lines, so its
    caller must search the text itself. ``lines_naming`` raises on one
    rather than answer "no line".

    A name made only of word characters is a dictionary read. Any other name
    (``do-thing``, ``ns::f``, ``$x``, ``save!``) is searched only on the lines
    that hold its rarest word, because each ``\\w+`` run inside a matched name
    is a whole word of the line. When asking those lines would cost more than
    reading the whole text (their characters plus ``_ASK_COST`` each, against
    the text's characters), and for a name with no word character (an
    operator), the text is searched once for that name instead. Answers are
    kept per name, so two hundred overloads of one name cost one lookup.

    ``names`` asks only whether a line exists and stops at the first one, by
    either route; ``lines_naming`` lists them all. A caller that needs
    existence must ask ``names``: listing every line of a name that is on
    every line costs a full scan where the first match would have done.

    ⚠ **A search of the text is the floor, not zero.** N distinct compound
    names whose every word is on most lines cost N searches of the text,
    which is what asking ``_word_match`` once per name costs.

    ⚠ Holds the file's lines and one list entry per distinct word per line:
    several times the text. Build it for a file asked about more than once.
    """

    __slots__ = ("_lines", "_by_word", "_by_name", "_named", "_chars", "_text", "_line_starts")

    # What asking one line costs beyond reading its characters, in characters
    # of a scan (a substring test and, on a hit, one ``_word_match`` call).
    _ASK_COST = 16

    def __init__(self, content: str) -> None:
        self._lines = content.splitlines()
        by_word: dict[str, list[int]] = {}
        for i, line in enumerate(self._lines):
            for word in set(_WORD_RE.findall(line)):
                by_word.setdefault(word, []).append(i)
        self._by_word = by_word
        self._by_name: dict[str, list[int]] = {}
        self._named: dict[str, bool] = {}
        self._chars = sum(len(line) for line in self._lines) + len(self._lines)
        self._text: Optional[str] = None
        self._line_starts: list[int] = []

    def _joined(self) -> str:
        if self._text is None:
            starts, offset = [], 0
            for line in self._lines:
                starts.append(offset)
                offset += len(line) + 1
            self._line_starts = starts
            self._text = "\n".join(self._lines)
        return self._text

    def _scan(self, name: str) -> list[int]:
        """Lines naming *name*, from one scan of the text joined by newlines."""
        text = self._joined()
        found: list[int] = []
        for offset in _word_starts(text, name):
            line = bisect_right(self._line_starts, offset) - 1
            if not found or found[-1] != line:
                found.append(line)
        return found

    def _candidates(self, name: str) -> Optional[list[int]]:
        """The lines worth asking about a compound *name*, or None to search the text.

        None when *name* has no word to narrow by, and when asking the lines
        that hold its rarest word would cost more than reading the text.
        """
        words = _WORD_RE.findall(name)
        if not words:
            return None
        rarest = min((self._by_word.get(w, []) for w in words), key=len)
        lines = self._lines
        asking = self._ASK_COST * len(rarest)
        if asking > self._chars:
            return None
        asking += sum(len(lines[i]) for i in rarest)
        return None if asking > self._chars else rarest

    @property
    def line_count(self) -> int:
        return len(self._lines)

    def words(self):
        """The distinct words of the file (each ``\\w+`` run of any line)."""
        return self._by_word.keys()

    def word_pairs(self) -> set[tuple[str, str, str]]:
        """Every ``(word, separator, next word)`` of two adjacent words on a line.

        A line that names ``do-thing`` holds the pair ``("do", "-", "thing")``,
        so a file without that pair cannot name it. Far more selective than
        either word. Not kept: one pass over the lines per call.
        """
        pairs: set[tuple[str, str, str]] = set()
        for line in self._lines:
            pairs.update(adjacent_word_pairs(line))
        return pairs

    def lines_naming(self, name: str) -> list[int]:
        """Ascending indices of the lines that name *name* as a word."""
        found = self._by_name.get(name)
        if found is not None:
            return found
        if _LINE_SEP_RE.search(name):
            raise ValueError("a name holding a line separator cannot be answered per line")
        if _WORD_ONLY_RE.fullmatch(name):
            found = self._by_word.get(name, [])
        else:
            candidates = self._candidates(name)
            if candidates is None:
                found = self._scan(name)
            else:
                lines = self._lines
                found = [i for i in candidates if name in lines[i] and _word_match(lines[i], name)]
        self._by_name[name] = found
        self._named[name] = bool(found)
        return found

    @staticmethod
    def spans_lines(name: str) -> bool:
        """True if *name* holds a line separator and so cannot be asked here."""
        return _LINE_SEP_RE.search(name) is not None

    def names(self, name: str) -> bool:
        """True if any line names *name*. Stops at the first one."""
        named = self._named.get(name)
        if named is not None:
            return named
        if _LINE_SEP_RE.search(name):
            raise ValueError("a name holding a line separator cannot be answered per line")
        if _WORD_ONLY_RE.fullmatch(name):
            named = name in self._by_word
        else:
            candidates = self._candidates(name)
            if candidates is None:
                named = _word_match(self._joined(), name)
            else:
                lines = self._lines
                named = any(name in lines[i] and _word_match(lines[i], name) for i in candidates)
        self._named[name] = named
        return named

    def names_outside(self, name: str, start: int, end: int) -> bool:
        """True if a line outside ``[start, end)`` names *name*.

        The lines kept are those of ``lines[:start] + lines[end:]``, read the
        way a slice reads them: an ``end`` at or before ``start`` removes
        nothing, and a negative bound counts from the end of the file.
        """
        found = self.lines_naming(name)
        if not found:
            return False
        count = len(self._lines)
        if start < 0:
            start = max(0, count + start)
        if end < 0:
            end = max(0, count + end)
        return found[0] < start or found[-1] >= end


# Symbol kinds whose body holds declarations only, never a call, per language.
# A Go `type X interface { DeleteItem(id string) error }` names a method it
# declares; with its methods unindexed, the text pass read that as a call
# once same-package peers made the interface's file a candidate (L-262).
_NO_CODE_KINDS: dict[str, frozenset[str]] = {
    "go": frozenset({"type", "interface", "struct"}),
}


def _same_named_declarations_removed(
    file_lines: list[str], sym: dict, decl_lines: Optional[set], name: str
) -> str:
    """*sym*'s body with the first mention of *name* removed on every line
    where a symbol called *name* is declared (L-262 review).

    A declaration names itself: `func (g *Group) Use()` beside the target
    `Engine.Use`, or an interface whose body declares `DeleteItem`, is not a
    call. Only another mention can be one, so a wrapper whose body calls the
    target is still found.
    """
    line = sym.get("line", 0)
    if not line:
        return ""
    end_line = sym.get("end_line", line)
    if not decl_lines:
        return _symbol_body(file_lines, sym)
    out: list[str] = []
    pattern = re.compile(word_pattern(name))
    for n in range(max(1, line), min(len(file_lines), end_line) + 1):
        text = file_lines[n - 1]
        if n in decl_lines:
            text = pattern.sub(" ", text, count=1)
        out.append(text)
    return "\n".join(out)


def _symbol_body(file_lines: list[str], sym: dict) -> str:
    """Slice *file_lines* to the lines covered by *sym* (1-indexed)."""
    line = sym.get("line", 0)
    end_line = sym.get("end_line", line)
    if not line:
        return ""
    start_idx = max(0, line - 1)
    end_idx = min(len(file_lines), end_line)
    return "\n".join(file_lines[start_idx:end_idx])


def build_symbols_by_file(index: "CodeIndex") -> dict[str, list[dict]]:
    """Build ``{file_path: [symbol_dicts]}`` from *index.symbols*."""
    result: dict[str, list[dict]] = {}
    for sym in index.symbols:
        f = sym.get("file")
        if f:
            result.setdefault(f, []).append(sym)
    return result


class _ContentCache:
    """Per-traversal memo of file content + split lines.

    A file's content is invariant during a single BFS call, but the traversal
    re-reads the same importer/source files once per visited node (callers BFS
    re-reads an importer for every target whose file it imports). Memoizing the
    storage read and the ``splitlines()`` turns that from O(nodes x files) into
    O(distinct files) without touching the matching logic, so results are
    byte-identical — only redundant I/O is removed. Threaded in as an optional
    argument so direct callers of the finders keep their original behavior.
    """

    __slots__ = ("_store", "_owner", "_repo", "_index", "_content", "_lines")

    def __init__(
        self, store: "IndexStore", owner: str, repo_name: str,
        index: Optional["CodeIndex"] = None,
    ):
        self._store = store
        self._owner = owner
        self._repo = repo_name
        # With the index, a read checks the file against it instead of opening
        # a SQLite connection per file (L-262 review round 4 measured that as most of the call).
        self._index = index
        self._content: dict[str, Optional[str]] = {}
        self._lines: dict[str, list[str]] = {}

    def content(self, file_path: str) -> Optional[str]:
        if file_path not in self._content:
            if self._index is None:
                self._content[file_path] = self._store.get_file_content(
                    self._owner, self._repo, file_path
                )
            else:
                self._content[file_path] = self._store.get_file_content(
                    self._owner, self._repo, file_path, _index=self._index
                )
        return self._content[file_path]

    def lines(self, file_path: str) -> list[str]:
        cached = self._lines.get(file_path)
        if cached is None:
            content = self.content(file_path)
            cached = content.splitlines() if content else []
            self._lines[file_path] = cached
        return cached


class _CalleeNameIndex:
    """Per-traversal memo of the callee ``name -> definitions`` map.

    ``symbols_by_file`` is invariant during one traversal, yet
    ``_callees_from_references`` rebuilt this whole-repository map on every
    visited node carrying call references: O(nodes x symbols) where O(symbols)
    would do. @rknighton measured the traversal, not the function
    (`direction="both"`, `depth=3`, session result cache invalidated per
    sample, 22 pairs): django 9.25s -> 1.26s (45,561 symbols, 244 nodes with
    references), fastapi 399ms -> 315ms, and a Q=1 express control whose 99%
    interval on the paired saving spans zero. **The gain scales with the number
    of nodes that resolve callees; a small or narrow traversal sees none.**

    Built on FIRST LOOKUP, never in ``__init__``. ``symbols_by_file`` is built
    before the direction branch in ``get_call_hierarchy``, so an eager build
    would charge a full symbol pass to ``direction="callers"``, which never
    resolves a callee.

    Entries are ``(container_path, symbol)`` where *container_path* is the
    ``symbols_by_file`` KEY, not ``symbol["file"]``. ``build_symbols_by_file``
    makes those agree, but a caller-supplied mapping need not, and resolving
    through the key is what keeps this byte-identical to the scan it replaces
    rather than merely equivalent on well-formed input.

    Threaded in as an optional argument so direct callers of the finders keep
    their original behavior, exactly like ``_ContentCache``.
    """

    __slots__ = ("_symbols_by_file", "_index")

    def __init__(self, symbols_by_file: dict[str, list[dict]]):
        self._symbols_by_file = symbols_by_file
        self._index: Optional[dict[str, list[tuple[str, dict]]]] = None

    def matches(self, symbols_by_file: dict[str, list[dict]]) -> bool:
        """Whether this memo was built over *symbols_by_file* itself.

        A cache handed down a call chain must not answer for a different
        mapping than the one the caller is resolving against. Identity, not
        equality: the point is to catch a threading mistake, not to pay for a
        deep comparison on every node.
        """
        return self._symbols_by_file is symbols_by_file

    def get(self, name: str) -> list[tuple[str, dict]]:
        if self._index is None:
            built: dict[str, list[tuple[str, dict]]] = {}
            for file_path, syms in self._symbols_by_file.items():
                for s in syms:
                    s_name = s.get("name", "")
                    if s_name:
                        built.setdefault(s_name, []).append((file_path, s))
            self._index = built
        return self._index.get(name, [])


# ---------------------------------------------------------------------------
# Direct caller / callee finders
# ---------------------------------------------------------------------------

#: Languages whose files call each other with NO import between the two files.
#: Two files of one Go package, two classes of one Java package and two C#
#: files of one namespace need none; a Rust path call
#: (``crate::flags::config::args()``) needs no ``use``; a Ruby ``require`` is
#: global to the process; Kotlin (one package), Swift (one module) and PHP
#: (one namespace, or an autoloader) are the same. For these the import graph
#: cannot say which files may call a function, so "no importer calls it" is
#: not "nothing calls it" (LEDGER L-165).
#:
#: ⚠ A property of the LANGUAGE, not of what a parser records: whether a
#: language's calls are recorded at all is asked of the index
#: (``get_dead_code_v2._files_read_as_text``), never of a list.
#: Kotlin, Swift and PHP record no call today (L-158) and are read as text; they
#: are listed so the fix for that inherits this rule.
#: ⚠⚠ **Python, JavaScript, TypeScript and Dart must stay out.** A file there calls
#: only what it imports or defines, so a same-named call in a file that does
#: not import the function is a call of another function.
LANGUAGES_CALLED_ACROSS_FILES_WITHOUT_AN_IMPORT: frozenset[str] = frozenset(
    {"go", "java", "csharp", "rust", "ruby", "kotlin", "swift", "php"}
)

#: The names a language gives a constructor, where that name is a fixed word
#: nothing ever calls: ``T()`` records a call of ``T`` and ``new K()`` a call
#: of ``K``, so a search for a caller of ``__init__`` or ``constructor`` finds
#: none however often the class is created (LEDGER L-167).
#:
#: ⚠ A language belongs here only when creating a class RECORDS a call of the
#: class's name. Ruby's ``initialize`` is a fixed word too and is left out:
#: ``T.new(1)`` records ``new``, so there is no call of ``T`` to count (L-169).
CONSTRUCTOR_WORDS: dict[str, frozenset[str]] = {
    "python": frozenset({"__init__", "__new__"}),
    "javascript": frozenset({"constructor"}),
    "typescript": frozenset({"constructor"}),
    "tsx": frozenset({"constructor"}),
}

def constructors_as_their_classes(symbols, importers: dict[str, list[str]]) -> list[dict]:
    """Each fixed-word constructor, once per class whose creation runs it.

    A row is the CLASS's symbol (its name, file and lines) carrying the
    CONSTRUCTOR's id and kind. Asking "does this function have a caller" of
    such a row asks whether the class is created, by whatever rule the asker
    applies to a function; an answer of yes is filed under the constructor.

    A class that is created runs the constructor it inherits, and a subclass's
    own constructor is taken to call up, so a constructor gets a row for its
    own class and for every descendant. *importers* maps a file to the files
    that import it (``{}`` when the index has no import graph).

    ⚠⚠ **A subclass is joined to its base by name ONLY in the base's own file
    or a file that imports it.** These languages must import a class to extend
    it, so a same-named base anywhere else is another class, and a subclass is
    never in another language than its imports reach. The first version
    joined by name across the whole index: it cleared the constructor of an
    unimported ``Base`` whenever any ``Kid(Base)`` was created, and a name
    shared by N bases and their subclasses cost N squared rows (review of
    L-167: 1.47 s to 15.21 s at 800 files).
    ⚠ A subclass that reaches its base through a re-export is therefore not
    joined. Toward reporting.
    ⚠ Bases come from ``get_class_hierarchy._parse_bases``, which reads a bare
    capitalised name; ``a.Base`` joins nothing (L-169). What follows
    ``implements`` is cut off first: implementing a class runs no constructor.
    ⚠ Two classes of one name in one file are both taken as the base, and a
    subclass constructor that never calls up still counts for its ancestors
    (JavaScript requires the call; Python does not). Toward not reporting.
    """
    from .get_class_hierarchy import _parse_bases, _strip_comments  # noqa: PLC0415  (it imports nothing of ours)

    classes_by_id: dict[str, dict] = {}
    # (base name, file of the subclass) -> the subclasses
    children: dict[tuple[str, str], list[dict]] = {}
    for sym in symbols:
        if sym.get("kind") != "class":
            continue
        if (sym.get("language") or "") not in CONSTRUCTOR_WORDS or not sym.get("id") or not sym.get("name"):
            continue
        classes_by_id[sym["id"]] = sym
        # Cut `implements` off the comment-free text: a comment naming the word
        # (`/* not implements X */`) must not end the base list (L-261).
        extends = re.split(r"\simplements\s", _strip_comments(sym.get("signature") or "", sym.get("language")), maxsplit=1)[0]
        for base in _parse_bases(extends, sym.get("language")):
            children.setdefault((base, sym.get("file") or ""), []).append(sym)
    if not classes_by_id:
        return []
    rows: list[dict] = []
    for sym in symbols:
        if sym.get("kind") != "method" or not sym.get("id"):
            continue
        if sym.get("name") not in CONSTRUCTOR_WORDS.get(sym.get("language") or "", ()):
            continue
        own = classes_by_id.get(sym.get("parent") or "")
        if own is None:
            continue
        seen: set[str] = set()
        pending = [own]
        while pending:
            cls = pending.pop()
            if cls["id"] in seen:
                continue
            seen.add(cls["id"])
            rows.append({**cls, "id": sym["id"], "kind": "method"})
            cls_file = cls.get("file") or ""
            for where in (cls_file, *importers.get(cls_file, ())):
                pending.extend(children.get((cls["name"], where), ()))
    return rows

def _callers_from_references(
    index: "CodeIndex",
    sym: dict,
    reverse_adj: dict[str, list[str]],
) -> list[dict]:
    """Return callers using stored call_references data (AST-based).

    Uses the _callers_by_name reverse index (lazy-built on first access).
    Keyed by (caller_file, called_name) to avoid bare-name collisions between
    different files (e.g. auth.py::process vs data.py::process).
    Only returns callers from files that import sym's file (via reverse_adj).
    """
    get_callers = getattr(index, "get_callers_by_name", None)
    callers_by_name = get_callers() if get_callers else None
    if not callers_by_name:
        return []

    sym_name: str = sym.get("name", "")
    sym_file: str = sym.get("file", "")
    if not sym_name or not sym_file:
        return []

    # Files that import sym's file + sym's own file (for same-file callers)
    importing_files = set(reverse_adj.get(sym_file, []))
    search_files = importing_files | {sym_file}

    # Look up by (file, sym_name) for each candidate file
    sym_id = sym.get("id", "")
    results: list[dict] = []

    for candidate_file in search_files:
        for cid in callers_by_name.get((candidate_file, sym_name), []):
            if cid == sym_id:
                continue  # Skip self-reference
            caller = index._symbol_index.get(cid)
            if caller:
                caller_file = caller.get("file", "")
                if caller_file and caller_file in search_files:
                    results.append({
                        "id": cid,
                        "name": caller.get("name", ""),
                        "kind": caller.get("kind", ""),
                        "file": caller_file,
                        "line": caller.get("line", 0),
                        "resolution": "ast_resolved",
                    })
    return results


def _callees_from_references(
    index: "CodeIndex",
    sym: dict,
    symbols_by_file: dict[str, list[dict]],
    callee_index: Optional["_CalleeNameIndex"] = None,
    renames: Optional[dict[str, str]] = None,
) -> list[dict]:
    """Return callees using stored call_references data (AST-based).

    Resolves the names in sym.call_references to actual symbol dicts.
    Uses a name→symbols index for O(1) lookup instead of O(N) scan.

    Pass *callee_index* (a ``_CalleeNameIndex``) to share that map across a BFS
    traversal; when omitted, it is built per call as before.
    """
    call_refs = sym.get("call_references", [])
    if not call_refs:
        return []

    if callee_index is None or not callee_index.matches(symbols_by_file):
        callee_index = _CalleeNameIndex(symbols_by_file)

    sym_name = sym.get("name", "")
    sym_file = sym.get("file", "")
    seen_ids: set[str] = set()
    results: list[dict] = []

    for called_name in call_refs:
        definitions = callee_index.get(called_name)
        if not definitions and renames and called_name in renames:
            # (L-360) A local alias names nothing; the name it was imported
            # under does. Report the callee by its own name.
            called_name = renames[called_name]
            definitions = callee_index.get(called_name)
        # Skip self-recursion
        if called_name == sym_name:
            continue
        # Look up in the same file first (local calls). EVERY same-named
        # definition in that file is emitted — the duplicate-name behavior here
        # is deliberately asymmetric with the cross-file branch below, and
        # collapsing it to one match would look like a speedup and be a
        # regression.
        if sym_file:
            for container, s in definitions:
                if container != sym_file:
                    continue
                cid = s.get("id", "")
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    results.append({
                        "id": cid,
                        "name": called_name,
                        "kind": s.get("kind", ""),
                        "file": sym_file,
                        "line": s.get("line", 0),
                        "resolution": "ast_resolved",
                    })
        # Also look in other files (imported calls) — the FIRST definition per
        # file only, in first-appearance order.
        seen_files: set[str] = set()
        for container, s in definitions:
            if container == sym_file or container in seen_files:
                continue
            seen_files.add(container)
            cid = s.get("id", "")
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                results.append({
                    "id": cid,
                    "name": called_name,
                    "kind": s.get("kind", ""),
                    "file": container,
                    "line": s.get("line", 0),
                    "resolution": "ast_inferred",
                })

    return results


def _lsp_callers(index: "CodeIndex", sym: dict, symbols_by_file: dict[str, list[dict]]) -> list[dict]:
    """Return callers from LSP-resolved edges stored in context_metadata."""
    lsp_edges = (getattr(index, "context_metadata", None) or {}).get("lsp_edges", [])
    if not lsp_edges:
        return []

    sym_name = sym.get("name", "")
    sym_file = sym.get("file", "")
    if not sym_name or not sym_file:
        return []

    results: list[dict] = []
    seen_ids: set[str] = set()
    symbol_index: dict[str, dict] = getattr(index, "_symbol_index", {})

    for edge in lsp_edges:
        # An LSP edge says: from caller_file, something called called_name,
        # and LSP resolved it to target_file:target_line.
        if edge.get("called_name") != sym_name:
            continue
        if edge.get("target_file") != sym_file:
            continue
        caller_file = edge.get("caller_file", "")
        if not caller_file:
            continue
        # Find the caller symbol in caller_file
        for candidate in symbols_by_file.get(caller_file, []):
            cid = candidate.get("id", "")
            if not cid or cid in seen_ids:
                continue
            # Check if the caller's line range encompasses the call site
            # (approximate: any symbol in that file that has this call_reference)
            call_refs = candidate.get("call_references", [])
            if sym_name in call_refs:
                seen_ids.add(cid)
                results.append({
                    "id": cid,
                    "name": candidate.get("name", ""),
                    "kind": candidate.get("kind", ""),
                    "file": caller_file,
                    "line": candidate.get("line", 0),
                    "resolution": "lsp_resolved",
                })
    return results


def _lsp_callees(index: "CodeIndex", sym: dict, symbols_by_file: dict[str, list[dict]]) -> list[dict]:
    """Return callees from LSP-resolved edges stored in context_metadata."""
    lsp_edges = (getattr(index, "context_metadata", None) or {}).get("lsp_edges", [])
    if not lsp_edges:
        return []

    sym_name = sym.get("name", "")
    sym_file = sym.get("file", "")
    if not sym_name or not sym_file:
        return []

    call_refs = sym.get("call_references", [])
    if not call_refs:
        return []

    results: list[dict] = []
    seen_ids: set[str] = set()

    for edge in lsp_edges:
        if edge.get("caller_file") != sym_file:
            continue
        called_name = edge.get("called_name", "")
        if called_name not in call_refs:
            continue
        target_file = edge.get("target_file", "")
        target_line = edge.get("target_line", 0)
        if not target_file:
            continue
        # Find the target symbol
        for candidate in symbols_by_file.get(target_file, []):
            cid = candidate.get("id", "")
            if not cid or cid in seen_ids:
                continue
            if candidate.get("name") == called_name:
                seen_ids.add(cid)
                results.append({
                    "id": cid,
                    "name": called_name,
                    "kind": candidate.get("kind", ""),
                    "file": target_file,
                    "line": candidate.get("line", 0),
                    "resolution": "lsp_resolved",
                })
                break  # Take the first match for this called_name in target_file
    return results


def _dispatch_callees(index: "CodeIndex", sym: dict, symbols_by_file: dict[str, list[dict]]) -> list[dict]:
    """Return concrete implementations for interface methods called by sym.

    If sym calls an interface method, dispatch_edges tell us which concrete
    types implement that method.  Returns those implementations with
    resolution="lsp_dispatch".
    """
    dispatch_edges = (getattr(index, "context_metadata", None) or {}).get("dispatch_edges", [])
    if not dispatch_edges:
        return []

    call_refs = sym.get("call_references", [])
    if not call_refs:
        return []

    results: list[dict] = []
    seen_ids: set[str] = set()

    for edge in dispatch_edges:
        method_name = edge.get("method_name", "")
        if method_name not in call_refs:
            continue
        impl_file = edge.get("impl_file", "")
        impl_line = edge.get("impl_line", 0)
        impl_name = edge.get("impl_name", "")
        if not impl_file:
            continue
        # Find the implementing symbol
        for candidate in symbols_by_file.get(impl_file, []):
            cid = candidate.get("id", "")
            if not cid or cid in seen_ids:
                continue
            cand_line = candidate.get("line", 0)
            cand_name = candidate.get("name", "")
            # Match by line if we have it, or by name
            if (impl_line and cand_line == impl_line) or (impl_name and cand_name == impl_name) or cand_name == method_name:
                seen_ids.add(cid)
                results.append({
                    "id": cid,
                    "name": cand_name,
                    "kind": candidate.get("kind", ""),
                    "file": impl_file,
                    "line": cand_line,
                    "resolution": "lsp_dispatch",
                    "dispatch_interface": edge.get("interface_name", ""),
                })
                break

    return results


def _dispatch_callers(index: "CodeIndex", sym: dict, symbols_by_file: dict[str, list[dict]]) -> list[dict]:
    """Return callers that invoke sym's method through an interface dispatch.

    If sym is a concrete implementation of an interface method, find callers
    that call the interface method (which dispatches to sym at runtime).
    """
    dispatch_edges = (getattr(index, "context_metadata", None) or {}).get("dispatch_edges", [])
    if not dispatch_edges:
        return []

    sym_name = sym.get("name", "")
    sym_file = sym.get("file", "")
    if not sym_name or not sym_file:
        return []

    # Find dispatch edges where sym is the implementation
    matching_interfaces: list[dict] = []
    for edge in dispatch_edges:
        if edge.get("impl_file") == sym_file and edge.get("impl_line") == sym.get("line", -1):
            matching_interfaces.append(edge)
        elif edge.get("impl_name") == sym_name and edge.get("impl_file") == sym_file:
            matching_interfaces.append(edge)

    if not matching_interfaces:
        return []

    # For each matching interface method, find callers of that interface method
    results: list[dict] = []
    seen_ids: set[str] = set()

    for edge in matching_interfaces:
        iface_method = edge.get("method_name", "")
        if not iface_method:
            continue
        # Find symbols that have this interface method in their call_references
        for file_syms in symbols_by_file.values():
            for candidate in file_syms:
                cid = candidate.get("id", "")
                if not cid or cid in seen_ids:
                    continue
                call_refs = candidate.get("call_references", [])
                if iface_method in call_refs:
                    seen_ids.add(cid)
                    results.append({
                        "id": cid,
                        "name": candidate.get("name", ""),
                        "kind": candidate.get("kind", ""),
                        "file": candidate.get("file", ""),
                        "line": candidate.get("line", 0),
                        "resolution": "lsp_dispatch",
                        "dispatch_interface": edge.get("interface_name", ""),
                    })

    return results


_C_SOURCE_SUFFIXES = (".c", ".cc", ".cpp", ".cxx")
_C_HEADER_SUFFIXES = (".h", ".hh", ".hpp", ".hxx")


def _declaring_headers(
    index: "CodeIndex", sym: dict, symbols_by_file: dict[str, list[dict]]
) -> list[str]:
    """Headers a C/C++ source includes that declare a symbol of *sym*'s name.

    A caller includes the header, never the source, so the import graph links
    it to the declaration and the definition shows no callers. The definition
    takes the callers of a same-named declaration in a header its OWN file
    includes; a source that does not include the header takes nothing, and
    neither does a ``static`` definition, which no other file can call.
    """
    sym_file: str = sym.get("file", "")
    sym_name: str = sym.get("name", "")
    if not sym_file.lower().endswith(_C_SOURCE_SUFFIXES) or not sym_name:
        return []
    if _is_file_local(sym):
        return []
    from ..parser.imports import resolve_specifier

    source_files_fs = set(index.source_files)
    alias_map = getattr(index, "alias_map", {}) or {}
    psr4_map = getattr(index, "psr4_map", None)
    headers: list[str] = []
    for imp in (index.imports or {}).get(sym_file, []):
        target = resolve_specifier(imp["specifier"], sym_file, source_files_fs, alias_map, psr4_map)
        if (
            target
            and target != sym_file
            and target not in headers
            and target.lower().endswith(_C_HEADER_SUFFIXES)
            and any(s.get("name") == sym_name for s in symbols_by_file.get(target, []))
        ):
            headers.append(target)
    return headers


def _is_file_local(sym: dict) -> bool:
    """A C/C++ function whose signature declares it ``static``.

    Only the words before the function's NAME are read, so an attribute that
    carries parentheses (``__attribute__((unused)) static int f(...)``) does
    not hide the storage class.
    """
    signature = sym.get("signature") or ""
    name = sym.get("name") or ""
    match = re.search(word_pattern(name) + r"\s*\(", signature) if name else None
    head = signature[: match.start()] if match else signature.split("(", 1)[0]
    # A word inside a string or a parenthesised argument (``MACRO(static)``,
    # ``__attribute__((section("static")))``) is not the storage class.
    head = re.sub(r'"(?:[^"\\]|\\.)*"', " ", head)
    while True:
        stripped = re.sub(r"\([^()]*\)", " ", head)
        if stripped == head:
            break
        head = stripped
    return "static" in re.findall(r"[A-Za-z_]\w*", head)


def _defines_own(symbols: list[dict], name: str) -> bool:
    """A C source defines a function of *name* itself (not a ``;`` prototype).

    C has no overloads or namespaces, so its calls to *name* reach its own
    definition and it is not a caller of the one a header declares. A C++
    file is never excluded this way: an overload, a namespaced or an
    anonymous-namespace function of that name can sit beside a real call to
    the header's.
    """
    return any(
        s.get("name") == name
        and s.get("language") == "c"
        and s.get("kind") == "function"
        and not (s.get("signature") or "").rstrip().endswith(";")
        for s in symbols
    )


# (LEDGER L-339) How many umbrella headers (a header that includes a header)
# the text search follows from a declaring header before it stops. The stop is
# disclosed in `get_call_hierarchy`'s `callers_text_only`; the full
# include-chain rule is v2.
C_UMBRELLA_HOPS = 4


def is_c_family_file(path: str) -> bool:
    return (path or "").lower().endswith(_C_SOURCE_SUFFIXES + _C_HEADER_SUFFIXES)


def _is_prototype(s: dict) -> bool:
    return s.get("kind") == "function" and (s.get("signature") or "").rstrip().endswith(";")


class _CNameTable:
    """Per-name C/C++ definitions and prototypes, built once per symbol table.

    ``c_text_reach`` runs for every node of a caller traversal, and the two
    rules that read the whole corpus (one definition of the name; who writes
    its prototype) walked every symbol on every node until this table was
    built once per traversal (review of L-339).
    """

    def __init__(self, symbols_by_file: dict[str, list[dict]]) -> None:
        self.definitions: dict[str, list[str]] = {}
        self.proto_sources: dict[str, list[str]] = {}
        self.proto_headers: dict[str, list[str]] = {}
        for f, syms in symbols_by_file.items():
            low = f.lower()
            source = low.endswith(_C_SOURCE_SUFFIXES)
            header = low.endswith(_C_HEADER_SUFFIXES)
            if not (source or header):
                continue
            for s in syms:
                name = s.get("name")
                if not name or s.get("kind") != "function":
                    continue
                if _is_prototype(s):
                    bucket = self.proto_sources if source else self.proto_headers
                    files = bucket.setdefault(name, [])
                    if not files or files[-1] != f:
                        files.append(f)
                elif source and not _is_file_local(s):
                    self.definitions.setdefault(name, []).append(s.get("id", ""))


# One slot: a traversal passes the same `symbols_by_file` to every node.
# ⚠⚠ The key and the table are ONE tuple, read once and published by one
# assignment. Tool calls run on worker threads (`asyncio.to_thread`), and a
# slot written in two steps let a slow build for one repo overwrite the table
# under another repo's key (review of L-339, reproduced). Two threads racing
# now at worst build the same table twice. The slot keeps the last symbol map
# alive until the next C/C++ traversal replaces it.
_NAME_TABLE: tuple = (None, None)


def _name_table(symbols_by_file: dict[str, list[dict]]) -> _CNameTable:
    global _NAME_TABLE
    key, table = _NAME_TABLE
    if key is symbols_by_file and table is not None:
        return table
    table = _CNameTable(symbols_by_file)
    _NAME_TABLE = (symbols_by_file, table)
    return table


def _only_definition(sym: dict, table: _CNameTable) -> bool:
    """*sym* is the one non-static C function definition of its name.

    The two L-339 rules that reach a definition WITHOUT the include graph (a
    definition that skips its header, a caller that writes its own prototype)
    are safe only then: with two definitions nothing says which one is called.
    ⚠ C only. In C++ a bare name does not identify a function: a namespace, an
    anonymous namespace or an overload gives a second `f` the name alone
    cannot tell apart, and review measured each one taking another `f`'s
    callers under this rule.
    """
    if sym.get("language") != "c" or sym.get("kind") != "function" or _is_file_local(sym):
        return False
    return table.definitions.get(sym.get("name", ""), []) == [sym.get("id", "")]


def c_text_reach(
    index: "CodeIndex",
    sym: dict,
    reverse_adj: dict[str, list[str]],
    symbols_by_file: dict[str, list[dict]],
) -> tuple[list[str], bool]:
    """(L-339) The files the C/C++ text search reads beyond the definition's importers.

    Returns ``(files, hop_cap_reached)``. The files are, in order:

    - the definition's own file (a same-file caller, ``static`` included);
    - the importers of each declaring header, and of every header that
      includes one, up to ``C_UMBRELLA_HOPS`` headers deep;
    - for a C definition whose file includes no declaring header and that is
      the only non-static definition of its name, every header that declares it;
    - on the same condition, every C/C++ source that writes its own
      prototype of the name.

    ``hop_cap_reached`` is True only when the walk left a header that some
    file includes unvisited. Every caller found through them is still
    ``text_matched``.
    """
    sym_file: str = sym.get("file", "")
    sym_name: str = sym.get("name", "")
    if not is_c_family_file(sym_file) or not sym_name:
        return [], False
    files: list[str] = [sym_file]
    if _is_file_local(sym):
        return files, False

    table = _name_table(symbols_by_file)
    starts = list(_declaring_headers(index, sym, symbols_by_file))
    if sym_file.lower().endswith(_C_HEADER_SUFFIXES):
        starts.append(sym_file)
    only = _only_definition(sym, table)
    if not starts and only:
        starts = list(table.proto_headers.get(sym_name, []))

    def _take(f: str) -> None:
        if f not in files and not _defines_own(symbols_by_file.get(f, []), sym_name):
            files.append(f)

    seen: set[str] = set(starts)
    frontier = list(starts)
    cap_reached = False
    for hop in range(C_UMBRELLA_HOPS + 1):
        nxt: list[str] = []
        for header in frontier:
            for f in reverse_adj.get(header, []):
                if f.lower().endswith(_C_HEADER_SUFFIXES):
                    if f in seen:
                        continue
                    if hop == C_UMBRELLA_HOPS:
                        # Only a header something includes leaves a caller unread.
                        if reverse_adj.get(f):
                            cap_reached = True
                        continue
                    seen.add(f)
                    nxt.append(f)
                else:
                    _take(f)
        frontier = nxt
        if not frontier:
            break

    if only:
        for f in table.proto_sources.get(sym_name, []):
            if f != sym_file:
                _take(f)
    return files, cap_reached


# (L-360) The statements that can rename an imported name, one pattern per
# syntax. An import record keeps the imported name with its alias stripped
# (`parser.imports._clean_names`), so a caller that wrote
# `from shop.pricing import compute_fee as fee` and called `fee(...)` was
# matched on `compute_fee` and never found. Only these clauses are read: an
# `x as y` anywhere else is a cast, a `with`, an `except` or a module alias.
_RENAMING_IMPORTS = (
    # Python `from m import a as b` and the parenthesised form over lines.
    re.compile(r"^[ \t]*from[ \t]+[\w.]+[ \t]+import[ \t]*(\([^)]*\)|[^\n]*)", re.M),
    # JS/TS `import { a as b } from` and `import d, { a as b } from`. A
    # re-export (`export { a as b }`) binds no local name, and an `as` in a
    # body is a TS cast, so the clause must be an import's and end in `from`.
    re.compile(r"\bimport\b[^;{}]*?(\{[^}]*\})[ \t\r\n]*from\b", re.S),
    # Rust `use a::b as c;` and `use a::{b as c, d};`.
    re.compile(r"^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?use[ \t]+([^;]*);", re.M),
    # Kotlin `import a.b.c as d`, PHP `use A\\B as C;`.
    re.compile(r"^[ \t]*(?:import|use)[ \t]+([^\n;]*)", re.M),
)
# In Python a plain `import a.b as c` names a MODULE, so `c(...)` is never a
# call to a function named `b`; a Python file skips the last pattern above.
_PYTHON_SUFFIXES = (".py", ".pyi")
# One renaming item: an identifier at a token start, `as`, the local name.
_AS_RENAME = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)[ \t\r\n]+as[ \t\r\n]+([A-Za-z_$][\w$]*)")
# JS `const { a: b } = require(...)`: the one renaming that is not `as`.
_REQUIRE_DESTRUCTURE = re.compile(r"\{([^}]*)\}[ \t\r\n]*=[ \t\r\n]*require[ \t]*\(")
_COLON_RENAME = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)[ \t\r\n]*:[ \t\r\n]*([A-Za-z_$][\w$]*)")


def import_renames(file_content: str, path: str = "") -> dict[str, str]:
    """``{local name: imported name}`` for every renaming import in a file (L-360).

    THE one reading of an import alias for the call graph: the caller scan
    asks which local names stand for a symbol, and both callee paths ask
    which symbol a called local name stands for. Read from the import
    statements in `_RENAMING_IMPORTS` only, so a cast or a `with ... as`
    renames nothing. An item whose two names are the same is not a rename.
    *path* is the file's own path; a Python file skips the plain-import form.
    """
    if not file_content or ("as" not in file_content and "require" not in file_content):
        return {}
    out: dict[str, str] = {}
    patterns = _RENAMING_IMPORTS[:-1] if path.endswith(_PYTHON_SUFFIXES) else _RENAMING_IMPORTS
    for pattern in patterns:
        for clause in pattern.finditer(file_content):
            for m in _AS_RENAME.finditer(clause.group(1)):
                if m.group(1) != m.group(2) and m.group(1) != "as":
                    out.setdefault(m.group(2), m.group(1))
    for clause in _REQUIRE_DESTRUCTURE.finditer(file_content):
        for m in _COLON_RENAME.finditer(clause.group(1)):
            if m.group(1) != m.group(2):
                out.setdefault(m.group(2), m.group(1))
    return out


def import_aliases(file_content: str, name: str, path: str = "") -> set[str]:
    """The other names *file_content* imports *name* under (L-360).

    Derived from `import_renames`, never a second reading. Empty when the
    file imports *name* under its own name or not at all.
    """
    if not name or name not in file_content:
        return set()
    return {local for local, imported in import_renames(file_content, path).items() if imported == name}


def find_direct_callers(
    index: "CodeIndex",
    store: "IndexStore",
    owner: str,
    repo_name: str,
    sym: dict,
    reverse_adj: dict[str, list[str]],
    symbols_by_file: dict[str, list[dict]],
    content_cache: Optional["_ContentCache"] = None,
) -> list[dict]:
    """Return symbols in importing files whose bodies mention *sym*'s name.

    Each result is ``{id, name, kind, file, line, resolution}``.

    Pass *content_cache* (a ``_ContentCache``) to share file reads across a BFS
    traversal; when omitted, files are read directly per call as before.
    """
    # Dispatch callers (interface → impl) take highest priority
    dispatch_crs = _dispatch_callers(index, sym, symbols_by_file)
    dispatch_ids: set[str] = {c["id"] for c in dispatch_crs}

    # LSP-resolved callers next
    lsp_callers = _lsp_callers(index, sym, symbols_by_file)
    lsp_callers = [c for c in lsp_callers if c["id"] not in dispatch_ids]
    lsp_ids: set[str] = {c["id"] for c in lsp_callers} | dispatch_ids

    # Try AST-derived call_references (when available and non-empty)
    get_callers = getattr(index, "get_callers_by_name", None)
    callers_by_name = get_callers() if get_callers else None
    ast_caller_ids: set[str] = set()
    ast_callers: list[dict] = []
    if callers_by_name:
        ast_callers = _callers_from_references(index, sym, reverse_adj)
        if ast_callers:
            for c in ast_callers:
                if c["id"] not in lsp_ids:
                    ast_caller_ids.add(c["id"])
            # Filter out duplicates with LSP/dispatch
            ast_callers = [c for c in ast_callers if c["id"] not in lsp_ids]

    # Always use text heuristic as fallback (handles partial AST data)
    sym_name: str = sym.get("name", "")
    sym_file: str = sym.get("file", "")
    if not sym_name or not sym_file:
        if dispatch_crs or lsp_callers or ast_caller_ids:
            return dispatch_crs + lsp_callers + ast_callers
        return []

    callers: list[dict] = []
    seen_ids: set[str] = set(ast_caller_ids) | lsp_ids | {sym.get("id", "")}
    # The files to scan: the symbol's importers, then, for C/C++, the files
    # `c_text_reach` names (its own file, the importers of each declaring
    # header and of the umbrella headers above it; L-339). One derivation:
    # the direct-header loop that stood here is the walk's first hop.
    scan_files: list[str] = list(reverse_adj.get(sym_file, []))
    for f in c_text_reach(index, sym, reverse_adj, symbols_by_file)[0]:
        if f not in scan_files:
            scan_files.append(f)
    # Lines where a symbol of the same name is DECLARED, per file (L-262).
    decl_lines: dict[str, set[int]] = {}
    for f in scan_files:
        lines = {s.get("line") for s in symbols_by_file.get(f, []) if s.get("name") == sym_name}
        if lines:
            decl_lines[f] = lines

    for imp_file in scan_files:
        if content_cache is not None:
            file_content = content_cache.content(imp_file)
        else:
            file_content = store.get_file_content(owner, repo_name, imp_file)
        if not file_content:
            continue
        # Fast gate: skip file if sym_name not present anywhere
        if not _word_match(file_content, sym_name):
            continue
        # The names this file calls the symbol by: its own, and any alias
        # its import statements give it (L-360).
        local_names = [sym_name, *sorted(import_aliases(file_content, sym_name, imp_file))]

        file_lines = (
            content_cache.lines(imp_file)
            if content_cache is not None
            else file_content.splitlines()
        )
        for candidate in symbols_by_file.get(imp_file, []):
            cid = candidate.get("id", "")
            if not cid or cid in seen_ids or not candidate.get("line"):
                continue
            if candidate.get("kind") in _NO_CODE_KINDS.get(candidate.get("language", ""), ()):
                continue
            body = _same_named_declarations_removed(
                file_lines, candidate, decl_lines.get(imp_file), sym_name
            )
            if body and any(_word_match(body, n) for n in local_names):
                seen_ids.add(cid)
                callers.append({
                    "id": cid,
                    "name": candidate.get("name", ""),
                    "kind": candidate.get("kind", ""),
                    "file": imp_file,
                    "line": candidate.get("line", 0),
                    "resolution": "text_matched",
                })

    return dispatch_crs + lsp_callers + ast_callers + callers


def find_direct_callees(
    index: "CodeIndex",
    store: "IndexStore",
    owner: str,
    repo_name: str,
    sym: dict,
    symbols_by_file: dict[str, list[dict]],
    content_cache: Optional["_ContentCache"] = None,
    callee_index: Optional["_CalleeNameIndex"] = None,
) -> list[dict]:
    """Return symbols from imported files whose names appear in *sym*'s body.

    Each result is ``{id, name, kind, file, line, resolution}``.

    Pass *content_cache* (a ``_ContentCache``) to share file reads across a BFS
    traversal; when omitted, files are read directly per call as before.
    Pass *callee_index* (a ``_CalleeNameIndex``) to share the callee name map
    the same way; when omitted, it is built per call as before.
    """
    # Dispatch callees (interface → concrete impls) take highest priority
    dispatch_cls = _dispatch_callees(index, sym, symbols_by_file)
    dispatch_ids: set[str] = {c["id"] for c in dispatch_cls}

    # LSP-resolved callees next
    lsp_callees = _lsp_callees(index, sym, symbols_by_file)
    lsp_callees = [c for c in lsp_callees if c["id"] not in dispatch_ids]
    lsp_ids: set[str] = {c["id"] for c in lsp_callees} | dispatch_ids

    # Fast path: use AST-derived call_references if available
    call_refs = sym.get("call_references", [])
    if call_refs:
        if callee_index is None or not callee_index.matches(symbols_by_file):
            callee_index = _CalleeNameIndex(symbols_by_file)
        renames: Optional[dict[str, str]] = None
        sym_file_for_renames = sym.get("file", "")
        if sym_file_for_renames and any(not callee_index.get(n) for n in call_refs):
            # (L-360) Only a name that resolves to nothing can be an alias,
            # so the file is read only then. A builtin resolves to nothing
            # too, so this is most nodes; *content_cache* shares the read.
            if content_cache is not None:
                text = content_cache.content(sym_file_for_renames) or ""
            else:
                text = store.get_file_content(owner, repo_name, sym_file_for_renames) or ""
            renames = import_renames(text, sym_file_for_renames)
        ast_callees = _callees_from_references(
            index, sym, symbols_by_file, callee_index, renames
        )
        # Merge: dispatch + LSP results override AST results for same symbol
        merged = list(dispatch_cls) + list(lsp_callees)
        for c in ast_callees:
            if c["id"] not in lsp_ids:
                merged.append(c)
        return merged

    # Fallback: text heuristic
    from ..parser.imports import resolve_specifier

    sym_file: str = sym.get("file", "")
    if not sym_file:
        return list(dispatch_cls) + list(lsp_callees)

    if content_cache is not None:
        file_content = content_cache.content(sym_file)
    else:
        file_content = store.get_file_content(owner, repo_name, sym_file)
    if not file_content:
        return list(dispatch_cls) + list(lsp_callees)

    file_lines = (
        content_cache.lines(sym_file)
        if content_cache is not None
        else file_content.splitlines()
    )
    sym_body = _symbol_body(file_lines, sym)
    if not sym_body:
        return list(dispatch_cls) + list(lsp_callees)

    # Resolve files that sym's file imports
    file_imports = (index.imports or {}).get(sym_file, [])
    source_files_fs = frozenset(index.source_files)
    alias_map = getattr(index, "alias_map", {}) or {}
    psr4_map = getattr(index, "psr4_map", None)

    imported_files: set[str] = set()
    for imp in file_imports:
        target = resolve_specifier(imp["specifier"], sym_file, source_files_fs, alias_map, psr4_map)
        if target and target != sym_file:
            imported_files.add(target)

    callees: list[dict] = []
    seen_ids: set[str] = set(lsp_ids)
    # (L-360) The local names this file gave what it imports.
    aliases_of: dict[str, list[str]] = {}
    for local, imported in import_renames(file_content, sym_file).items():
        aliases_of.setdefault(imported, []).append(local)

    for imported_file in imported_files:
        for candidate in symbols_by_file.get(imported_file, []):
            cid = candidate.get("id", "")
            cname = candidate.get("name", "")
            if not cid or not cname or cid in seen_ids:
                continue
            if any(_word_match(sym_body, n) for n in (cname, *aliases_of.get(cname, ()))):
                seen_ids.add(cid)
                callees.append({
                    "id": cid,
                    "name": cname,
                    "kind": candidate.get("kind", ""),
                    "file": imported_file,
                    "line": candidate.get("line", 0),
                    "resolution": "text_matched",
                })

    return list(dispatch_cls) + list(lsp_callees) + callees


# ---------------------------------------------------------------------------
# BFS traversals
# ---------------------------------------------------------------------------

def label_row_depths(rows: list[dict]) -> dict[str, int]:
    """Re-derive each row's depth, order *rows* by it in place, and count each depth.

    THE one depth rule for a caller or callee list: `get_call_hierarchy` and
    `get_blast_radius` both call it (L-240), so a direct count can never mean
    two things. A row's depth is one more than the row it is reached through
    (``via``), so a row promoted to depth 1 shortens every chain through it; a
    row with no usable depth counts under ``"unknown"``, sorts last and is never
    direct. The sort is stable, so the walk's order holds within a depth.
    Returns ``{"1": n, "2": n, ...}``; the direct count is ``counts.get("1", 0)``.
    """
    by_id = {r.get("id"): r for r in rows}
    resolved: dict[Optional[str], Optional[int]] = {}

    def depth_of(r: dict, seen: frozenset = frozenset()) -> Optional[int]:
        rid = r.get("id")
        if rid in resolved:
            return resolved[rid]
        parent = by_id.get(r.get("via"))
        if parent is not None and rid not in seen:
            pd = depth_of(parent, seen | {rid})
            d = pd + 1 if pd is not None else None
        else:
            raw = r.get("depth")
            d = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else None
        resolved[rid] = d
        return d

    for r in rows:
        d = depth_of(r)
        if d is not None:
            r["depth"] = d
    rows.sort(key=lambda r: resolved.get(r.get("id")) or 10**9)
    counts: dict[str, int] = {}
    for r in rows:
        d = resolved.get(r.get("id"))
        label = str(d) if d is not None else "unknown"
        counts[label] = counts.get(label, 0) + 1
    return counts


def _row_position(row: dict) -> tuple:
    line = row.get("line")
    return (row.get("file") or "", line if isinstance(line, int) else 0, row.get("id") or "")


def cap_rows(rows: list[dict], max_results: int) -> bool:
    """Order a caller or callee list by depth, file, line and id, cut it to
    *max_results* in place (0 or less keeps every row), and say whether it cut.

    THE one cut for these lists: `get_call_hierarchy` and `get_blast_radius`
    both call it, as they both call `label_row_depths`. Call it LAST, after
    every step that adds or reads rows, so every count is the whole list's.
    Ties within a depth are broken by position, not by the walk: the walk
    follows the store's row order, which a re-index can change, and a cut over
    it would keep different rows. `label_row_depths`' sort is stable, so
    sorting by position first and by resolved depth second gives both. A
    row's `via` row resolves one depth nearer and so is kept whenever the row
    is; a row whose depth does not resolve sorts last.
    """
    rows.sort(key=_row_position)
    label_row_depths(rows)
    cut = 0 < max_results < len(rows)
    if cut:
        del rows[max_results:]
    return cut


def bfs_callers(
    index: "CodeIndex",
    store: "IndexStore",
    owner: str,
    repo_name: str,
    sym: dict,
    reverse_adj: dict[str, list[str]],
    symbols_by_file: dict[str, list[dict]],
    max_depth: int,
    content_cache: Optional[_ContentCache] = None,
) -> tuple[list[dict], int]:
    """BFS over callers up to *max_depth* hops.

    Returns ``(results, depth_reached)`` where each result has a ``depth`` field,
    and a row deeper than 1 a ``via`` field: the id of the row one level shallower
    it was reached through.
    """
    sym_id = sym.get("id", "")
    visited: set[str] = {sym_id}
    queue: deque[tuple[dict, int]] = deque()
    results: list[dict] = []
    depth_reached = 0
    symbol_index: dict[str, dict] = getattr(index, "_symbol_index", {})
    if content_cache is None:
        content_cache = _ContentCache(store, owner, repo_name)

    # Depth-1 callers
    for c in find_direct_callers(index, store, owner, repo_name, sym, reverse_adj, symbols_by_file, content_cache):
        if c["id"] not in visited:
            visited.add(c["id"])
            results.append({**c, "depth": 1})
            depth_reached = 1
            if max_depth > 1:
                queue.append((c, 1))

    while queue:
        curr_dict, curr_depth = queue.popleft()
        if curr_depth >= max_depth:
            continue
        curr_full = symbol_index.get(curr_dict["id"])
        if not curr_full:
            continue
        for c in find_direct_callers(index, store, owner, repo_name, curr_full, reverse_adj, symbols_by_file, content_cache):
            if c["id"] not in visited:
                visited.add(c["id"])
                new_depth = curr_depth + 1
                results.append({**c, "depth": new_depth, "via": curr_dict["id"]})
                depth_reached = max(depth_reached, new_depth)
                if new_depth < max_depth:
                    queue.append((c, new_depth))

    return results, depth_reached


def bfs_callees(
    index: "CodeIndex",
    store: "IndexStore",
    owner: str,
    repo_name: str,
    sym: dict,
    symbols_by_file: dict[str, list[dict]],
    max_depth: int,
) -> tuple[list[dict], int]:
    """BFS over callees up to *max_depth* hops.

    Returns ``(results, depth_reached)`` where each result has a ``depth`` field,
    and a row deeper than 1 a ``via`` field: the id of the row one level shallower
    it was reached through.
    """
    sym_id = sym.get("id", "")
    visited: set[str] = {sym_id}
    queue: deque[tuple[dict, int]] = deque()
    results: list[dict] = []
    depth_reached = 0
    symbol_index: dict[str, dict] = getattr(index, "_symbol_index", {})
    content_cache = _ContentCache(store, owner, repo_name)
    callee_index = _CalleeNameIndex(symbols_by_file)

    for c in find_direct_callees(index, store, owner, repo_name, sym, symbols_by_file, content_cache, callee_index):
        if c["id"] not in visited:
            visited.add(c["id"])
            results.append({**c, "depth": 1})
            depth_reached = 1
            if max_depth > 1:
                queue.append((c, 1))

    while queue:
        curr_dict, curr_depth = queue.popleft()
        if curr_depth >= max_depth:
            continue
        curr_full = symbol_index.get(curr_dict["id"])
        if not curr_full:
            continue
        for c in find_direct_callees(index, store, owner, repo_name, curr_full, symbols_by_file, content_cache, callee_index):
            if c["id"] not in visited:
                visited.add(c["id"])
                new_depth = curr_depth + 1
                results.append({**c, "depth": new_depth, "via": curr_dict["id"]})
                depth_reached = max(depth_reached, new_depth)
                if new_depth < max_depth:
                    queue.append((c, new_depth))

    return results, depth_reached
