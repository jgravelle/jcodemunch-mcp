"""Untested symbol detection — find symbols with no evidence of test-file reachability."""

from __future__ import annotations

import io
import logging
import re
import time
import tokenize
from typing import Optional

from .. import path_glob
from ..parser import get_language_for_path
from ..storage import IndexStore
from ..parser.imports import extract_imports, resolve_specifier
from ._utils import index_status_to_tool_error, resolve_repo
from ..word_rule import word_pattern
from .find_dead_code import _is_test_file

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _build_reverse_adjacency(
    imports: dict, source_files: frozenset, alias_map: Optional[dict] = None,
    psr4_map: Optional[dict] = None,
) -> dict[str, list[str]]:
    """Return {file: [files_that_import_it]} from raw import data."""
    rev: dict[str, list[str]] = {}
    for src_file, file_imports in imports.items():
        for imp in file_imports:
            target = resolve_specifier(imp["specifier"], src_file, source_files, alias_map, psr4_map)
            if target and target != src_file:
                rev.setdefault(target, []).append(src_file)
    return {k: list(dict.fromkeys(v)) for k, v in rev.items()}


def _test_files_that_import(file_path: str, rev: dict[str, list[str]]) -> list[str]:
    """Return test files that directly import *file_path*."""
    return [f for f in rev.get(file_path, []) if _is_test_file(f)]


# Languages read by their own tokenizer: a name counts only as a code token
# outside an import statement, so a comment, a string or a docstring that
# names a function is not a reference to it. A property read, a function put
# in a list or saved for later is still a reference, which a call-only reading
# would miss.
_TOKEN_READ_LANGUAGES = frozenset({"python"})


_FSTRING_RE = re.compile(r"^[rRbBuU]*[fF][rRbBuU]*['\"]")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*")


def _fstring_field_text(body: str) -> str:
    """Everything inside a replacement field of an f-string body, at any depth.

    A field can nest one in its format spec (`f"{helper(2):>{w}}"`), so a
    regex for one brace level loses the outer field's call; this keeps every
    character between an opening brace and its matching close.
    """
    out: list[str] = []
    depth = 0
    for ch in body:
        if ch == "{":
            depth += 1
            out.append(" ")
        elif ch == "}":
            depth = max(depth - 1, 0)
            out.append(" ")
        elif depth:
            out.append(ch)
    return "".join(out)


def _python_code_names(content: str) -> Optional[set[str]]:
    """Every NAME token outside an import statement, or None if it cannot be tokenized."""
    names: set[str] = set()
    in_import = False
    at_line_start = True
    try:
        for tok in tokenize.generate_tokens(io.StringIO(content).readline):
            if tok.type in (tokenize.NEWLINE, tokenize.ENDMARKER) or (
                tok.type == tokenize.OP and tok.string == ";"
            ):
                # A statement ends at a newline or at `;`, so `import a; a()` uses `a`.
                in_import, at_line_start = False, True
                continue
            if tok.type in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT):
                continue
            if at_line_start:
                at_line_start = False
                in_import = tok.type == tokenize.NAME and tok.string in ("import", "from")
            if tok.type == tokenize.NAME and not in_import:
                names.add(tok.string)
            elif tok.type == tokenize.STRING and not in_import and _FSTRING_RE.match(tok.string):
                # Before Python 3.12 an f-string is one STRING token, so a call
                # inside `{...}` is never a NAME token: read the fields' names.
                body = tok.string.replace("{{", "").replace("}}", "")
                names.update(_IDENTIFIER_RE.findall(_fstring_field_text(body)))
    except (tokenize.TokenError, SyntaxError):
        return None
    return names


# An identifier, whole: not the tail of a longer word or a number.
_RECORD_WORD_RE = re.compile(r"(?<![\w$])[A-Za-z_$][\w$]*")
_PROBE_RE = re.compile(r"(?<![\w$])jcmprobe(\d+)x(?![\w$])")
# Words that spell an import statement in some language. A module path word
# that happens to be one (`from './from'`) is not replaced, so the probe
# cannot rewrite the statement's own syntax; a name spelled so is looked up as
# plain text instead.
_IMPORT_SYNTAX_WORDS = frozenset({
    "import", "from", "require", "require_relative", "export", "const", "let",
    "var", "type", "typeof", "use", "using", "include", "as", "package",
    "static", "function", "alias", "local", "mod", "crate", "self", "super",
    "show", "hide", "deferred",
})


def _string_values(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _string_values(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _string_values(v)]
    return []


# The record fields whose strings are copied from the file's own text. Others
# (`re_export_kind`, `dynamic_scope`, a `<dynamic-import>` marker) are labels
# the extractor makes up, so their words are not occurrences in the file.
_TEXT_FIELDS = ("specifier", "names", "re_export_origins")

# Languages whose extractor also records template usage (a `<my-widget/>` tag
# becomes an edge named `MyWidget`), so a record field is not always copied
# from an import: these are read as before L-397 and counted as unread.
_TEMPLATE_LANGUAGES = frozenset({"vue", "svelte", "astro"})


def _record_strings(edges) -> list[str]:
    """The strings an import record copies from the file: names, module paths, alias names."""
    out: list[str] = []
    for edge in edges or []:
        if edge.get("dynamic_unresolved"):
            continue
        for key in _TEXT_FIELDS:
            out.extend(_string_values(edge.get(key)))
        aliases = edge.get("aliases")
        if isinstance(aliases, dict):
            out.extend(k for k in aliases if isinstance(k, str))
            out.extend(_string_values(aliases))
    return out


# Languages whose extractor records no local name for some bindings
# (`const h = require(...)`), so a nameless, non-re-export import is read as
# main read it: its module's name counts as a use.
_UNRECORDED_BINDING_LANGUAGES = frozenset({"javascript", "typescript", "tsx", "jsx"})

# A file that stands for its directory: `./helper/index` is the module `helper`.
_DIRECTORY_MODULE_FILES = frozenset({"index", "mod", "__init__"})


def _module_name_ids(spec: str, word_of: dict[int, str]) -> set[int]:
    """The placeholder ids of the word that names the module in a probed specifier.

    A file path names its module by the last segment without its extension
    (`./lib/helper.js` -> `helper`), or by the directory when that segment is
    an index file (`./helper/index` -> `helper`). A qualified name
    (`com.acme.Util`, `crate::util::helper`) names it by its last component.
    Only that word is returned, never the package words before it.
    """
    def _ids(text: str) -> set[int]:
        return {int(n) for n in _PROBE_RE.findall(text)}

    def _word(text: str) -> Optional[str]:
        # A word the probe left alone (`mod` spells Rust import syntax) is
        # still written in the specifier as itself.
        ids = _ids(text)
        return word_of.get(min(ids)) if ids else text

    if "/" not in spec and "\\" not in spec:
        # A qualified name; a Python relative one (`.helper`, `..pkg.helper`)
        # names its module by the last component too.
        components = [c for c in re.split(r"::|\.", spec) if c]
        return _ids(components[-1]) if components else set()
    segments = [s for s in re.split(r"[/\\]", spec) if s]
    if segments:
        stems = [s.split(".")[0] if not s.startswith(".") else "" for s in segments]
        stems = [s for s in stems if s]
        if not stems:
            return set()
        if len(stems) > 1 and _word(stems[-1]) in _DIRECTORY_MODULE_FILES:
            return _ids(stems[-2])
        return _ids(stems[-1])
    return set()


class _TextTestFile:
    """A test file read as text, knowing which occurrences of a name are imports.

    The import extractor is the one authority on import syntax, so it is asked
    rather than re-parsed here. Every word its record of the file holds (an
    imported name, an alias, a word of a module path) is replaced, occurrence
    by occurrence, with a unique placeholder, and the file is extracted again:
    an occurrence is part of an import exactly when its placeholder appears in
    the new record. That recognises an import in any layout the extractor
    reads (over several lines, a CommonJS destructure or `const x =
    require(...)`, a re-export, a module path named after the function)
    while a use on the same line as an import, or after `require('./m').`,
    still counts. Two extractions per file, whatever its size.

    When the extractor fails or records nothing, no occurrence can be placed
    in an import, every one counts as a use (main's reading), and
    ``imports_read`` is False so ``reached_basis`` can say so.
    """

    __slots__ = ("content", "imports_read", "_occurrences", "_import_occ", "_bound_path_occ")

    def __init__(self, path: str, language: str, content: str):
        self.content = content
        self._occurrences: dict[str, list[int]] = {}
        self._import_occ: set[int] = set()
        self._bound_path_occ: set[int] = set()
        base = []
        if language not in _TEMPLATE_LANGUAGES:
            try:
                base = extract_imports(content, path, language)
            except Exception:
                logger.debug("import extraction failed for %s", path, exc_info=True)
        self.imports_read = bool(base)
        words = {w for text in _record_strings(base) for w in _RECORD_WORD_RE.findall(text)}
        words.discard("jcmprobe")
        words -= _IMPORT_SYNTAX_WORDS
        if not words:
            return
        counter = [0]

        def _probe(m: re.Match) -> str:
            word = m.group(0)
            if word not in words:
                return word
            i = counter[0]
            counter[0] += 1
            self._occurrences.setdefault(word, []).append(i)
            return f"jcmprobe{i}x"

        probed = _RECORD_WORD_RE.sub(_probe, content)
        try:
            after = extract_imports(probed, path, language)
        except Exception:
            logger.debug("probe extraction failed for %s", path, exc_info=True)
            self._occurrences.clear()
            return
        self._import_occ = {int(n) for text in _record_strings(after) for n in _PROBE_RE.findall(text)}
        # Every word of the first record came from an import, so each must have
        # at least one occurrence the second record carries. One that has none
        # means the probe changed how the file parses: the reading is not
        # established, every mention counts, and the file is disclosed as unread.
        if any(not any(i in self._import_occ for i in occ) for occ in self._occurrences.values()):
            logger.debug("probe extraction lost an import word in %s; reading it as unread", path)
            self.imports_read = False
            self._occurrences.clear()
            self._import_occ = set()
            return
        self._bound_path_occ = self._path_words_of_used_bindings(after, language)

    def _path_words_of_used_bindings(self, edges, language: str = "") -> set[int]:
        """Module-path occurrences that may name what a used binding calls.

        `import helper from './helper'` and `const h = require('./helper')`
        bind the module's default export, or the whole module, under a local
        name, and the extractor records a default import exactly as it records
        `import { helper }`: the module path is then the only place the
        function's name is written. So the module's own name (see
        ``_module_name_ids``) counts as a use when its import binds a name
        the file uses. The record cannot tell a default import from a named
        one, so `import { other } from './helper'` with `other` used also
        reaches `helper`, toward reached as main did (LEDGER L-413).
        `import { slugify } from './slugify'` with `slugify` never used still
        reaches nothing (L-397 review round 9).

        A JS/TS import whose record binds no name and re-exports nothing
        (`const h = require('./helper')`, whose local name the extractor
        does not record, a bare `require(...)`, `import './helper'`,
        `import * as h from ...`) counts its module's name as a use, the
        reading main gave it, because the binding cannot be checked (L-397
        review round 12; the extractor fix is LEDGER L-413). A re-export, a
        C `#include` and a Ruby `require` stay imports.
        """
        word_of = {i: w for w, occ in self._occurrences.items() for i in occ}

        def _used(word: str) -> bool:
            return any(i not in self._import_occ for i in self._occurrences.get(word, ()))

        out: set[int] = set()
        for edge in edges or []:
            spec = edge.get("specifier")
            if edge.get("dynamic_unresolved") or not isinstance(spec, str):
                continue
            path_ids = _module_name_ids(spec, word_of)
            if not path_ids:
                continue
            binding_text = _string_values(edge.get("names"))
            aliases = edge.get("aliases")
            if isinstance(aliases, dict):
                binding_text += [k for k in aliases if isinstance(k, str)]
            if (
                language in _UNRECORDED_BINDING_LANGUAGES
                and not binding_text
                and not edge.get("is_re_export")
            ):
                out |= path_ids
                continue
            bound = {
                word_of[int(n)]
                for text in binding_text for n in _PROBE_RE.findall(text)
                if int(n) in word_of
            }
            if any(_used(w) for w in bound):
                out |= path_ids
        return out

    def uses(self, names: set[str]) -> bool:
        """Whether any of *names* is written somewhere other than an import."""
        for name in names:
            occ = self._occurrences.get(name)
            if occ is None:
                if re.search(word_pattern(name), self.content):
                    return True
            elif any(i not in self._import_occ or i in self._bound_path_occ for i in occ):
                return True
        return False


def _test_file_uses(
    tf: str, names: set[str], index, store: IndexStore, owner: str, repo_name: str,
    calls_cache: dict,
) -> bool:
    """Whether test file *tf* refers to any of *names* (the symbol and its import aliases).

    A Python test file is tokenized: a name counts only as a code token
    outside an import statement. Any other file, or one that cannot be
    tokenized, counts a name written anywhere but in an import statement
    (``_TextTestFile``). Each file is read once per call;
    ``calls_cache`` records which route answered it, for ``reached_basis``.
    """
    if tf not in calls_cache:
        content = store.get_file_content(owner, repo_name, tf)
        language = (getattr(index, "file_languages", {}) or {}).get(tf) or get_language_for_path(tf) or ""
        code_names: Optional[set[str]] = None
        text: Optional[_TextTestFile] = None
        if content is not None and language in _TOKEN_READ_LANGUAGES:
            code_names = _python_code_names(content)
            if code_names is None:
                logger.debug("could not tokenize %s; reading it as text", tf)
        if content and code_names is None:
            text = _TextTestFile(tf, language, content)
        calls_cache[tf] = (code_names, content, text)
    code_names, content, text = calls_cache[tf]
    if code_names is not None:
        return bool(code_names & names)
    return text is not None and text.uses(names)


def _symbol_reached_by_tests(
    sym: dict,
    test_importers: list[str],
    index,
    store: IndexStore,
    owner: str,
    repo_name: str,
    calls_cache: Optional[dict] = None,
    aliases: Optional[dict] = None,
) -> tuple[bool, float, str]:
    """Check whether any test file that imports *sym*'s file uses it.

    *aliases* maps a test file to ``{local_name: {imported names}}`` for
    every alias it binds, so ``from m import helper as h`` then ``h()``
    reaches ``helper``, and a local name reused for two imports (``as sut``
    in two tests) reaches both.

    Returns (reached: bool, confidence: float, reason: str).
    """
    sym_name: str = sym.get("name", "")
    sym_file: str = sym.get("file", "")
    if not sym_name or not sym_file:
        return False, 1.0, "unreached"

    if not test_importers:
        return False, 1.0, "unreached"

    def _names_in(tf: str) -> set[str]:
        bound = (aliases or {}).get(tf) or {}
        return {sym_name} | {local for local, imported in bound.items() if sym_name in imported}

    # --- AST path: check call_references on test symbols ---
    get_callers = getattr(index, "get_callers_by_name", None)
    callers_by_name = get_callers() if get_callers else None

    if callers_by_name:
        for tf in dict.fromkeys(test_importers):
            if any(callers_by_name.get((tf, n)) for n in _names_in(tf)):
                return True, 0.0, "reached"

    # --- Fallback: a reference outside any stored call (module level, a
    # callable passed along, a property read, a rendered component). A name on
    # an import line, in a comment or in a string is not one (L-397).
    if calls_cache is None:
        calls_cache = {}
    for tf in test_importers:
        if _test_file_uses(tf, _names_in(tf), index, store, owner, repo_name, calls_cache):
            return True, 0.0, "reached"

    # Test file imports the module but no test references this specific symbol
    return False, 0.7, "imported_not_called"


# ---------------------------------------------------------------------------
# Public tool function
# ---------------------------------------------------------------------------

def get_untested_symbols(
    repo: str,
    file_pattern: Optional[str] = None,
    min_confidence: float = 0.5,
    max_results: int = 100,
    storage_path: Optional[str] = None,
) -> dict:
    """Find symbols with no evidence of being exercised by any test file.

    Uses import-graph reachability + name matching (AST call_references when
    available; then code tokens outside imports for a Python test file, or, for
    any other, a name written anywhere but in an import statement;
    `reached_basis` counts each
    route, L-397).  This is heuristic
    reachability, NOT runtime coverage — it answers "does any test reference
    this symbol?" rather than "what % of lines are covered."

    Args:
        repo: Repository identifier (owner/repo or just repo name).
        file_pattern: Optional glob to narrow which source files are analysed.
        min_confidence: Minimum confidence to include (0.0–1.0, default 0.5).
        max_results: Cap on returned symbols (default 100). Bounds the
            `symbols` page only -- `untested_count` and `reached_pct` are
            measured over the whole repository regardless (#559).
        storage_path: Custom storage path.

    Returns:
        Dict with untested_count (repo-wide, NOT capped by max_results),
        returned_count (the length of the returned page), total_non_test_symbols,
        reached_pct, and a symbols list sorted by file.
    """
    start = time.perf_counter()

    try:
        owner, name = resolve_repo(repo, storage_path)
    except ValueError as e:
        return {"error": str(e)}

    store = IndexStore(base_path=storage_path)
    index = store.load_index(owner, name)
    if not index:
        return index_status_to_tool_error(store.inspect_index(owner, name))

    if index.imports is None:
        return {
            "error": (
                "No import data available. Re-index with jcodemunch-mcp >= 1.3.0 "
                "to enable untested symbol detection."
            )
        }

    source_files = frozenset(index.source_files)
    rev = _build_reverse_adjacency(
        index.imports, source_files, index.alias_map,
        getattr(index, "psr4_map", None),
    )
    # (L-397) {test file: {local name: {imported names}}}, every import alias
    # a test binds. Keyed by the test file, not by the file the alias's import
    # resolves to: `from pkg import helper as h` resolves to `pkg/__init__.py`
    # while the test reaches `pkg/helper.py` through the re-export, so a map
    # keyed by target filed `h` where the symbol's own file never looked
    # (review round 13). A set, because one local name can be bound to
    # several imports in one file (`as sut` in two tests, review round 14);
    # a plain dict kept only the last. Every name a local was bound to is
    # read as used where the local is, so a reuse errs toward reached, which
    # main's whole-file match already did.
    aliases_by_test: dict[str, dict[str, set[str]]] = {}
    for src_file, file_imports in index.imports.items():
        if not _is_test_file(src_file):
            continue
        for imp in file_imports:
            bound = imp.get("aliases") or {}
            if bound:
                held = aliases_by_test.setdefault(src_file, {})
                for local, imported in bound.items():
                    held.setdefault(local, set()).add(imported)

    # Partition: which files are tests?
    test_file_set = frozenset(f for f in index.source_files if _is_test_file(f))

    # Pre-compute: for each non-test file, which test files import it?
    test_importers_cache: dict[str, list[str]] = {}
    calls_cache: dict = {}  # test file -> (code names or None, content, _TextTestFile or None)

    symbols: list[dict] = []
    total_non_test = 0

    for sym in index.symbols:
        kind = sym.get("kind", "")
        if kind not in ("function", "method"):
            continue

        sym_file = sym.get("file", "")
        if not sym_file or sym_file in test_file_set:
            continue

        # Apply optional file_pattern filter
        if file_pattern:
            if not path_glob.matches(sym_file, file_pattern):
                continue

        total_non_test += 1

        # Get cached test importers for this file
        if sym_file not in test_importers_cache:
            test_importers_cache[sym_file] = _test_files_that_import(sym_file, rev)
        test_importers = test_importers_cache[sym_file]

        reached, confidence, reason = _symbol_reached_by_tests(
            sym, test_importers, index, store, owner, name, calls_cache,
            aliases_by_test,
        )

        if reached:
            continue

        if confidence < min_confidence:
            continue

        symbols.append({
            "symbol_id": sym.get("id", ""),
            "name": sym.get("name", ""),
            "kind": kind,
            "file": sym_file,
            "line": sym.get("line", 0),
            "confidence": confidence,
            "reason": reason,
        })

    # Sort by file, then line
    symbols.sort(key=lambda s: (s["file"], s["line"]))

    # ⚠⚠ The count is taken BEFORE the page is cut (#559, @lilubot).
    # `untested_count` used to be `len(symbols)` computed after the slice, so
    # it described the PAGE and not the repository -- and `reached_pct`
    # divided by it. `get_repo_health` asks for `max_results=1` because it
    # "only needs the count", which made every repo with untested code score a
    # perfect test axis: measured 4,893 untested of 6,352 (23.0% reached)
    # published as 100.
    #
    # ⚠ The page size is still reported, under `returned_count`, which is the
    # name that says what it is. A caller wanting the page length has it; a
    # caller wanting the repository's number can no longer get the page's by
    # accident.
    untested_count = len(symbols)
    reached_pct = round(
        ((total_non_test - untested_count) / total_non_test * 100)
        if total_non_test > 0 else 100.0,
        1,
    )

    # Apply max_results cap
    truncated = untested_count > max_results
    symbols = symbols[:max_results]

    elapsed = (time.perf_counter() - start) * 1000
    result: dict = {
        "repo": f"{owner}/{name}",
        "untested_count": untested_count,
        "returned_count": len(symbols),
        "total_non_test_symbols": total_non_test,
        "reached_pct": reached_pct,
        # (L-397) How the test files consulted after the call graph were read:
        # as code tokens outside imports (a comment or a string is not a
        # reference) or as text outside import statements, where one still is.
        "reached_basis": {
            "code_token_files": sum(1 for called, _, _ in calls_cache.values() if called is not None),
            "text_files": sum(1 for called, content, _ in calls_cache.values() if called is None and content),
            "unreadable_files": sum(1 for _, content, _ in calls_cache.values() if content is None),
            # Text files whose imports the extractor could not read: every
            # mention there counts as a use, as it did before L-397.
            "text_files_imports_unread": sum(
                1 for _, _, text in calls_cache.values() if text is not None and not text.imports_read
            ),
        },
        "symbols": symbols,
        "_meta": {"timing_ms": round(elapsed, 1)},
    }
    if truncated:
        result["_meta"]["truncated"] = True
        result["_meta"]["note"] = f"Results capped at max_results={max_results}"
    return result
