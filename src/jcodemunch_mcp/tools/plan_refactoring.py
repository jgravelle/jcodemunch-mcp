"""plan_refactoring — edit-ready refactoring plans."""
from __future__ import annotations

import logging
import re
from bisect import bisect_left, bisect_right
from heapq import heappop, heappush
from pathlib import PurePosixPath
from typing import Optional, Tuple

from ..parser.imports import (
    java_static_imports,
    python_star_modules,
    specifier_stem,
    wildcard_edge_filter,
    RUST_MOD_DECL_KEY,
    written_imports,
)
from ..retrieval.verdict import symbol_not_found
from ..storage import IndexStore

# Reused from existing tools (no duplication)
from .get_blast_radius import (
    _name_in_content,
    importers_with_verdict,
)
from ._call_graph import _symbol_body
from ..word_rule import fill_name_template, word_left, word_pattern, word_right
from ..storage import record_savings
from ..parser.symbols import MEMBER_KINDS
from ..refresh_on_read import live_tree_check, live_tree_scoped
from ._corpus_adequacy import NO_STORED_TEXT, partial_index, text_blockers
from ._left_out import named_in_left_out_files
from ._identifier_rules import check_identifier
from ._rename_reach import go_dot_importers, go_package_files, rename_reach, uses_of
from ._ruby_reach import NOWHERE, RubyReach, full_name, inside, merged, ruby_reach

logger = logging.getLogger(__name__)

# Fallback: match any line containing the symbol name (conservative, catches edge cases)
_DEFAULT_IMPORT_PATTERN = re.compile(r".")

# Language-specific import line patterns
_IMPORT_PATTERNS = {
    # -- Tier 1: full import extraction in imports.py --
    "python": re.compile(r"^\s*(from\s+\S+\s+import\s|import\s)"),
    "typescript": re.compile(r"^\s*(import\s|const\s+\w+\s*=\s*require\()"),
    "javascript": re.compile(r"^\s*(import\s|const\s+\w+\s*=\s*require\()"),
    "tsx": re.compile(r"^\s*(import\s|const\s+\w+\s*=\s*require\()"),
    "jsx": re.compile(r"^\s*(import\s|const\s+\w+\s*=\s*require\()"),
    "vue": re.compile(r"^\s*(import\s|const\s+\w+\s*=\s*require\()"),
    "svelte": re.compile(r"^\s*(import\s|const\s+\w+\s*=\s*require\()"),
    "rust": re.compile(r"^\s*use\s"),
    "go": re.compile(r"^\s*import\s"),
    "java": re.compile(r"^\s*import\s+(static\s+)?[\w.]+\s*;?$"),
    "kotlin": re.compile(r"^\s*import\s+[\w.]+"),
    "csharp": re.compile(r"^\s*using\s+(static\s+)?([\w.]+\s*=\s*)?[\w.]+\s*;"),
    "php": re.compile(r"^\s*(use\s+[\w\\]+|(?:require|include)(?:_once)?\s+['\"])"),
    "ruby": re.compile(r"^\s*(require|require_relative)\s+['\"]"),
    "c": re.compile(r"^\s*#\s*include\s+[<\"]"),
    "cpp": re.compile(r"^\s*#\s*include\s+[<\"]"),
    "objc": re.compile(r"^\s*#\s*(include|import)\s+[<\"]"),
    "arduino": re.compile(r"^\s*#\s*include\s+[<\"]"),
    "vhdl": re.compile(r"^\s*(library|use)\s+\w+", re.IGNORECASE),
    "verilog": re.compile(r"^\s*`include\s+[\"']"),
    "swift": re.compile(r"^\s*import\s+\w+"),
    "scala": re.compile(r"^\s*import\s+[\w.{]"),
    "haskell": re.compile(r"^\s*import\s+(qualified\s+)?"),
    "dart": re.compile(r"^\s*(import|export)\s+['\"]"),
    "asm": re.compile(r"^\s*[.%]include\s+", re.IGNORECASE),
    "sql": re.compile(r"\{\{[\s-]*ref\s*\("),  # dbt {{ ref('model') }}
    # -- Tier 2: no import extractor, but recognizable import syntax --
    "elixir": re.compile(r"^\s*(import|alias|require|use)\s+[A-Z]"),
    "perl": re.compile(r"^\s*(use|require)\s+[\w:]+"),
    "lua": re.compile(r"^\s*(require|local\s+\w+\s*=\s*require)\s*[\('\"]"),
    "luau": re.compile(r"^\s*(require|local\s+\w+\s*=\s*require)\s*[\('\"]"),
    "groovy": re.compile(r"^\s*import\s+[\w.]+"),
    "proto": re.compile(r"^\s*import\s+['\"]"),
    "julia": re.compile(r"^\s*(using|import)\s+[\w.]"),
    "r": re.compile(r"^\s*(library|require)\s*\("),
    "gdscript": re.compile(r"^\s*(preload|load)\s*\("),
    "gleam": re.compile(r"^\s*import\s+[\w/]"),
    "fortran": re.compile(r"^\s*use\s+\w+", re.IGNORECASE),
    "graphql": re.compile(r"^\s*#\s*import\s+"),  # graphql-import convention
    # -- Tier 2 continued: missing languages --
    "erlang": re.compile(r"^\s*-(?:import|include|include_lib|behaviour|behaviors?)\s*"),
    "bash": re.compile(r"^\s*(?:source|\.)\s+"),
    "hcl": re.compile(r'^\s*module\s+"[^"]*"\s+{'),
    "autohotkey": re.compile(r"^\s*#Include", re.IGNORECASE),
    "solidity": re.compile(r"^\s*import\s+"),
    "zig": re.compile(r"^\s*(?:const|var)\s+\w+\s*=\s*@?import\s*\("),
    "powershell": re.compile(r"^\s*(?:Import-Module|using\s+module)\s+", re.IGNORECASE),
    "ocaml": re.compile(r"^\s*(?:open|include)\s+"),
    "fsharp": re.compile(r"^\s*(?:open|module)\s+"),
    "clojure": re.compile(r"^\s*\(\s*(?:require|import|use)\s+"),
    "elisp": re.compile(r"^\s*\(\s*(?:require|load)\s+"),
    "racket": re.compile(r"^\s*\(\s*require\s+"),
    "nim": re.compile(r"^\s*(?:import|from\s+\w+\s+import)\s+"),
    "tcl": re.compile(r"^\s*(?:source|package\s+require)\s+"),
    "dlang": re.compile(r"^\s*import\s+"),
    "pascal": re.compile(r"^\s*(?:uses|unit)\s+", re.IGNORECASE),
    "ada": re.compile(r"^\s*(?:with|use)\s+", re.IGNORECASE),
    "cobol": re.compile(r"^\s*COPY\s+", re.IGNORECASE),
    "commonlisp": re.compile(r"^\s*\(\s*(?:require|load|defpackage)\s+"),
    "matlab": re.compile(r"^\s*(?:import|addpath)\s+"),
    "apex": re.compile(r"^\s*import\s+"),
    "css": re.compile(r"^\s*@import\s+"),
    "scss": re.compile(r"^\s*@import\s+"),
    "sass": re.compile(r"^\s*@import\s+"),
    "less": re.compile(r"^\s*@import\s+"),
    "styl": re.compile(r"^\s*@import\s+"),
    "razor": re.compile(r"^\s*@\s*using\s+"),
    "aspx": re.compile(
        r"<%@\s*(?:Import\b"
        r"|(?:Page|Control|Master|Application|Register)\b[^%]*?"
        r"(?:CodeBehind|CodeFile|Src|MasterPageFile)\s*=)",
        re.IGNORECASE,
    ),
    "astro": re.compile(r"^\s*import\s+"),
    "blade": re.compile(r"^\s*@\s*(?:inject|use)(?:\s+|\()"),
    "al": re.compile(r"^\s*using\s+"),
    "nix": re.compile(r"^\s*(?:import|with)\s+"),
    "ejs": re.compile(r"<%[=-]?\s*(?:require|import)\s*"),
    # A partial is pulled in with `<%= render ... %>`.
    "erb": re.compile(r"^\s*<%[=-]?\s*render\b"),
    "verse": re.compile(r"^\s*(?:using|import)\s+"),
}

# Definition patterns per language
_DEF_PATTERNS = {
    # -- Tier 1: languages with import extractors --
    "python": re.compile(r"^\s*(class|def|async\s+def)\s+{name}{right}"),
    "typescript": re.compile(r"^\s*(export\s+)?(class|function|const|let|var|interface|type|enum)\s+{name}{right}"),
    "javascript": re.compile(r"^\s*(export\s+)?(class|function|const|let|var)\s+{name}{right}"),
    "tsx": re.compile(r"^\s*(export\s+)?(class|function|const|let|var|interface|type|enum)\s+{name}{right}"),
    "jsx": re.compile(r"^\s*(export\s+)?(class|function|const|let|var)\s+{name}{right}"),
    "rust": re.compile(r"^\s*(pub(\s*\([^)]*\))?\s+)?(fn|struct|enum|trait|type|const|static|mod)\s+{name}{right}"),
    "go": re.compile(r"^\s*(func|type|var|const)\s+{name}{right}"),
    "java": re.compile(r"^\s*(public|private|protected)?\s*(static\s+)?(abstract\s+)?(final\s+)?(class|interface|enum|record|@interface)\s+{name}{right}"),
    "kotlin": re.compile(r"^\s*(public|private|protected|internal)?\s*(data\s+|sealed\s+|abstract\s+|open\s+)?(class|interface|object|enum\s+class|fun)\s+{name}{right}"),
    "csharp": re.compile(r"^\s*(public|private|protected|internal)?\s*(static\s+)?(partial\s+)?(class|struct|interface|enum|record|delegate)\s+{name}{right}"),
    "php": re.compile(r"^\s*(abstract\s+)?(final\s+)?(class|interface|trait|enum|function)\s+{name}{right}"),
    "ruby": re.compile(r"^\s*(class|module|def)\s+{name}{right}"),
    "c": re.compile(r"^\s*(struct|enum|union|typedef)\s+{name}{right}"),
    "cpp": re.compile(r"^\s*(class|struct|enum|union|namespace|template)\s+{name}{right}"),
    "objc": re.compile(r"^\s*@(interface|implementation|protocol)\s+{name}{right}"),
    "arduino": re.compile(r"^\s*(class|struct|enum|union|namespace|template)\s+{name}{right}"),
    "vhdl": re.compile(r"^\s*(entity|architecture|package|component|process|function|procedure|signal|constant|type|subtype)\s+{name}{right}", re.IGNORECASE),
    "verilog": re.compile(r"^\s*(module|interface|class|function|task|package|typedef)\s+{name}{right}"),
    "swift": re.compile(r"^\s*(public\s+|private\s+|internal\s+|open\s+|fileprivate\s+)?(class|struct|enum|protocol|func|extension|typealias|actor)\s+{name}{right}"),
    "scala": re.compile(r"^\s*(private\s+|protected\s+)?(abstract\s+|sealed\s+|case\s+)?(class|object|trait|def|val|var|type|enum)\s+{name}{right}"),
    "haskell": re.compile(r"^\s*(data|type|newtype|class)\s+{name}{right}"),
    "dart": re.compile(r"^\s*(abstract\s+)?(class|mixin|enum|extension|typedef)\s+{name}{right}"),
    # -- Tier 2: languages with tree-sitter but no import extractors --
    "elixir": re.compile(r"^\s*(defmodule|def|defp|defmacro|defmacrop|defstruct|defguard|defdelegate)\s+{name}{right}"),
    "perl": re.compile(r"^\s*(sub|package)\s+{name}{right}"),
    "lua": re.compile(r"^\s*(local\s+)?function\s+(\w+[.:])?\s*{name}{right}"),
    "luau": re.compile(r"^\s*(local\s+)?function\s+(\w+[.:])?\s*{name}{right}"),
    "groovy": re.compile(r"^\s*(public|private|protected)?\s*(static\s+)?(class|interface|enum|def)\s+{name}{right}"),
    "gleam": re.compile(r"^\s*(pub\s+)?(fn|type|const)\s+{name}{right}"),
    "fortran": re.compile(r"^\s*(subroutine|function|module|program|type)\s+{name}{right}"),
    "erlang": re.compile(r"^{name}\s*\("),  # Erlang: function_name(args) ->
    "julia": re.compile(r"^\s*(function|struct|abstract\s+type|mutable\s+struct|module|macro)\s+{name}{right}"),
    "r": re.compile(r"^\s*{name}\s*(<-|=)\s*function\s*\("),
    "gdscript": re.compile(r"^\s*(func|class|signal|enum)\s+{name}{right}"),
    "bash": re.compile(r"^\s*(function\s+{name}|{name}\s*\(\s*\))"),
    "proto": re.compile(r"^\s*(message|service|enum|rpc)\s+{name}{right}"),
    "hcl": re.compile(r"^\s*(resource|data|module|variable|output)\s+\"[^\"]*\"\s+\"{name}\""),
    "graphql": re.compile(r"^\s*(type|query|mutation|subscription|interface|enum|scalar|union|input|fragment|directive)\s+{name}{right}"),
    "autohotkey": re.compile(r"^\s*(class\s+{name}|{name}\s*\()"),
    # -- Tier 2 continued: missing languages --
    "solidity": re.compile(r"^\s*(?:contract|interface|library|function|struct|enum|event|modifier)\s+{name}{right}"),
    "zig": re.compile(r"^\s*(?:pub\s+)?(?:fn|const|var|struct|enum|union)\s+{name}{right}"),
    "powershell": re.compile(r"^\s*(?:function|filter|class|enum)\s+{name}{right}", re.IGNORECASE),
    "ocaml": re.compile(r"^\s*(?:let|type|module|class)\s+{name}{right}"),
    "fsharp": re.compile(r"^\s*(?:let|type|module|namespace|class)\s+{name}{right}"),
    "clojure": re.compile(r"^\s*\(\s*(?:defn|defmacro|def|defrecord)\s+{name}{right}"),
    "elisp": re.compile(r"^\s*\(\s*(?:defun|defmacro|defvar|defcustom)\s+{name}{right}"),
    "racket": re.compile(
        r"^\s*\(\s*(?:define|define/contract|define-syntax|define-syntax-rule|"
        r"struct|define-struct|define-values|define-type)\s+\(?{name}{right}"
    ),
    "nim": re.compile(r"^\s*(?:proc|func|method|iterator|macro|template|type)\s+{name}{right}"),
    "tcl": re.compile(r"^\s*(?:proc|namespace\s+eval)\s+{name}{right}"),
    "dlang": re.compile(r"^\s*(?:class|struct|interface|enum|template|function)\s+{name}{right}"),
    "pascal": re.compile(r"^\s*(?:procedure|function|class|type)\s+{name}{right}", re.IGNORECASE),
    "ada": re.compile(r"^\s*(?:package|procedure|function|task|protected)\s+{name}{right}", re.IGNORECASE),
    "cobol": re.compile(r"^\s*PROGRAM-ID\.\s*{name}{right}", re.IGNORECASE),
    "commonlisp": re.compile(r"^\s*\(\s*(?:defun|defmacro|defclass|defmethod)\s+{name}{right}"),
    "matlab": re.compile(r"^\s*function\s+.*{name}{right}"),
    "apex": re.compile(r"^\s*(?:public|private|protected)?\s*(?:class|interface|enum|trigger)\s+{name}{right}"),
    "sql": re.compile(r"^\s*CREATE\s+(?:TABLE|VIEW|FUNCTION|PROCEDURE)\s+{name}{right}", re.IGNORECASE),
    "css": re.compile(r"^\s*\.{name}\s*\{|^\s*#{name}\s*\{|^\s*{name}\s*\{"),
    "scss": re.compile(r"^\s*\.{name}\s*\{|^\s*#{name}\s*\{|^\s*{name}\s*\{|^\s*@mixin\s+{name}{right}"),
    "sass": re.compile(r"^\s*\.{name}\s*$|^\s*#{name}\s*$|^\s*{name}\s*$|^\s*=\\s*{name}{right}"),
    "less": re.compile(r"^\s*\.{name}\s*\{|^\s*#{name}\s*\{|^\s*{name}\s*\{|^\s*\.{name}\s*\("),
    "styl": re.compile(r"^\s*\.{name}\s*$|^\s*#{name}\s*$|^\s*{name}\s*$"),
    "razor": re.compile(r"^\s*@\s*(?:functions|code|page|inject)\s+"),
    # Web Forms "definition": a server control's ID, or the Inherits codebehind class.
    "aspx": re.compile(
        r"<\w+:\w+[^>]*\bID\s*=\s*[\"']?{name}(?:[\"'\s/>]|$)"
        r"|<%@[^%]*\bInherits\s*=\s*[\"']?[\w.]*{left}{name}(?:[\"'\s%]|$)"
    ),
    "astro": re.compile(r"^\s*(export\s+)?(class|function|const|let|var|interface|type|enum)\s+{name}{right}"),
    "blade": re.compile(r"^\s*@\s*(?:section|component|slot)\s*\(\s*['\"]{name}['\"]"),
    "al": re.compile(r"^\s*(?:page|table|codeunit|report|query|enum)\s+{name}{right}"),
    "nix": re.compile(r"^\s*{name}\s*="),
    "ejs": re.compile(r"<%[=-]?\s*(?:function|const\s+{name})"),
    # A method defined in a tag, or a `content_for`/`provide` slot.
    "erb": re.compile(r"^\s*<%-?\s*(?:def\s+(?:self\.)?|(?:content_for|provide)\s*\(?\s*:){name}{right}"),
    "verse": re.compile(r"^\s*(?:class|function|agent|device)\s+{name}{right}"),
    # -- Tier 3: vue, svelte and asm (vue/svelte use JS/TS patterns, asm labels) --
    "vue": re.compile(r"^\s*(export\s+)?(class|function|const|let|var|interface|type|enum)\s+{name}{right}"),
    "svelte": re.compile(r"^\s*(export\s+)?(class|function|const|let|var|interface|type|enum)\s+{name}{right}"),
    "asm": re.compile(r"^\s*{name}\s*:"),
}

# Non-code file extensions for warning scans
_NON_CODE_EXTENSIONS = {".yaml", ".yml", ".json", ".toml", ".env", ".md", ".txt", ".cfg", ".ini", ".xml"}

# Common TypeScript/JavaScript path aliases (Fix A)
_PATH_ALIAS_PATTERNS = {
    "@": re.compile(r"['\"]@/"),       # @/ alias (common in Vue, Next.js)
    "$lib": re.compile(r"['\"]\$lib/"), # $lib alias (SvelteKit)
    "~": re.compile(r"['\"]~/"),       # ~ alias (common in webpack configs)
    "#": re.compile(r"['\"]#/"),       # # alias (some configs)
}

# TypeScript overload signature pattern (Fix D)
_TS_OVERLOAD_PATTERN = re.compile(r"^\s*(export\s+)?function\s+\w+\s*\(.*\)\s*:")


def _detect_line_sep(content: str) -> str:
    """Return the line separator used in content: \\r\\n or \\n."""
    return "\r\n" if "\r\n" in content else "\n"


def _file_to_module(file_path: str, source_files=None) -> str:
    """Convert a Python file path to the dotted module path an import writes.

    Handles __init__.py: pkg/__init__.py -> pkg (not pkg.__init__).

    (row 52) A src layout's ``src/`` is a source root, not a package:
    ``src/pkg/a.py`` is ``pkg.a``, never ``src.pkg.a``, which no import line
    says. Every directory up to and including the last ``src`` that sits
    above the top regular package (the topmost directory with an
    ``__init__.py``) is dropped. Any other directory above it is kept,
    because it may be a namespace package (``proj/sub/a.py`` with no
    ``proj/__init__.py`` is imported as ``proj.sub.a``).
    """
    return _py_module_candidates(file_path, source_files)[-1]


def _py_module_candidates(file_path: str, source_files=None) -> list[str]:
    """(row 52) Every dotted path an import may use for *file_path*.

    Shortest first: from the top regular package (``sub.a``) up to the whole
    path (``proj.sub.a``). The last entry is the one a plan writes; an import
    statement matches the module when it names any of them.
    """
    path = PurePosixPath(file_path)
    parts = list((path.parent if path.name == "__init__.py" else path.with_suffix("")).parts)
    package_start = len(parts)
    if source_files is not None:
        files = source_files if isinstance(source_files, (set, frozenset)) else set(source_files)
        directory, depth = path.parent, len(path.parent.parts)
        while directory.as_posix() not in ("", ".") and f"{directory.as_posix()}/__init__.py" in files:
            package_start, directory, depth = depth - 1, directory.parent, depth - 1
    if package_start == len(parts):
        package_start = len(parts) - 1 if parts else 0
    above = parts[:package_start]
    keep_from = 0
    for i, part in enumerate(above):
        if part == "src":
            keep_from = i + 1
    candidates = [".".join(parts[i:]) for i in range(package_start, keep_from - 1, -1)]
    return candidates or [".".join(parts)]


def _py_spec_written(content: str, specifier: str) -> bool:
    """(row 52) Whether the file writes ``from <specifier> import``.

    The index stores a submodule candidate edge (``pkg.b``) beside every
    ``from pkg import b`` (#550, #566), and nothing marks it. A move copied
    it out as ``from pkg.b import b``. Only a line the file wrote is moved.
    """
    pattern = r"^[ \t]*from(?:\s|\\)+" + re.escape(specifier) + r"(?:\s|\\)+import\b"
    return re.search(pattern, content, re.MULTILINE) is not None


def _python_needed_imports(content: str, body: str) -> Optional[list[dict]]:
    """(row 52) The imports a moved Python body needs, read from the file's own statements.

    The index cannot answer this: beside each ``from pkg import b`` it stores
    a submodule candidate edge ``pkg.b`` (#550, #566), which a move copied out
    as ``from pkg.b import b``, and a real ``from pkg.b import helper`` whose
    specifier was already seen lost its names to that edge. So the file is
    parsed and each statement it wrote is kept when the body uses a name it
    binds. Statements inside a function or class are not the module's. None
    when the file does not parse, so the caller can fall back.

    An import inside a module-level ``try``/``if``/``with`` is guarded: the
    optional-dependency ``try: import ujson as json`` / ``except ImportError:
    import json``, or ``if TYPE_CHECKING:``. Flattened to its lines, the plan
    imports ``ujson`` unconditionally and fails where it is absent, so a block
    the body needs moves WHOLE, with the imports its test or handler names.
    """
    import ast

    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return None

    def imports_in(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                yield child
            elif not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                yield from imports_in(child)

    extra: set[str] = set()

    def used(local: str) -> bool:
        return local in extra or re.search(word_pattern(local), body) is not None

    def binds_used(node) -> bool:
        if isinstance(node, ast.ImportFrom):
            return any(a.name == "*" or used(a.asname or a.name) for a in node.names)
        return any(used(a.asname) if a.asname else _check_qualified_import_used(body, a.name) for a in node.names)

    guarded = [
        node
        for node in tree.body
        if isinstance(node, (ast.If, ast.Try, ast.With)) and any(binds_used(imp) for imp in imports_in(node))
    ]
    for node in guarded:
        # The names a guard's own test, handler or context reads
        # (`TYPE_CHECKING`, an exception class) must be bound beside it.
        if isinstance(node, ast.If):
            heads = [node.test]
        elif isinstance(node, ast.Try):
            heads = [h.type for h in node.handlers if h.type is not None]
        else:
            heads = [item.context_expr for item in node.items]
        for head in heads:
            extra.update(n.id for n in ast.walk(head) if isinstance(n, ast.Name))

    records: dict[str, dict] = {}
    order: list[str] = []
    for node in tree.body:
        if node in guarded:
            block = ast.get_source_segment(content, node) or ""
            key = f"block:{block}"
            if block and key not in records:
                records[key] = {"specifier": block, "names": [], "line": block}
                order.append(key)
            continue
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.ImportFrom):
            spec = "." * node.level + (node.module or "")
            if any(a.name == "*" for a in node.names):
                key = f"*{spec}"
                if key not in records:
                    records[key] = {"specifier": spec, "names": [], "star": True}
                    order.append(key)
                continue
            for a in node.names:
                local = a.asname or a.name
                if not used(local):
                    continue
                if spec not in records:
                    records[spec] = {"specifier": spec, "names": [], "aliases": {}}
                    order.append(spec)
                rec = records[spec]
                rec["names"].append(a.name)  # one entry per binding (L-373)
                if a.asname:
                    rec["aliases"][a.asname] = a.name
            continue
        for a in node.names:
            if a.asname:
                if used(a.asname):
                    key = f"import {a.name} as {a.asname}"
                    if key not in records:
                        records[key] = {"specifier": a.name, "names": [], "line": key}
                        order.append(key)
            elif a.name.split(".")[0] in extra or _check_qualified_import_used(body, a.name):
                key = f"import {a.name}"
                if key not in records:
                    records[key] = {"specifier": a.name, "names": []}
                    order.append(key)
    out = []
    for key in order:
        rec = records[key]
        if not rec.get("aliases"):
            rec.pop("aliases", None)
        out.append(rec)
    return out


def _py_resolve_from(module: Optional[str], level: int, importer_package: str) -> str:
    """The absolute module a ``from`` statement names (``level`` leading dots)."""
    if not level:
        return module or ""
    base = importer_package.split(".") if importer_package else []
    if level > 1:
        base = base[: len(base) - (level - 1)] if level - 1 <= len(base) else []
    return ".".join([*base, module] if module else base)


def _py_alias_text(alias) -> str:
    return alias.name if not alias.asname else f"{alias.name} as {alias.asname}"


def _py_emit_edits(content: str, lines: list[str], edits: dict) -> list[tuple[str, str]]:
    """(row 52) ``(old_text, new_text)`` pairs that apply in order, each exactly once.

    ``edits`` maps a 1-based inclusive line range to its replacement text. An
    edit whose lines also appear elsewhere in the file is widened by the lines
    around it until its ``old_text`` is a unique substring of the file (the
    rename rule). Edits whose ranges then overlap are merged into ONE edit
    covering both, so applying the list in order never looks for text an
    earlier edit already changed.
    """
    nl = chr(10)

    def old_of(lo: int, hi: int) -> str:
        return nl.join(line.rstrip() for line in lines[lo:hi])

    def new_of(lo: int, hi: int, members: list) -> str:
        starts = {s - 1: (e, text) for (s, e), text in members}
        out: list[str] = []
        i = lo
        while i < hi:
            if i in starts:
                e, text = starts[i]
                if text:
                    out.append(text)
                i = e
            else:
                out.append(lines[i].rstrip())
                i += 1
        return nl.join(out)

    groups = [[s - 1, e, [((s, e), edits[(s, e)])]] for (s, e) in sorted(edits)]
    for _ in range(4 * len(lines) + 4):
        groups.sort(key=lambda g: g[0])
        merged: list[list] = []
        for g in groups:
            if merged and g[0] < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], g[1])
                merged[-1][2] = merged[-1][2] + g[2]
            else:
                merged.append(g)
        groups = merged
        changed = False
        for g in groups:
            if content.count(old_of(g[0], g[1])) != 1:
                if g[0] > 0:
                    g[0] -= 1
                    changed = True
                elif g[1] < len(lines):
                    g[1] += 1
                    changed = True
        if not changed:
            break
    return [(old_of(lo, hi), new_of(lo, hi, members)) for lo, hi, members in groups]


def _py_decorated_sym(content: str, sym: dict) -> dict:
    """(row 52) ``sym`` with ``line`` moved up to its first decorator, for Python.

    The index's span for a decorated ``def``/``class`` starts at the ``def``
    line, so a move removed the definition and left ``@register(...)`` above
    whatever followed it (a SyntaxError at end of file), and the destination
    got the definition without its decorator. Read from the file's own parse;
    the symbol is returned unchanged when the file does not parse or no
    definition starts on its line.
    """
    import ast

    line = sym.get("line") or 0
    if not line:
        return sym
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return sym
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
            first = min(d.lineno for d in node.decorator_list)
            if node.lineno == line and first < line:
                return {**sym, "line": first}
    return sym


def _py_scan_importers(index, store, owner, name, sym_file: str, names: list, known=()) -> list:
    """(row 52) Python files whose stored imports name ``sym_file``'s module.

    The importer graph does not reach every importer: a bare top-level package
    under ``src/`` (``src/black/__init__.py`` imported as ``black``) resolved
    to no importer, so its importers got no rewrite and no warning. The index
    already holds every file's import statements, so this asks them: a file
    with a statement whose module is one of the moved module's spellings
    (``import black``, ``from black import f``, or ``from pkg import a`` for
    ``pkg.a``) is a candidate. Only those files are read, to confirm a moved
    name appears; ``known`` files (already found by the graph) are skipped.
    Reading every ``.py`` file instead cost a Django move 22x its time.
    """
    spellings = set(_py_module_candidates(sym_file, index.source_files))
    skip = set(known) | {sym_file}
    out = []
    for f, recs in (getattr(index, "imports", None) or {}).items():
        if f in skip or not f.endswith(".py"):
            continue
        hit = False
        for rec in recs or ():
            spec = rec.get("specifier") or ""
            if spec in spellings or any(f"{spec}.{n}" in spellings for n in rec.get("names") or ()):
                hit = True
                break
        if not hit:
            continue
        content, read_error = _get_file_content_safe(store, owner, name, f)
        if read_error or not content:
            continue
        if any(_name_in_content(content, n) for n in names):
            out.append(f)
    return out


def _python_move_rewrites(index, store, owner, name, affected_files, sym_names, old_file, new_file):
    """(row 52) Rewrite every Python importer of moved symbols, statement by statement.

    Statements are read with ``ast``, so a parenthesised or backslash import
    is one statement and an import written inside a string or docstring is
    none. A ``from`` statement whose module resolves (absolute or relative)
    to the old module moves the symbols' entries to the new module, written
    in the spelling the statement used for the old one; a relative statement
    stays relative when the two modules share a package. The destination
    drops its own import of a symbol instead of importing it from itself. A
    module import of the old module (``import pkg.a``, ``from pkg import a``)
    gains one of the new module, and each ``<module>.<symbol>`` use in code is
    rewritten to it. Every symbol of an extract is handled in ONE pass, so a
    statement naming two of them is one edit, never two that disagree. A file
    that does not parse is named in a warning and left alone.
    """
    import ast

    nl = chr(10)
    names = {sym_names} if isinstance(sym_names, str) else set(sym_names)
    source_files = set(getattr(index, "source_files", None) or [])
    old_cands = _py_module_candidates(old_file, source_files)
    new_cands = _py_module_candidates(new_file, source_files)
    if len(old_cands) > 1:
        # A shorter spelling that another file of the repo is imported by
        # (a top-level `sub/a.py` beside a namespace `proj/sub/a.py`) names
        # that file, not this one.
        # Only a file whose path ends in the spelling's own path can be
        # imported by it, so only those are resolved.

        def shadowed(cand: str) -> bool:
            tail = cand.replace(".", "/")
            return any(
                _file_to_module(f, source_files) == cand
                for f in source_files
                if f != old_file and (f.endswith(f"/{tail}.py") or f == f"{tail}.py"
                                      or f.endswith(f"/{tail}/__init__.py") or f == f"{tail}/__init__.py")
            )

        old_cands = [c for c in old_cands[:-1] if not shadowed(c)] + old_cands[-1:]

    def new_for(old_spelling: str) -> str:
        # As many leading components dropped as the statement dropped from
        # the old module's whole path.
        dropped = len(old_cands) - 1 - old_cands.index(old_spelling)
        return new_cands[max(0, len(new_cands) - 1 - dropped)]

    old_module, new_module = old_cands[-1], new_cands[-1]
    old_parent = old_module.rpartition(".")[0]
    new_parent, _, new_last = new_module.rpartition(".")
    rewrites: list[dict] = []
    warnings: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for fpath in affected_files:
        content, read_error = _get_file_content_safe(store, owner, name, fpath)
        if read_error:
            warnings.append({"file": fpath, "reason": "file_read_error", "error": read_error})
            continue
        if not content:
            continue
        try:
            tree = ast.parse(content)
        except (SyntaxError, ValueError) as exc:
            warnings.append({
                "file": fpath, "reason": "import_rewrite_failed",
                "warning": f"The file does not parse ({exc.__class__.__name__}); rewrite its imports by hand",
            })
            continue
        lines = content.splitlines()
        content_lf = nl.join(line.rstrip() for line in lines)
        importer_module = _file_to_module(fpath, source_files)
        importer_package = (
            importer_module if fpath.endswith("__init__.py") else importer_module.rpartition(".")[0]
        )
        is_destination = fpath == new_file
        # local name -> what a `<local>.<symbol>` use becomes (None: the bare name)
        qualifiers: dict[str, Optional[str]] = {}
        replace: dict[tuple[int, int], str] = {}
        adds: dict[tuple[int, int], list[str]] = {}

        def add_after(key, line):
            if line not in adds.setdefault(key, []):
                adds[key].append(line)

        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            first = lines[node.lineno - 1]
            indent = first[: len(first) - len(first.lstrip())]
            key = (node.lineno, node.end_lineno or node.lineno)
            if isinstance(node, ast.ImportFrom):
                spec = "." * node.level + (node.module or "")
                resolved = _py_resolve_from(node.module, node.level, importer_package)
                if resolved in old_cands:
                    moving = [a for a in node.names if a.name in names]
                    if not moving:
                        continue
                    remaining = [a for a in node.names if a.name not in names]
                    kept = (
                        indent + f"from {spec} import " + ", ".join(_py_alias_text(a) for a in remaining)
                        if remaining else ""
                    )
                    if is_destination:
                        for a in moving:
                            if a.asname and a.asname != a.name:
                                warnings.append({
                                    "file": fpath, "line": node.lineno, "reason": "alias_of_moved_symbol",
                                    "alias": a.asname,
                                    "warning": f"'{a.asname}' named {a.name} imported from the old module; "
                                               f"replace it with {a.name}, now defined in this file",
                                })
                        replace[key] = kept
                        continue
                    if node.level and old_parent == new_parent:
                        head = (node.module or "").rpartition(".")[0]
                        new_spec = "." * node.level + (f"{head}.{new_last}" if head else new_last)
                    elif node.level:
                        new_spec = new_module
                    else:
                        new_spec = new_for(resolved)
                    added = indent + f"from {new_spec} import " + ", ".join(_py_alias_text(a) for a in moving)
                    replace[key] = f"{kept}{nl}{added}" if kept else added
                    continue
                for a in node.names:
                    full = f"{resolved}.{a.name}" if resolved else ""
                    if full in old_cands:
                        local = a.asname or a.name
                        target = new_for(full)
                        target_parent, _, target_last = target.rpartition(".")
                        if is_destination:
                            qualifiers[local] = None
                        elif target_parent == resolved and not a.asname:
                            qualifiers[local] = target_last
                            add_after(key, f"{indent}from {spec} import {target_last}")
                        else:
                            qualifiers[local] = target
                            add_after(key, f"{indent}import {target}")
                continue
            for a in node.names:
                if a.name in old_cands:
                    target = new_for(a.name)
                    qualifiers[a.asname or a.name] = None if is_destination else target
                    if not is_destination:
                        add_after(key, f"{indent}import {target}")

        edits: dict[tuple[int, int], str] = {}
        for key in sorted({*replace, *adds}):
            original = nl.join(line.rstrip() for line in lines[key[0] - 1 : key[1]])
            head = replace.get(key, original)
            edits[key] = nl.join([*([head] if head else []), *adds.get(key, [])])

        # Uses: an attribute chain `<local>.<symbol>` in code. Each is cut at
        # the node's own columns (UTF-8 byte offsets), so a string or comment
        # on the same line that spells the same text is left as written. A use
        # the plan cannot cut (on an import's own line, split over lines, or
        # spelled `getattr(<local>, "<symbol>")`) is named in a warning.
        if qualifiers:

            def local_of(expr) -> Optional[str]:
                chain = []
                while isinstance(expr, ast.Attribute):
                    chain.append(expr.attr)
                    expr = expr.value
                if not isinstance(expr, ast.Name):
                    return None
                return ".".join([expr.id, *reversed(chain)])

            def not_rewritten(lineno: int, why: str) -> None:
                warnings.append({
                    "file": fpath, "line": lineno, "reason": "module_use_not_rewritten",
                    "warning": f"A use of the moved code through the old module is not rewritten ({why}); "
                               f"point it at {new_module} by hand",
                })

            spans: dict[int, list[tuple[int, int, str]]] = {}
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in ("getattr", "hasattr", "setattr")
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value in names
                    and local_of(node.args[0]) in qualifiers
                ):
                    not_rewritten(node.lineno, f"{node.func.id} by name")
                    continue
                if not isinstance(node, ast.Attribute) or node.attr not in names:
                    continue
                local = local_of(node.value)
                if local is None or local not in qualifiers:
                    continue
                if node.end_lineno != node.lineno or node.end_col_offset is None:
                    not_rewritten(node.lineno, "split over lines")
                    continue
                if any(s <= node.lineno <= e for (s, e) in edits):
                    not_rewritten(node.lineno, "on the same line as an import")
                    continue
                new_q = qualifiers[local]
                replacement = node.attr if new_q is None else f"{new_q}.{node.attr}"
                spans.setdefault(node.lineno, []).append((node.col_offset, node.end_col_offset, replacement))
            for lineno, cuts in spans.items():
                raw = lines[lineno - 1].rstrip().encode("utf-8")
                for start_col, end_col, replacement in sorted(set(cuts), reverse=True):
                    raw = raw[:start_col] + replacement.encode("utf-8") + raw[end_col:]
                edits[(lineno, lineno)] = raw.decode("utf-8")

        for old_text, new_text in _py_emit_edits(content_lf, lines, edits):
            dedup = (fpath, old_text)
            if dedup in seen or old_text == new_text:
                continue
            seen.add(dedup)
            rewrites.append({"file": fpath, "old_text": old_text, "new_text": new_text})

    return rewrites, warnings


def _capture_multiline_sig(
    lines: list[str], def_line_idx: int, content: str,
) -> tuple[list[str], str, int]:
    """Capture a multi-line signature via paren balancing.

    Returns (sig_lines, line_sep, sig_end_idx).
    """
    first_line = lines[def_line_idx]
    sig_lines = [first_line.rstrip()]
    paren_depth = first_line.count("(") - first_line.count(")")
    current_idx = def_line_idx + 1

    while paren_depth > 0 and current_idx < len(lines):
        next_line = lines[current_idx]
        sig_lines.append(next_line.rstrip())
        paren_depth += next_line.count("(") - next_line.count(")")
        current_idx += 1

    line_sep = _detect_line_sep(content)
    sig_end_idx = def_line_idx + len(sig_lines) - 1
    return sig_lines, line_sep, sig_end_idx


@live_tree_scoped
def plan_refactoring(
    repo: str,
    symbol: str,
    refactor_type: str,
    new_name: Optional[str] = None,
    new_file: Optional[str] = None,
    new_signature: Optional[str] = None,
    depth: int = 2,
    storage_path: Optional[str] = None,
) -> dict:
    """Generate an edit-ready refactoring plan."""
    store = IndexStore(storage_path)
    owner, name = repo.split("/", 1)
    # A rename plan answers "safe" on its collision check and lists every
    # file to edit: both read the tree, so it is checked first (see
    # check_delete_safe), and re-indexes a few changed files.
    live_tree = live_tree_check(repo, storage_path) if refactor_type == "rename" else None
    index = store.load_index(owner, name)
    if index is None:
        return {"error": f"No index found for {repo}"}

    depth = max(1, min(3, depth))

    # Resolve symbol(s)
    sym: dict = {}
    if refactor_type == "extract":
        sym_names = [s.strip() for s in symbol.split(",")]
        syms = []
        for sn in sym_names:
            resolved = _resolve_symbol(index, sn)
            if isinstance(resolved, dict) and "error" in resolved:
                return resolved
            syms.append(resolved)
    else:
        sym = _resolve_symbol(index, symbol)
        if isinstance(sym, dict) and "error" in sym:
            return sym

    # Dispatch by type
    if refactor_type == "rename":
        if not new_name:
            return {"error": "new_name required for rename"}
        language = sym.get("language") or (getattr(index, "file_languages", None) or {}).get(sym["file"])
        validity, why = check_identifier(new_name, language, sym)
        if validity == "invalid":
            return {
                "error": (
                    f"{new_name!r} is not a usable {language} name "
                    f"({(why or '').replace('_', ' ')}); renaming to it would break the file."
                ),
                "invalid_name": {"new_name": new_name, "language": language, "reason": why},
            }
        result = _plan_rename(index, store, owner, name, sym, new_name, depth)
        if live_tree is not None and live_tree.get("current") is not True:
            _not_live(result, live_tree)
        elif partial_index(index):
            _not_certified(result, {"reason": "partial_index", "note": partial_index(index)})
        return result

    elif refactor_type == "move":
        if not new_file:
            return {"error": "new_file required for move"}
        return _plan_move(index, store, owner, name, sym, new_file, depth)

    elif refactor_type == "extract":
        if not new_file:
            return {"error": "new_file required for extract"}
        return _plan_extract(index, store, owner, name, syms, new_file, depth)

    elif refactor_type == "signature":
        if not new_signature:
            return {"error": "new_signature required for signature"}
        return _plan_signature_change(index, store, owner, name, sym, new_signature, depth)

    else:
        return {"error": f"Unknown refactor_type: {refactor_type}. Use: rename, move, extract, signature"}


# ---------------------------------------------------------------------------
# Core helpers
# ---------------------------------------------------------------------------

def _resolve_symbol(index, symbol_id_or_name: str) -> dict:
    """Resolve a symbol name or ID to its dict. Returns {"error": ...} on failure."""
    # Exact ID match first (O(1))
    sym = index.get_symbol(symbol_id_or_name)
    if sym:
        return sym
    # Bare name fallback (linear scan)
    matches = [s for s in index.symbols if s.get("name") == symbol_id_or_name]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        ids = [m["id"] for m in matches[:5]]
        return {"error": f"Ambiguous symbol '{symbol_id_or_name}'. Matches: {ids}"}
    return symbol_not_found(symbol_id_or_name, index.symbols)


def _find_affected_files(index, store, owner, name, sym_file, sym_name, depth):
    """``(files, unresolvable)``: files that import sym_file AND reference
    sym_name, and why an empty answer is not "no file is affected" when the
    importer graph could not reach sym_file (#879)."""
    importer_files, unresolvable = importers_with_verdict(index, sym_file, depth)

    confirmed = []
    for imp_file in importer_files:
        content, read_error = _get_file_content_safe(store, owner, name, imp_file)
        # Fix F: Don't skip files with read errors - just don't confirm them
        if read_error:
            logger.debug(f"Could not read importer file {imp_file}: {read_error}")
            continue
        if content and _name_in_content(content, sym_name):
            confirmed.append(imp_file)
    return confirmed, unresolvable


def files_that_meet(index, read, sym) -> tuple[frozenset, Optional[dict]]:
    """``(files, unfollowed)``: what a rename of *sym* itself meets.

    ``files``: every file that takes the name through imports, whatever the hop
    count, and the rest of a Go package. ``unfollowed``: why an empty answer is
    not "no other file". A member is met through its object, never by its bare
    name, so neither applies to one.
    """
    if sym.get("kind") in MEMBER_KINDS:
        return frozenset(), None
    reach = _reach(index, sym, read)
    return frozenset(reach.files) | set(go_package_files(index, sym["file"], read)), reach.unfollowed


class FileReader:
    """The stored text of each file, read once however often a call asks for it."""

    def __init__(self, index, store, owner: str, name: str):
        self._index = index
        self._where = (store, owner, name)
        self._texts: dict[str, Optional[str]] = {}
        #: What was worked out from the texts, for the steps of one call to share.
        self.memo: dict = {}

    def __call__(self, path: str) -> Optional[str]:
        if path not in self._texts:
            content, error = _get_file_content_safe(*self._where, path, self._index)
            self._texts[path] = None if error else content
        return self._texts[path]


def _reach(index, sym: dict, read: FileReader):
    if ("reach", sym["id"]) not in read.memo:
        read.memo["reach", sym["id"]] = rename_reach(index, sym, read)
    return read.memo["reach", sym["id"]]


def takes_the_name(symbol: dict, new_name: str, sym: dict, read: FileReader) -> bool:
    """Does *symbol*, in a file no direct import leads to, clash with *sym* called *new_name*?

    Only a top-level name does, and case counts: a method `Len` is no clash for
    a function `Len`, nor is `Order` for `order`. Nor does one in a file that
    writes the old name only behind a module (`core.helper`). A file that never
    writes it (`export * from`) hands it on bare.
    """
    if symbol.get("name") != new_name or symbol.get("parent") or symbol.get("kind") in MEMBER_KINDS:
        return False
    fpath = symbol["file"]
    if fpath.endswith(".go"):
        return True  # one package, one set of names
    if ("bare", fpath) not in read.memo:
        from ._name_nodes import BARE, occurrences  # noqa: PLC0415

        old = occurrences(read(fpath) or "", symbol.get("language") or "", sym["name"])
        read.memo["bare", fpath] = not old or any(occ.kind == BARE or not occ.certain for occ in old)
    return read.memo["bare", fpath]


def _apply_word_replacement(text: str, old_name: str, new_name: str) -> str:
    """Replace old_name with new_name at word boundaries."""
    return re.sub(word_pattern(old_name), new_name, text)


def _classify_line(line_text: str, old_name: str, language: str) -> str:
    """Classify a matching line as import/definition/usage/string."""
    stripped = line_text.strip()
    
    # Fix E: Check if inside f-string or template literal interpolation FIRST
    if _is_inside_interpolation(line_text, old_name, language):
        return "usage"  # Interpolations are usages, not strings
    
    # Check if symbol appears outside string context - if so, it's a usage/definition/import
    # We need to find all string boundaries and check if old_name appears outside them
    string_boundaries = []  # List of (start, end) positions of string contents
    
    # Find f-strings first (Python) - they can contain nested quotes in interpolations
    # Bug 15: Handle rf/fr/Fr/fR/RF/FR prefixes (raw f-strings)
    if language == "python":
        fstring_start = re.compile(r"[rR]?[fF]('''|\"\"\"|\"|')|[fF][rR]?('''|\"\"\"|\"|')")
        start = 0
        while True:
            match = fstring_start.search(stripped, start)
            if not match:
                break
            # Bug 15: Handle both regex groups (rf prefix vs fr prefix)
            quote = match.group(1) or match.group(2)
            quote_len = len(quote)
            quote_start = match.start()
            # Find the closing quote, but skip over {..} interpolation content
            search_start = match.end()
            brace_level = 0
            i = search_start
            while i < len(stripped):
                # Fix 5: For triple quotes, compare the full quote substring; for single quotes, compare char
                if quote_len == 1:
                    c = stripped[i]
                    if c == '{':
                        brace_level += 1
                    elif c == '}':
                        if brace_level > 0:
                            brace_level -= 1
                    elif c == quote and brace_level == 0:
                        # Found closing quote at same brace level
                        string_boundaries.append((quote_start, i + 1))
                        start = i + 1
                        break
                else:
                    # Triple quote - compare substring
                    if stripped[i:i+quote_len] == quote and brace_level == 0:
                        string_boundaries.append((quote_start, i + quote_len))
                        start = i + quote_len
                        break
                    c = stripped[i]
                    if c == '{':
                        brace_level += 1
                    elif c == '}':
                        if brace_level > 0:
                            brace_level -= 1
                i += 1
            else:
                # No closing quote found - unclosed f-string
                break
    
    # Find triple-quoted strings first
    for triple_q in ('"""', "'''"):
        start = 0
        while True:
            idx = stripped.find(triple_q, start)
            if idx < 0:
                break
            # Fix 3: Skip if already inside an f-string boundary
            in_fstring = any(start <= idx < end for start, end in string_boundaries)
            if in_fstring:
                start = idx + 1
                continue
            end_idx = stripped.find(triple_q, idx + 3)
            if end_idx >= 0:
                string_boundaries.append((idx, end_idx + 3))
                start = end_idx + 3
            else:
                break
    
    # Find single-quoted strings
    # Bug 1: Fix escaped closing quote handling - use inner loop to find non-escaped closing quote
    for q in ('"', "'", '`'):
        start = 0
        while True:
            idx = stripped.find(q, start)
            if idx < 0:
                break
            # Skip if inside a triple-quoted string or f-string (already processed)
            in_existing = any(s <= idx < e for s, e in string_boundaries)
            if in_existing:
                start = idx + 1
                continue
            
            # Bug 3: Check for escaped opening quotes - count preceding backslashes
            if idx > 0:
                backslash_count = 0
                k = idx - 1
                while k >= 0 and stripped[k] == '\\':
                    backslash_count += 1
                    k -= 1
                # If odd number of backslashes, quote is escaped - skip it
                if backslash_count % 2 == 1:
                    start = idx + 1
                    continue
            
            # Bug 1/B-5: Inner loop to find non-escaped closing quote for the same string
            search_pos = idx + 1
            while True:
                end_idx = stripped.find(q, search_pos)
                if end_idx < 0:
                    # No closing quote found - advance past opening quote to avoid infinite loop
                    start = idx + 1
                    break
                # Check if closing quote is escaped
                if end_idx > 0:
                    backslash_count = 0
                    k = end_idx - 1
                    while k >= 0 and stripped[k] == '\\':
                        backslash_count += 1
                        k -= 1
                    # If odd number of backslashes, closing quote is escaped - continue searching
                    if backslash_count % 2 == 1:
                        search_pos = end_idx + 1
                        continue
                # Found non-escaped closing quote
                string_boundaries.append((idx, end_idx + 1))
                start = end_idx + 1
                break  # Exit inner loop, continue outer loop
            else:
                # Inner loop exhausted without finding closing quote
                break  # Exit outer loop
    
    # Check if old_name appears outside all string boundaries
    # Use word boundary matching
    pattern = re.compile(word_pattern(old_name))
    for match in pattern.finditer(stripped):
        match_start, match_end = match.start(), match.end()
        # Check if this occurrence is outside ALL string boundaries
        outside_strings = True
        for str_start, str_end in string_boundaries:
            if str_start <= match_start < str_end:
                outside_strings = False
                break
        if outside_strings:
            # Symbol appears outside string context - check if it's definition/import/usage
            pat = _IMPORT_PATTERNS.get(language)
            if pat and pat.match(stripped):
                return "import"
            def_pat = _DEF_PATTERNS.get(language)
            if def_pat:
                concrete = re.compile(fill_name_template(def_pat.pattern, old_name))
                if concrete.match(stripped):
                    return "definition"
            return "usage"
    
    # Check import/definition patterns before classifying as "string"
    # (Ruby require, Go import, PHP require have identifiers inside quotes)
    pat = _IMPORT_PATTERNS.get(language)
    if pat and pat.match(stripped):
        return "import"

    def_pat = _DEF_PATTERNS.get(language)
    if def_pat:
        concrete = re.compile(fill_name_template(def_pat.pattern, old_name))
        if concrete.match(stripped):
            return "definition"

    # Symbol only appears inside string boundaries → "string"
    for str_start, str_end in string_boundaries:
        between = stripped[str_start:str_end]
        if old_name in between:
            return "string"

    return "usage"


def _scan_non_code_files(store, owner, name, index, old_name):
    """Scan non-code files for word-boundary matches -> warnings."""
    warnings = []
    pattern = re.compile(word_pattern(old_name))
    for fpath in index.source_files:
        ext = PurePosixPath(fpath).suffix.lower()
        if ext not in _NON_CODE_EXTENSIONS:
            continue
        content, read_error = _get_file_content_safe(store, owner, name, fpath)
        if read_error:
            warnings.append({"file": fpath, "reason": "file_read_error", "error": read_error})
            continue
        if not content:
            continue
        for i, line in enumerate(content.splitlines()):
            if pattern.search(line):
                warnings.append({"file": fpath, "line": i + 1, "text": line.rstrip(), "reason": "non-code file"})
    return warnings


# ---------------------------------------------------------------------------
# Fix A: Path alias detection and warning
# ---------------------------------------------------------------------------

def _detect_path_alias(import_line: str) -> Optional[str]:
    """Detect if an import line uses a path alias like @/, $lib/, ~/."""
    for alias_name, pattern in _PATH_ALIAS_PATTERNS.items():
        if pattern.search(import_line):
            return alias_name
    return None


def _resolve_path_alias(alias: str, import_line: str, old_file: str) -> Optional[str]:
    """Attempt to resolve a path alias to a file path.
    
    Returns the resolved path if resolution is unambiguous, or None if it requires
    tsconfig.json analysis (e.g., @ alias could mean src/, app/, or root/).
    
    Note: This function is conservative - it only returns a resolved path when
    the mapping is standardized across most projects. For @/, which varies by
    project configuration, we return None and let the caller warn about manual rewrite.
    """
    # Extract the import specifier from the line
    match = re.search(r"['\"]([^'\"]+)['\"]", import_line)
    if not match:
        return None
    
    specifier = match.group(1)
    
    # Only resolve aliases with standardized mappings
    # $lib in SvelteKit consistently maps to src/lib
    if alias == "$lib" and specifier.startswith("$lib/"):
        resolved = specifier.replace("$lib/", "src/lib/")
        return resolved
    
    # ~ is ambiguous (could be src/, root/, or project root/) - don't guess
    # @ is highly ambiguous (@ → src/, @ → app/, @ → root/) - don't guess
    # These require tsconfig.json analysis which we don't do
    
    return None


def _compute_new_import(old_import_line, old_file, new_file, sym_name, language) -> Tuple[str, Optional[str]]:
    """Rewrite an import line from old_file to new_file.
    
    Returns (new_line, warning) tuple:
    - (new_line, None) if rewrite succeeded
    - (old_import_line, warning_message) if rewrite not possible
    
    Fix A: Detects path aliases and warns when they can't be rewritten.
    """
    warning = None
    
    if language == "python":
        old_module = _file_to_module(old_file)
        new_module = _file_to_module(new_file)
        if old_module in old_import_line:
            return old_import_line.replace(old_module, new_module), None
        return old_import_line, f"Python module path '{old_module}' not found in import line"
    
    elif language in ("typescript", "javascript"):
        # Fix A: Check for path aliases first
        alias = _detect_path_alias(old_import_line)
        if alias:
            # Attempt to resolve the alias
            resolved = _resolve_path_alias(alias, old_import_line, old_file)
            if resolved:
                # Check if resolved path matches old_file (without extension)
                old_spec = PurePosixPath(old_file).with_suffix("").as_posix()
                # Handle cases where resolved might or might not include extension
                resolved_no_ext = resolved.removesuffix(".ts").removesuffix(".js").removesuffix(".tsx").removesuffix(".jsx")
                if resolved == old_spec or resolved_no_ext == old_spec:
                    # We can rewrite: replace the alias specifier with new path (keeping alias prefix)
                    match = re.search(r"['\"]([^'\"]+)['\"]", old_import_line)
                    if match:
                        old_specifier = match.group(1)
                        # Extract the path part after the alias prefix
                        # @/models/user -> models/user (the part that maps to src/models/user)
                        # We need to replace this with the new path part
                        alias_prefix = f"{alias}/"
                        if old_specifier.startswith(alias_prefix):
                            # Get the path after the alias prefix
                            alias_path = old_specifier[len(alias_prefix):]
                            # Build new specifier: alias_prefix + new_path
                            # The new path should be relative to the alias root (e.g., src/)
                            new_spec = PurePosixPath(new_file).with_suffix("").as_posix()
                            # If new file starts with src/, convert to alias path
                            if new_spec.startswith("src/"):
                                new_alias_path = new_spec[4:]  # Remove src/ prefix
                            else:
                                new_alias_path = new_spec
                            new_alias_spec = f"{alias_prefix}{new_alias_path}"
                            return old_import_line.replace(old_specifier, new_alias_spec), None
            # Can't resolve alias - return warning
            warning = f"Path alias '{alias}' detected in import. Manual rewrite may be required: '{old_import_line}'"
            return old_import_line, warning
        
        # Standard path rewrite (no alias)
        old_spec = PurePosixPath(old_file).with_suffix("").as_posix()
        new_spec = PurePosixPath(new_file).with_suffix("").as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        # Path didn't match - check for relative imports
        warning = f"Import specifier doesn't match file path '{old_spec}'. May be relative import or alias."
        return old_import_line, warning
    
    elif language == "rust":
        # Rust: use crate::old_mod::Symbol; → use crate::new_mod::Symbol;
        # Path separator is :: — convert file paths to :: notation
        def _file_to_rust_path(file_path: str) -> str:
            p = PurePosixPath(file_path).with_suffix("")
            # src/models/user.rs → models::user; lib.rs → crate root
            parts = list(p.parts)
            if parts and parts[0] == "src":
                parts = parts[1:]
            return "::".join(parts)

        old_mod = _file_to_rust_path(old_file)
        new_mod = _file_to_rust_path(new_file)
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        # Try with crate:: prefix stripped from both
        for prefix in ("crate::", "super::", "self::"):
            prefixed_old = f"{prefix}{old_mod}"
            if prefixed_old in old_import_line:
                return old_import_line.replace(prefixed_old, f"{prefix}{new_mod}"), None
        return old_import_line, f"Rust module path '{old_mod}' not found in use statement"

    elif language == "go":
        # Go: import "old/pkg/path" → import "new/pkg/path"
        old_spec = PurePosixPath(old_file).parent.as_posix()
        new_spec = PurePosixPath(new_file).parent.as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        # Try with just the file stem (package name = directory name)
        old_dir = PurePosixPath(old_file).parent.name
        new_dir = PurePosixPath(new_file).parent.name
        if old_dir and old_dir in old_import_line:
            return old_import_line.replace(old_dir, new_dir), None
        return old_import_line, f"Go package path '{old_spec}' not found in import"

    elif language == "java" or language == "kotlin":
        # Java/Kotlin: import com.example.old_pkg.Symbol; → com.example.new_pkg.Symbol;
        # Convert file path to dot-separated package: src/main/java/com/example/User.java → com.example.User
        def _file_to_java_pkg(file_path: str) -> str:
            p = PurePosixPath(file_path).with_suffix("")
            parts = list(p.parts)
            # Strip common source roots: src/main/java/, src/main/kotlin/, src/
            for root in (("src", "main", "java"), ("src", "main", "kotlin"), ("src",)):
                if tuple(parts[:len(root)]) == root:
                    parts = parts[len(root):]
                    break
            return ".".join(parts)

        old_pkg = _file_to_java_pkg(old_file)
        new_pkg = _file_to_java_pkg(new_file)
        if old_pkg in old_import_line:
            return old_import_line.replace(old_pkg, new_pkg), None
        return old_import_line, f"Java package path '{old_pkg}' not found in import"

    elif language == "csharp":
        # C#: using OldNamespace.Sub; → using NewNamespace.Sub;
        # Convert file path to dot-separated namespace
        def _file_to_csharp_ns(file_path: str) -> str:
            p = PurePosixPath(file_path).with_suffix("")
            parts = list(p.parts)
            if parts and parts[0] == "src":
                parts = parts[1:]
            return ".".join(parts)

        old_ns = _file_to_csharp_ns(old_file)
        new_ns = _file_to_csharp_ns(new_file)
        if old_ns in old_import_line:
            return old_import_line.replace(old_ns, new_ns), None
        return old_import_line, f"C# namespace '{old_ns}' not found in using statement"

    elif language == "php":
        # PHP: use App\Old\Models\User; → use App\New\Models\User;
        # Convert file path to backslash-separated namespace
        def _file_to_php_ns(file_path: str) -> str:
            p = PurePosixPath(file_path).with_suffix("")
            parts = list(p.parts)
            if parts and parts[0] == "src":
                parts = parts[1:]
            return "\\".join(parts)

        old_ns = _file_to_php_ns(old_file)
        new_ns = _file_to_php_ns(new_file)
        if old_ns in old_import_line:
            return old_import_line.replace(old_ns, new_ns), None
        return old_import_line, f"PHP namespace '{old_ns}' not found in use statement"

    elif language == "ruby":
        # Ruby: require 'old/path' → require 'new/path' (file path based)
        old_spec = PurePosixPath(old_file).with_suffix("").as_posix()
        new_spec = PurePosixPath(new_file).with_suffix("").as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"Ruby require path '{old_spec}' not found in require statement"

    elif language in ("c", "cpp", "objc", "arduino"):
        # C/C++/ObjC/Arduino: #include "old/path.h" → #include "new/path.h"
        # Only rewrite quoted includes (not angle-bracket system includes)
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        # Try without extension
        old_stem = PurePosixPath(old_file).with_suffix("").as_posix()
        new_stem = PurePosixPath(new_file).with_suffix("").as_posix()
        if old_stem in old_import_line:
            return old_import_line.replace(old_stem, new_stem), None
        return old_import_line, f"Include path '{old_spec}' not found in #include"

    elif language == "swift":
        # Swift: import OldModule → import NewModule
        # Module name = directory name or project name
        old_mod = PurePosixPath(old_file).parent.name or PurePosixPath(old_file).stem
        new_mod = PurePosixPath(new_file).parent.name or PurePosixPath(new_file).stem
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"Swift module '{old_mod}' not found in import"

    elif language == "scala":
        # Scala: import com.example.old.Symbol → import com.example.new.Symbol
        # Same dot-separated convention as Java
        def _file_to_scala_pkg(file_path: str) -> str:
            p = PurePosixPath(file_path).with_suffix("")
            parts = list(p.parts)
            for root in (("src", "main", "scala"), ("src",)):
                if tuple(parts[:len(root)]) == root:
                    parts = parts[len(root):]
                    break
            return ".".join(parts)

        old_pkg = _file_to_scala_pkg(old_file)
        new_pkg = _file_to_scala_pkg(new_file)
        if old_pkg in old_import_line:
            return old_import_line.replace(old_pkg, new_pkg), None
        return old_import_line, f"Scala package path '{old_pkg}' not found in import"

    elif language == "haskell":
        # Haskell: import Data.Old.Module → import Data.New.Module
        # Module path = dot-separated from file path
        def _file_to_haskell_mod(file_path: str) -> str:
            p = PurePosixPath(file_path).with_suffix("")
            parts = list(p.parts)
            if parts and parts[0] == "src":
                parts = parts[1:]
            return ".".join(parts)

        old_mod = _file_to_haskell_mod(old_file)
        new_mod = _file_to_haskell_mod(new_file)
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"Haskell module '{old_mod}' not found in import"

    elif language == "dart":
        # Dart: import 'package:pkg/old/path.dart' → import 'package:pkg/new/path.dart'
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        # Try lib-relative: lib/old/file.dart → old/file.dart in import
        old_lib = PurePosixPath(old_file).as_posix().removeprefix("lib/")
        new_lib = PurePosixPath(new_file).as_posix().removeprefix("lib/")
        if old_lib in old_import_line:
            return old_import_line.replace(old_lib, new_lib), None
        return old_import_line, f"Dart path '{old_spec}' not found in import"

    elif language == "asm":
        # ASM: .include "old/path.asm" → .include "new/path.asm"
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"ASM include path '{old_spec}' not found"

    elif language == "vhdl":
        # VHDL: use ieee.std_logic_1164.all; → package-level, rarely rewritten
        old_spec = PurePosixPath(old_file).stem
        new_spec = PurePosixPath(new_file).stem
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"VHDL use clause '{old_spec}' not found"

    elif language == "verilog":
        # Verilog: `include "old/path.vh" → `include "new/path.vh"
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"Verilog include path '{old_spec}' not found"

    elif language in ("elixir", "gleam"):
        # Elixir: alias OldModule.Name → alias NewModule.Name
        # Gleam: import old/module → import new/module
        old_spec = PurePosixPath(old_file).with_suffix("").as_posix()
        new_spec = PurePosixPath(new_file).with_suffix("").as_posix()
        if language == "elixir":
            # Elixir modules are dot-separated, capitalized
            old_mod = ".".join(p.capitalize() for p in PurePosixPath(old_file).with_suffix("").parts if p != "lib")
            new_mod = ".".join(p.capitalize() for p in PurePosixPath(new_file).with_suffix("").parts if p != "lib")
        else:
            old_mod = old_spec
            new_mod = new_spec
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"{language.capitalize()} module '{old_mod}' not found in import"

    elif language in ("perl", "groovy"):
        # Perl: use Old::Module; → use New::Module;  (:: separator)
        # Groovy: import old.pkg.Class → import new.pkg.Class (same as Java)
        sep = "::" if language == "perl" else "."
        def _file_to_mod(file_path: str) -> str:
            p = PurePosixPath(file_path).with_suffix("")
            parts = list(p.parts)
            if parts and parts[0] in ("lib", "src"):
                parts = parts[1:]
            return sep.join(parts)

        old_mod = _file_to_mod(old_file)
        new_mod = _file_to_mod(new_file)
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"{language.capitalize()} module '{old_mod}' not found in import"

    elif language in ("lua", "luau"):
        # Lua: require("old.module") or require 'old/module'
        # Try dot-separated first, then slash-separated
        old_dot = PurePosixPath(old_file).with_suffix("").as_posix().replace("/", ".")
        new_dot = PurePosixPath(new_file).with_suffix("").as_posix().replace("/", ".")
        if old_dot in old_import_line:
            return old_import_line.replace(old_dot, new_dot), None
        old_slash = PurePosixPath(old_file).with_suffix("").as_posix()
        new_slash = PurePosixPath(new_file).with_suffix("").as_posix()
        if old_slash in old_import_line:
            return old_import_line.replace(old_slash, new_slash), None
        return old_import_line, "Lua module path not found in require"

    elif language == "julia":
        # Julia: using OldModule.Sub → using NewModule.Sub
        old_mod = ".".join(PurePosixPath(old_file).with_suffix("").parts)
        new_mod = ".".join(PurePosixPath(new_file).with_suffix("").parts)
        if parts := [p for p in PurePosixPath(old_file).with_suffix("").parts if p != "src"]:
            old_mod = ".".join(parts)
        if parts := [p for p in PurePosixPath(new_file).with_suffix("").parts if p != "src"]:
            new_mod = ".".join(parts)
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"Julia module '{old_mod}' not found in import"

    elif language == "proto":
        # Proto: import "old/path.proto" → import "new/path.proto"
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"Proto import path '{old_spec}' not found"

    elif language == "fortran":
        # Fortran: use old_module → use new_module
        old_mod = PurePosixPath(old_file).stem
        new_mod = PurePosixPath(new_file).stem
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"Fortran module '{old_mod}' not found in use"

    elif language == "r":
        # R: library(old_name) -> library(new_name)
        old_mod = PurePosixPath(old_file).stem
        new_mod = PurePosixPath(new_file).stem
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"R module '{old_mod}' not found in library()"

    elif language == "gdscript":
        # GDScript: preload("old/path") -> preload("new/path")
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        old_stem = PurePosixPath(old_file).with_suffix("").as_posix()
        new_stem = PurePosixPath(new_file).with_suffix("").as_posix()
        if old_stem in old_import_line:
            return old_import_line.replace(old_stem, new_stem), None
        return old_import_line, "GDScript path not found in preload()"

    elif language == "bash":
        # Bash: source old/path -> source new/path
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"Bash source path '{old_spec}' not found"

    elif language == "autohotkey":
        # AutoHotkey: #Include old/path -> #Include new/path
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"AutoHotkey include path '{old_spec}' not found"

    elif language in ("css", "scss", "sass", "less", "styl"):
        # CSS family: @import "old/path" -> @import "new/path"
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"{language} import path '{old_spec}' not found"

    elif language in ("solidity", "dlang"):
        # Solidity/D: import "old/path" -> import "new/path"
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"{language} import path '{old_spec}' not found"

    elif language == "zig":
        # Zig: const x = @import("old/path") -> const x = @import("new/path")
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"Zig import path '{old_spec}' not found"

    elif language == "powershell":
        # PowerShell: Import-Module Old -> Import-Module New
        old_mod = PurePosixPath(old_file).stem
        new_mod = PurePosixPath(new_file).stem
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"PowerShell module '{old_mod}' not found"

    elif language in ("ocaml", "fsharp"):
        # OCaml/F#: open OldModule -> open NewModule
        old_mod = ".".join(PurePosixPath(old_file).with_suffix("").parts[-2:])
        new_mod = ".".join(PurePosixPath(new_file).with_suffix("").parts[-2:])
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"{language} module '{old_mod}' not found"

    elif language == "clojure":
        # Clojure: (require '[old.ns]) -> (require '[new.ns])
        old_ns = PurePosixPath(old_file).with_suffix("").as_posix().replace("/", ".")
        new_ns = PurePosixPath(new_file).with_suffix("").as_posix().replace("/", ".")
        if old_ns in old_import_line:
            return old_import_line.replace(old_ns, new_ns), None
        return old_import_line, f"Clojure namespace '{old_ns}' not found"

    elif language == "racket":
        # Racket: (require "old/path.rkt") -> (require "new/path.rkt"). A string
        # require carries a real relative path, so rewrite the path itself
        # rather than a module name.
        if old_file in old_import_line:
            return old_import_line.replace(old_file, new_file), None
        old_mod = PurePosixPath(old_file).name
        new_mod = PurePosixPath(new_file).name
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"Racket module '{old_mod}' not found"

    elif language in ("elisp", "commonlisp"):
        # Elisp/Common Lisp: (require 'old-module) -> (require 'new-module)
        old_mod = PurePosixPath(old_file).stem
        new_mod = PurePosixPath(new_file).stem
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"{language} module '{old_mod}' not found"

    elif language == "nim":
        # Nim: import old/module -> import new/module
        old_spec = PurePosixPath(old_file).with_suffix("").as_posix().replace("/", ".")
        new_spec = PurePosixPath(new_file).with_suffix("").as_posix().replace("/", ".")
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"Nim module '{old_spec}' not found"

    elif language == "tcl":
        # Tcl: source old/path -> source new/path
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"Tcl source path '{old_spec}' not found"

    elif language == "pascal":
        # Pascal: uses OldUnit -> uses NewUnit
        old_unit = PurePosixPath(old_file).stem
        new_unit = PurePosixPath(new_file).stem
        if old_unit in old_import_line:
            return old_import_line.replace(old_unit, new_unit), None
        return old_import_line, f"Pascal unit '{old_unit}' not found"

    elif language == "ada":
        # Ada: with Old_Package -> with New_Package
        old_pkg = PurePosixPath(old_file).with_suffix("").as_posix().replace("/", ".")
        new_pkg = PurePosixPath(new_file).with_suffix("").as_posix().replace("/", ".")
        if old_pkg in old_import_line:
            return old_import_line.replace(old_pkg, new_pkg), None
        return old_import_line, f"Ada package '{old_pkg}' not found"

    elif language == "cobol":
        # COBOL: COPY old-file -> COPY new-file (physical file reference)
        old_spec = PurePosixPath(old_file).stem.upper()
        new_spec = PurePosixPath(new_file).stem.upper()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"COBOL COPY file '{old_spec}' not found"

    elif language == "matlab":
        # MATLAB: import old.pkg.* -> import new.pkg.*
        old_pkg = PurePosixPath(old_file).with_suffix("").as_posix().replace("/", ".")
        new_pkg = PurePosixPath(new_file).with_suffix("").as_posix().replace("/", ".")
        if old_pkg in old_import_line:
            return old_import_line.replace(old_pkg, new_pkg), None
        return old_import_line, f"MATLAB package '{old_pkg}' not found"

    elif language == "apex":
        # Apex: import old.pkg.Class -> import new.pkg.Class
        old_pkg = PurePosixPath(old_file).with_suffix("").as_posix().replace("/", ".")
        new_pkg = PurePosixPath(new_file).with_suffix("").as_posix().replace("/", ".")
        if old_pkg in old_import_line:
            return old_import_line.replace(old_pkg, new_pkg), None
        return old_import_line, f"Apex package '{old_pkg}' not found"

    elif language == "sql":
        # SQL/dbt: {{ ref('model') }} — warn only, can't auto-rewrite
        return old_import_line, "SQL/dbt ref() cannot be auto-rewritten; manual update required"

    elif language == "graphql":
        # GraphQL: # import 'path' — convention-based, warn only
        return old_import_line, "GraphQL imports are convention-based; manual update required"

    elif language == "hcl":
        # HCL/Terraform: module "name" { source = "..." } — warn only
        return old_import_line, "HCL/Terraform module source cannot be auto-rewritten; manual update required"

    elif language in ("razor", "blade", "ejs", "aspx"):
        # Template engines: mixed syntax, path-based rewrite
        old_spec = PurePosixPath(old_file).as_posix()
        new_spec = PurePosixPath(new_file).as_posix()
        if old_spec in old_import_line:
            return old_import_line.replace(old_spec, new_spec), None
        return old_import_line, f"{language} import path not found"

    elif language in ("al", "nix", "verse"):
        # AL/Nix/Verse: module-based, stem rewrite
        old_mod = PurePosixPath(old_file).stem
        new_mod = PurePosixPath(new_file).stem
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"{language} module '{old_mod}' not found"

    elif language == "erlang":
        # Erlang: -import(Module, [Func/Arity]) -> -import(NewModule, ...)
        old_mod = PurePosixPath(old_file).stem
        new_mod = PurePosixPath(new_file).stem
        if old_mod in old_import_line:
            return old_import_line.replace(old_mod, new_mod), None
        return old_import_line, f"Erlang module '{old_mod}' not found"

    return old_import_line, f"Unsupported language '{language}' for import rewrite"


# (L-373) The writer's JavaScript-family branch, and with Python and Rust the
# languages whose import line is a `{...}` list written by `_bound_names`.
# `_merge_renamed_records` reads the same set, so a language added to the
# list-form writer reaches the merge too.
_JS_IMPORT_LANGUAGES = ("typescript", "javascript", "tsx", "jsx", "vue", "svelte")
_LIST_IMPORT_LANGUAGES = frozenset({"python", "rust", *_JS_IMPORT_LANGUAGES})


def _bound_names(names, aliases, sep=" as "):
    """(L-373) The entries of a `{...}` list that bind what the import bound.

    `names` holds one entry per binding, by IMPORTED name: `a, a as b` is
    `['a', 'a']` with `{'b': 'a'}`. So a name is written plain when it appears
    more often than its aliases, and every alias is written as
    `imported as local`, including one whose imported name is missing from
    `names` (the Python extractor merges a later same-module line's aliases
    but not its names). `sep` is the language's rename word (Scala's
    is ` => `, L-377).
    """
    aliases = aliases or {}
    locals_of: dict[str, list[str]] = {}
    for local, imported in aliases.items():
        locals_of.setdefault(imported, []).append(local)
    parts: list[str] = []
    seen: set[str] = set()
    for n in names:
        if n in seen:
            continue
        seen.add(n)
        if names.count(n) > len(locals_of.get(n, [])):
            parts.append(n)
        parts.extend(f"{n}{sep}{local}" for local in locals_of.get(n, []))
    for imported, locals_ in locals_of.items():
        if imported not in seen:
            parts.extend(f"{imported}{sep}{local}" for local in locals_)
    return parts


def _format_import_line(imp_dict, language):
    """Reconstruct an import line from a parsed import dict."""
    spec = imp_dict["specifier"]
    names = imp_dict.get("names", [])
    # (L-362, L-373) `aliases` maps local name -> imported name. A moved body
    # calls the local name, so every language that records one writes it back.
    aliases = imp_dict.get("aliases") or {}
    local_of = {imported: local for local, imported in aliases.items()}
    if language == "python":
        if imp_dict.get("line"):
            # (row 52) `import a.b as c`, read from the file as written.
            return imp_dict["line"]
        if imp_dict.get("star"):
            # (L-380) `from m import *` and `import m` share one stored
            # record; the matcher marks the star on a copy.
            return f"from {spec} import *"
        if names or aliases:
            return f"from {spec} import {', '.join(_bound_names(names, aliases))}"
        return f"import {spec}"
    elif language in _JS_IMPORT_LANGUAGES:
        if names:
            return f"import {{ {', '.join(_bound_names(names, aliases))} }} from '{spec}';"
        return f"import '{spec}';"
    elif language == "rust":
        rust_spec = spec.replace("/", "::")
        # (L-362) The extractor keeps ` as c` and `::*` out of the specifier
        # and records them as `rename`, `aliases` and `glob`; write them back.
        # A full-path `use a::b as c;` has no `names` and is written by `rename`.
        if names:
            return f"use {rust_spec}::{{{', '.join(_bound_names(names, aliases))}}};"
        if imp_dict.get("glob"):
            return f"use {rust_spec}::*;"
        if imp_dict.get("rename"):
            return f"use {rust_spec} as {imp_dict['rename']};"
        return f"use {rust_spec};"
    elif language == "go":
        return f'import "{spec}"'
    elif language in ("java", "kotlin", "groovy"):
        suffix = ";" if language in ("java", "groovy") else ""
        if imp_dict.get("static"):
            # (L-379) A static import names a member, or with no names every
            # member: `import java.lang.Math.max;` does not compile.
            if not names:
                return f"import static {spec}.*{suffix}"
            member = spec if spec.endswith(f".{names[0]}") else f"{spec}.{names[0]}"
            return f"import static {member}{suffix}"
        # (L-373) The extractor's JVM specifier already ends in the imported
        # type (`java.util.List`, names `["List"]`), so appending the name
        # unconditionally wrote `import java.util.List.List;`. A package-only
        # specifier still gets it. Kotlin's `as` name is written back.
        target = spec
        if names and not spec.endswith(f".{names[0]}"):
            target = f"{spec}.{names[0]}"
        alias = f" as {local_of[names[0]]}" if names and names[0] in local_of and language == "kotlin" else ""
        return f"import {target}{alias}{suffix}"
    elif language == "scala":
        if aliases:
            # (L-377) A rename is written back in the brace form, which
            # Scala 2 and 3 both read: `import a.b.{C => D}`.
            return f"import {spec}.{{{', '.join(_bound_names(names, aliases, ' => '))}}}"
        if names and len(names) > 1:
            return f"import {spec}.{{{', '.join(names)}}}"
        elif names:
            # (L-383) A plain `import a.b.C` keeps C in its specifier, as
            # the JVM languages' do (L-373); the member is not repeated. The
            # record says so with `member`: `import a.b.{b}` has the same
            # specifier and names and must still be written `a.b.b`.
            if imp_dict.get("member"):
                return f"import {spec}"
            return f"import {spec}.{names[0]}"
        return f"import {spec}"
    elif language == "csharp":
        return f"using {spec};"
    elif language == "php":
        return f"use {spec};"
    elif language == "ruby":
        return f"require '{spec}'"
    elif language in ("c", "cpp", "objc", "arduino"):
        return f'#include "{spec}"'
    elif language == "vhdl":
        return f"use {spec};"
    elif language == "verilog":
        return f'`include "{spec}"'
    elif language == "swift":
        return f"import {spec}"
    elif language == "haskell":
        if names:
            return f"import {spec} ({', '.join(names)})"
        return f"import {spec}"
    elif language == "dart":
        return f"import '{spec}';"
    elif language == "elixir":
        if names:
            return f"alias {spec}.{{{', '.join(names)}}}"
        return f"alias {spec}"
    elif language == "perl":
        perl_spec = spec.replace("/", "::")
        return f"use {perl_spec};"
    elif language in ("lua", "luau"):
        lua_spec = spec.replace("/", ".")
        return f'require("{lua_spec}")'
    elif language == "julia":
        return f"using {spec}"
    elif language == "proto":
        return f'import "{spec}";'
    elif language == "fortran":
        return f"use {spec}"
    elif language == "asm":
        return f'.include "{spec}"'
    elif language == "gleam":
        return f"import {spec}"
    elif language == "r":
        return f"library({spec})"
    elif language == "gdscript":
        return f'preload("{spec}")'
    elif language == "graphql":
        return f'# import {spec}'
    elif language in ("css", "scss", "sass", "less", "styl"):
        return f"@import '{spec}';"
    elif language == "solidity":
        return f'import "{spec}";'
    elif language == "zig":
        return f'const {names[0] if names else "mod"} = @import("{spec}");'
    elif language == "powershell":
        return f"Import-Module {spec}"
    elif language in ("ocaml", "fsharp"):
        return f"open {spec}"
    elif language == "clojure":
        if names:
            return f"(:require [{spec} :refer [{', '.join(names)}]])"
        return f"(:require [{spec}])"
    elif language == "racket":
        if names:
            return f'(require (only-in "{spec}" {" ".join(names)}))'
        return f'(require "{spec}")'
    elif language in ("elisp", "commonlisp"):
        return f"(require '{spec})"
    elif language == "nim":
        return f"import {spec}"
    elif language == "tcl":
        return f"source {spec}"
    elif language == "dlang":
        return f'import {spec};'
    elif language == "pascal":
        return f"uses {spec};"
    elif language == "ada":
        return f"with {spec};"
    elif language == "cobol":
        return f"      COPY {spec}."
    elif language == "matlab":
        return f"import {spec}.*"
    elif language == "apex":
        return f"import {spec};"
    elif language == "sql":
        return f"{{{{ ref('{spec}') }}}}"
    elif language == "hcl":
        return f'module "{spec}" {{}}'
    elif language == "autohotkey":
        return f"#Include {spec}"
    elif language in ("razor", "blade", "ejs"):
        return f"@import '{spec}'"
    elif language == "aspx":
        # Path-shaped spec is a user control; anything else is a namespace.
        if "/" in spec or spec.lower().endswith((".ascx", ".aspx", ".master")):
            return f'<%@ Register Src="{spec}" TagPrefix="uc" TagName="Control" %>'
        return f'<%@ Import Namespace="{spec}" %>'
    elif language in ("al", "nix", "verse"):
        return f"import {spec}"
    elif language == "erlang":
        return f"-import({spec}, [])."
    return f"import {spec}"


# ---------------------------------------------------------------------------
# Fix B: Qualified import detection (check all parts)
# ---------------------------------------------------------------------------

def _check_qualified_import_used(body: str, specifier: str) -> bool:
    """Check if a qualified import specifier is actually used in the body.
    
    Fix B: For qualified imports like 'os.path', we need to verify the qualified
    access pattern is used, not just that one of the parts appears as a word.
    E.g., 'os.path.join' should return True only if the qualified access pattern
    appears in the body, not just if 'path' appears as a word in variable names.
    
    For single-part imports (no dots), we check if that part appears as a word.
    """
    # Check full qualified name first
    if re.search(word_pattern(specifier), body):
        return True
    
    # For qualified imports (with dots), check if used in qualified access pattern
    parts = specifier.split(".")
    if len(parts) >= 2:
        # Build regex that checks the first part is used followed by the rest
        # e.g., for os.path: check if 'os.path' or 'os\n.path' (cross-line) appears
        # or if os appears followed by . and then path
        qualified_pattern = re.escape(parts[0]) + r"(?:\s*\.\s*)" + re.escape(".".join(parts[1:]))
        # Fix 3: Add word boundary at BOTH ends of the full qualified pattern
        if re.search(word_left(parts[0]) + qualified_pattern + word_right(parts[-1]), body, re.DOTALL):
            return True
    elif len(parts) == 1:
        # Single-part import (e.g., `import os`): check if it appears as a word
        if re.search(word_pattern(specifier), body):
            return True
    
    return False


# ---------------------------------------------------------------------------
# Fix C: Smarter unique context expansion (track symbol occurrences)
# ---------------------------------------------------------------------------

def _count_symbol_occurrences(content: str, symbol_name: str) -> int:
    """Count how many times a symbol name appears at word boundaries in content."""
    pattern = re.compile(word_pattern(symbol_name))
    return len(pattern.findall(content))


def _is_repeated(content: str, text: str) -> bool:
    """``content.count(text) > 1``, without reading on once a second one is found."""
    first = content.find(text)
    return first >= 0 and content.find(text, first + max(len(text), 1)) >= 0


def _ensure_unique_context_smart(
    content: str, 
    lines: list[str], 
    match_line_idx: int, 
    old_text: str, 
    new_text: str,
    symbol_name: str,
    new_name: str,
    new_line: Optional[str] = None,
    symbol_count: Optional[int] = None,
) -> Tuple[str, str]:
    """Expand old_text/new_text only when necessary for uniqueness.

    ``new_line``: the match line as it is to be; every match on it replaced
    when None. ``symbol_count``: how often the name is in the file, when the
    caller counted.
    
    Fix C: This is smarter than the original - it tracks symbol occurrences.
    - If symbol name appears only once, no expansion needed (symbol is unique)
    - If old_text is already unique, no expansion needed
    - Otherwise, expand to make old_text unique
    """
    # Fix C: If symbol name is unique in the file, no expansion needed
    # (even if the line text is duplicated, the edit will still work correctly)
    if symbol_count is None:
        symbol_count = _count_symbol_occurrences(content, symbol_name)
    if symbol_count <= 1:
        return old_text, new_text
    
    # If old_text is already unique, no expansion needed
    if not _is_repeated(content, old_text):
        return old_text, new_text
    
    # Need to expand - do it smartly by including context that makes it unique
    line_sep = _detect_line_sep(content)
    above, below = 0, 0
    max_expand = 5
    while _is_repeated(content, old_text) and (above + below) < max_expand:
        # Fix 4: Prefer direction with more available content to avoid wasting budget
        above_room = match_line_idx - above - 1
        below_room = len(lines) - (match_line_idx + below + 1)

        if above_room >= 0 and (below_room <= 0 or above_room >= below_room):
            above += 1
        elif below_room > 0:
            below += 1
        else:
            break

        start = match_line_idx - above
        end = match_line_idx + below + 1
        expanded_lines = lines[start:end]
        # LE-1: Use content's line separator instead of hardcoded "\n"
        old_text = line_sep.join(expanded_lines)
        # Build new_text: replace the original match line within the expanded block
        new_lines = list(expanded_lines)
        # The original match line is at index `above` within the expanded slice
        # Apply word replacement to the line containing the symbol
        new_lines[above] = (
            new_line if new_line is not None
            else _apply_word_replacement(expanded_lines[above], symbol_name, new_name)
        )
        new_text = line_sep.join(new_lines)

    return old_text, new_text


# ---------------------------------------------------------------------------
# Fix D: TypeScript method overload signature extraction
# ---------------------------------------------------------------------------

def _extract_ts_overload_signatures(lines: list[str], def_line_idx: int, sym_name: str, line_sep: str = "\n") -> Tuple[str, int]:
    """Extract TypeScript overload signatures (consecutive function signatures).
    
    Fix D: Returns (old_text, end_line_idx) - the combined signatures and the last line index.
    LE-5: Uses line_sep parameter instead of hardcoded "\n".
    """
    # Check if this is an overload signature (function with type annotation but no body)
    first_line = lines[def_line_idx]
    if not _TS_OVERLOAD_PATTERN.match(first_line.strip()):
        return first_line.rstrip(), def_line_idx
    
    # Collect consecutive overload signatures
    signature_lines = [first_line.rstrip()]
    current_idx = def_line_idx + 1
    
    while current_idx < len(lines):
        next_line = lines[current_idx].strip()
        # Check if next line is also an overload signature for the same function
        if re.match(r"^\s*(export\s+)?function\s+" + re.escape(sym_name) + r"\s*\(", next_line):
            signature_lines.append(lines[current_idx].rstrip())
            current_idx += 1
        else:
            break
    
    # LE-5: Use line_sep instead of hardcoded "\n"
    return line_sep.join(signature_lines), current_idx - 1


# ---------------------------------------------------------------------------
# Fix E: F-string and template literal detection
# ---------------------------------------------------------------------------

def _is_inside_interpolation(line_text: str, symbol_name: str, language: str) -> bool:
    """Check if symbol name appears inside f-string interpolation or template literal.
    
    Fix E: 
    Python: f"...{symbol_name}..."
    JS/TS: `...${symbol_name}...`
    """
    stripped = line_text.strip()
    
    # Python f-string detection
    if language == "python":
        # Find f-string markers (including triple-quoted f-strings)
        # Bug 15: Handle rf/fr/Fr/fR/RF/FR prefixes (raw f-strings)
        fstring_pattern = re.compile(r"[rR]?[fF]('''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|\"[\s\S]*?\"|'[\s\S]*?')|[fF][rR]?('''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|\"[\s\S]*?\"|'[\s\S]*?')")
        for match in fstring_pattern.finditer(stripped):
            fstring_content = match.group(1) or match.group(2)
            # Bug 6: {{ }} are escaped literal braces in Python, not interpolation
            # Replace {{ and }} with placeholders before checking for interpolation
            escaped_content = fstring_content.replace("{{", "⟪ESCAPED_OPEN⟫").replace("}}", "⟪ESCAPED_CLOSE⟫")
            # Check for {symbol_name} inside the f-string (after removing escaped braces)
            interp_pattern = re.compile(r"\{[^}]*" + word_pattern(symbol_name) + r"[^}]*\}")
            if interp_pattern.search(escaped_content):
                return True
        # Also check for unclosed f-strings (opening quote found but no closing) - line is still in string
        # This handles the case where we start in an f-string but haven't found the end yet
        fstring_start = re.compile(r"[rR]?[fF]('''|\"\"\"|\"|')|[fF][rR]?('''|\"\"\"|\"|')")
        for match in fstring_start.finditer(stripped):
            quote = match.group(1) or match.group(2)
            # Find content after opening quote
            start = match.end()
            # For triple quotes, closing is the same triple quote
            if quote in ('"""', "'''"):
                end_quote = stripped.find(quote, start)
            else:
                end_quote = stripped.find(quote, start)
            if end_quote == -1:
                # Unclosed f-string - check if symbol is after opening
                content_after = stripped[start:]
                # Bug 6: Also handle escaped braces in unclosed f-strings
                escaped_content = content_after.replace("{{", "⟪ESCAPED_OPEN⟫").replace("}}", "⟪ESCAPED_CLOSE⟫")
                interp_pattern = re.compile(r"\{[^}]*" + word_pattern(symbol_name) + r"[^}]*\}")
                if interp_pattern.search(escaped_content):
                    return True
    
    # JS/TS template literal detection
    if language in ("typescript", "javascript"):
        # Find template literal markers (single-line: `...`)
        template_pattern = re.compile(r"`[^`]*`")
        for match in template_pattern.finditer(stripped):
            template_content = match.group()
            # Bug 12: Handle nested braces by using brace counting
            if _check_symbol_in_template_interp(template_content, symbol_name):
                return True
        
        # Also check for ${symbol_name} interpolation directly on the line
        # This catches multiline template literals where the interpolation line
        # has no backticks but is still inside a template literal
        if _check_symbol_in_template_interp(stripped, symbol_name):
            return True
    
    return False


def _check_symbol_in_template_interp(content: str, symbol_name: str) -> bool:
    """Check if symbol appears inside ${...} interpolation, handling nested braces.
    
    Bug 12: ${obj.method({key: value})} has nested braces that [^}]* can't handle.
    """
    i = 0
    while i < len(content):
        # Find ${
        if content[i:i+2] == '${':
            start = i + 2
            brace_depth = 1
            j = start
            while j < len(content) and brace_depth > 0:
                if content[j] == '{':
                    brace_depth += 1
                elif content[j] == '}':
                    brace_depth -= 1
                j += 1
            # Extract interpolation content (from ${ to matching })
            interp_content = content[start:j-1] if brace_depth == 0 else content[start:]
            # Check for symbol name at word boundary
            if re.search(word_pattern(symbol_name), interp_content):
                return True
            i = j
        else:
            i += 1
    return False


# ---------------------------------------------------------------------------
# Fix F: Safe file content retrieval with error detection
# ---------------------------------------------------------------------------

def _get_file_content_safe(store, owner: str, name: str, fpath: str, index=None) -> Tuple[str, Optional[str]]:
    """Get file content with error detection.
    
    Fix F: Returns (content, error) tuple:
    - (content, None) if file was read successfully (content may be empty string)
    - ("", error_message) if file could not be read

    ``index``: the loaded index, or the store opens its database to ask whether
    it holds the file, once for every file.
    """
    try:
        content = store.get_file_content(owner, name, fpath, *([index] if index is not None else []))
        if content is None:
            return "", f"File not found or not indexed: {fpath}"
        return content, None
    except Exception as e:
        return "", f"Error reading file {fpath}: {str(e)}"


# ---------------------------------------------------------------------------
# Rename
# ---------------------------------------------------------------------------

def _plan_rename(index, store, owner, name, sym, new_name, depth):
    """Generate rename edit plan."""
    sym_name = sym["name"]
    sym_file = sym["file"]

    # Collision check
    read = FileReader(index, store, owner, name)
    collision = _check_collision(index, new_name, sym_file, store, owner, name, depth, sym, read)
    left_out = named_in_left_out_files(index, (sym_name, new_name)) if new_name != sym_name else None
    if left_out and collision["safe"] is True:
        collision = {"safe": None, "conflicts": [], "unresolvable": left_out}

    # Find affected files (importers that reference the name)
    affected, unresolvable = _find_affected_files(index, store, owner, name, sym_file, sym_name, depth)

    only, unsure, unfollowed = _add_files_that_meet(index, read, sym, affected)
    unresolvable = unresolvable or unfollowed

    # Always include the definition file
    all_files = [sym_file] + [f for f in affected if f != sym_file]

    edits = []
    file_read_warnings = []
    for fpath in all_files:
        content, read_error = _get_file_content_safe(store, owner, name, fpath)
        if read_error:
            file_read_warnings.append({"file": fpath, "reason": "file_read_error", "error": read_error})
            continue
        if not content:
            continue
        lang = index.file_languages.get(fpath, "python")
        blocks = _generate_rename_blocks(content, sym_name, new_name, lang, only.get(fpath))
        if blocks:
            edits.append({"file": fpath, "blocks": blocks})

    # Only the old name in a file left out makes the list of edits short.
    unresolvable = unresolvable or (named_in_left_out_files(index, (sym_name,)) if left_out else None)
    warnings = unsure + _scan_non_code_files(store, owner, name, index, sym_name)
    if left_out:
        warnings.append(left_out)

    # Fix F: Combine all warnings
    all_warnings = warnings + file_read_warnings

    total_blocks = sum(len(e["blocks"]) for e in edits)
    result = {
        "type": "rename",
        "edits": edits,
        "warnings": all_warnings,
        "collision_check": collision,
        "summary": {"files": len(edits), "edit_blocks": total_blocks, "warnings": len(all_warnings)},
    }
    if unresolvable:
        result["affected_files_unresolvable"] = unresolvable

    # Token savings
    _record_savings(len(all_files), result)
    return result


def _add_files_that_meet(index, read, sym, affected: list) -> tuple[dict, list, Optional[dict]]:
    """Add to *affected* the files that use *sym* and that no importer walk found.

    A re-export chain is followed to its end whatever ``depth`` is: a file left
    out of the plan is a broken use with no word about it. Returns ``(only,
    warnings, unfollowed)``: for each file added, the places in it to edit; the
    uses that may be this symbol's and were left alone; and why the list of
    files may be short.
    """
    reach = _reach(index, sym, read)
    languages = getattr(index, "file_languages", None) or {}
    seen = {sym["file"], *affected}
    only: dict[str, dict[int, str]] = {}
    unsure: dict[str, int] = {f: line for f, line in reach.beside.items() if f not in seen}
    for fpath in reach.files:
        content = read(fpath)
        if fpath in seen or (content is not None and not _name_in_content(content, sym["name"])):
            continue
        if content is None:
            affected.append(fpath)  # the plan says it could not be read
            continue
        only[fpath], lines = uses_of(
            reach.how[fpath], content, languages.get(fpath, ""), sym["name"], sym.get("kind") in MEMBER_KINDS
        )
        if lines:
            unsure[fpath] = lines[0]
    warnings = []
    for uses in (_ruby_uses, _go_uses):
        places, maybe, warned = uses(index, sym, read, seen)
        only.update(places)
        unsure.update(maybe)
        warnings += warned
    affected.extend(f for f, places in only.items() if places and f not in affected)
    if unsure:
        warnings.insert(0, _places_warning(
            "uses_not_certain", unsure,
            f"{sym['name']!r} is written here and it may be this symbol or something else of the name, "
            "so these are not in the plan. Read each one.",
        ))
    return {f: places for f, places in only.items() if places}, warnings, reach.unfollowed


#: How many places a warning names; ``files_total`` counts every file.
_WARNED_FILES = 20


def _places_warning(reason: str, first_lines: dict[str, int], note: str) -> dict:
    return {
        "reason": reason,
        "places": [f"{f}:{line}" for f, line in sorted(first_lines.items())[:_WARNED_FILES]],
        "files_total": len(first_lines),
        "note": note + " One line of each file is given.",
    }


#: What a Ruby call without a receiver can name: a function, a method, an `attr_reader`.
_RUBY_CALLED_KINDS = (MEMBER_KINDS - {"field"}) | {"function"}


def _ruby(index, sym, read) -> RubyReach:
    """Where the method is met with no receiver; nowhere for what is not a Ruby method."""
    language = sym.get("language") or (getattr(index, "file_languages", None) or {}).get(sym.get("file"))
    if language != "ruby" or sym.get("kind") not in _RUBY_CALLED_KINDS:
        return NOWHERE
    return ruby_reach(index, sym, read)


def _overridden(name: str) -> str:
    return (
        f"A class below defines {name!r} itself and keeps that name, so it no longer overrides this "
        "method, and a `super` in it finds nothing. Rename it too, or read it first."
    )


def _ruby_uses(index, sym, read, seen) -> tuple[dict, dict, list]:
    """Ruby: the calls with no receiver, or on `self`, in the files no `require` leads to.

    ``(places to edit, first unsure line, warnings)``.
    """
    from ._name_nodes import BARE, occurrences  # noqa: PLC0415

    reach, name = _ruby(index, sym, read), sym["name"]
    places: dict[str, dict[int, str]] = {}
    unsure: dict[str, int] = {}
    # A top-level method is every object's; a file with its own is not asked.
    own = {s.get("file") for s in index.symbols if s.get("name") == name} if not sym.get("parent") else set()
    for fpath in sorted((set(reach.maybe) | reach.loose) - set(seen) - own):
        content = read(fpath) or ""
        if name not in content:
            continue
        sure, maybe = reach.sure.get(fpath, {}), reach.maybe.get(fpath, [])
        for occ in occurrences(content, "ruby", name, sources=True):
            if occ.defines:
                continue
            if occ.unbound or (occ.certain and occ.ruby is None and occ.kind == BARE and occ.owner is None):
                # Called before the local it shares a name with, or named by a
                # symbol (`before_action :helper`).
                if inside(occ.line, maybe):
                    unsure.setdefault(fpath, occ.line)
                continue
            if not (occ.ruby == "call" or occ.on_self or not occ.certain):
                continue
            if occ.certain and not occ.maybe_key and occ.origin != "super" and inside(occ.line, sure.get(occ.side or "", [])):
                places.setdefault(fpath, {})[occ.at] = ""
            elif fpath in reach.loose or inside(occ.line, maybe):
                unsure.setdefault(fpath, occ.line)
    warnings = []
    if reach.overriding:
        first: dict[str, int] = {}
        for s in reach.overriding:
            first.setdefault(s["file"], s.get("line") or 0)
        warnings.append(_places_warning(
            "overridden_method", first, _overridden(name),
        ))
    return places, unsure, warnings


def _go_uses(index, sym, read, seen) -> tuple[dict, dict, list]:
    """Go: the other files of the package that use the name.

    ``(places to edit, first unsure line, warnings)``. They import nothing, so
    no importer walk finds them. Only what syntax says is this symbol is
    edited: `cfg.Order` is not the function `Order`, and `T{Order: 1}` names a
    field when `T` is a struct. `init` is each file's own. A method, and a type
    written as a member (`d.Base`, where `Base` is embedded), hang on what the
    object is, which is not read.
    """
    from ._name_nodes import BARE, MEMBER, occurrences  # noqa: PLC0415

    places: dict[str, dict[int, str]] = {}
    unsure: dict[str, int] = {}
    methods: dict[str, int] = {}
    if sym["name"] == "init":
        return places, unsure, []
    member = sym.get("kind") in MEMBER_KINDS
    is_type = sym.get("kind") in ("type", "class")
    for fpath in go_package_files(index, sym["file"], read):
        for occ in occurrences(read(fpath) or "", "go", sym["name"]):
            if member:
                if occ.kind == MEMBER or occ.maybe_key:
                    methods.setdefault(fpath, occ.line)
            elif occ.kind == BARE and occ.certain and not occ.maybe_key:
                places.setdefault(fpath, {})[occ.at] = ""
            elif occ.kind == BARE or is_type:
                unsure.setdefault(fpath, occ.line)
    for fpath in () if member else go_dot_importers(index, sym["file"], read):
        for occ in occurrences(read(fpath) or "", "go", sym["name"]):
            if occ.kind == BARE:
                unsure.setdefault(fpath, occ.line)
    warnings = [_places_warning(
        "method_uses_not_followed", methods,
        f"Other files of this Go package use a member called {sym['name']!r}. Which type each one "
        "is called on was not read, so they are not in the plan. Check them.",
    )] if methods else []
    return places, unsure, warnings


def _generate_rename_blocks(content, old_name, new_name, language, only=None):
    """Generate {old_text, new_text, category} blocks for all matches in a file.

    ``only``: the places to edit, as character offsets, each with the text to
    put in front of the new name, and nothing else on their lines; every match
    on every line when None.
    """
    lines = content.splitlines()
    pattern = re.compile(word_pattern(old_name))
    blocks = []
    here = _by_line(content, only) if only is not None else None
    count = _count_symbol_occurrences(content, old_name)

    for i, line in enumerate(lines):
        if not pattern.search(line) or (here is not None and i not in here):
            continue
        category = _classify_line(line, old_name, language)
        if here is not None:
            new_line = _replaced_at(line, here[i], old_name, new_name)
            category = "usage" if category == "string" else category
        elif category == "string":
            continue  # strings go to warnings, not edits
        else:
            new_line = _apply_word_replacement(line, old_name, new_name)
        old_text = line.rstrip()
        new_text = new_line.rstrip()

        # Fix C: Use smart unique context that tracks symbol occurrences
        old_text, new_text = _ensure_unique_context_smart(
            content, lines, i, old_text, new_text, old_name, new_name, new_line, count
        )

        blocks.append({"old_text": old_text, "new_text": new_text, "category": category})

    return blocks


def _by_line(content: str, places: dict[int, str]) -> dict[int, list[tuple[int, str]]]:
    """``{index in splitlines(): [(offset in the line, text in front)]}`` of offsets in *content*."""
    starts = [0]
    for line in content.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    out: dict[int, list[tuple[int, str]]] = {}
    for at in sorted(places):
        i = bisect_right(starts, at) - 1
        out.setdefault(i, []).append((at - starts[i], places[at]))
    return out


def _replaced_at(line: str, places: list[tuple[int, str]], old_name: str, new_name: str) -> str:
    out, done = [], 0
    for at, front in places:
        out += [line[done:at], front, new_name]
        done = at + len(old_name)
    return "".join([*out, line[done:]])


def _not_live(result: dict, live_tree: dict) -> None:
    """A rename plan over a tree the index could not be shown to match.

    The collision check found nothing in files it may not hold as they are,
    and the edit list can miss a file added since: ``safe`` is never True
    then, and a warning names the reason.
    """
    reason = live_tree.get("reason", "unknown")
    note = (
        f"The source tree could not be shown to match the index ({reason}), so a "
        "name or a use added since it was built is invisible here: re-index and plan again."
    )
    _not_certified(
        result, {"reason": "live_tree_not_current", "live_tree": dict(live_tree), "note": note}
    )


def _not_certified(result: dict, why: dict) -> None:
    """``safe`` is never True on this plan, and a warning carries ``why``."""
    check = result.get("collision_check")
    # Order: a collision (False) stands; the live tree outranks the graph's
    # unresolvable and name_in_use, as in check_rename_safe.
    if isinstance(check, dict) and check.get("safe") is not False:
        check["safe"] = None
        check["unresolvable"] = dict(why)
    result.setdefault("warnings", []).append(dict(why))
    summary = result.get("summary")
    if isinstance(summary, dict):
        summary["warnings"] = len(result["warnings"])


#: Languages where a function and a variable share one namespace, so a binding
#: the index does not hold as a symbol can collide with a renamed function.
#: Java, Kotlin, Groovy, C#, Scala and PHP keep the collision-only answer.
NAME_IN_USE_LANGUAGES = frozenset({"python", "javascript", "typescript", "tsx", "ruby", "go", "rust"})


def name_in_use(
    index, store, owner: str, name: str, files, new_name: str, sym: dict, read: Optional[FileReader] = None
) -> Optional[dict]:
    """The first place ``new_name`` could collide though no indexed symbol carries it.

    ⚠⚠ The collision checks compare ``new_name`` with indexed SYMBOLS, and a
    module variable (``compute = 7``), a local or an import alias is not one,
    so ``helper`` -> ``compute`` answered ``safe: true`` with ``compute``
    bound in the importer. A text match alone is far too broad, so each one is
    read from its syntax node (``_name_nodes``): a comment, a string, a keyword
    argument, an object key and a member of something else are not uses of the
    bare name. What cannot be read counts.

    A function, in the defining file and its importers, meets the name where

    - no indexed symbol's span holds it (module level, or a symbol the index
      has no span for, or a file it has no symbols for); or
    - the innermost symbol around it also uses the old name BARE, so the new
      name would shadow it or be shadowed. ``mod.helper()`` cannot be
      shadowed. The target's own name in its definition is not a use; a
      recursive call is; or
    - (Python) any function there means the module-level or built-in name by
      it: ``len(xs)`` in a function that never names ``helper`` calls the
      renamed function once ``helper`` is called ``len``, and ``global state``
      overwrites it. A file that never binds the old name bare
      (``import util``, ``import helper as h``) is not asked this, nor about
      its module level.

    A method, property or field meets it only as a member of its own class
    (``self``, ``this``, the class's name, Go's receiver, Ruby's ``@name``) or
    as a name bound directly in the class body, in the defining file. A Ruby
    method is also met bare: `helper` with no receiver is a call, so a local or
    a parameter called ``new_name`` beside it is what the renamed call would
    read, and a bare ``new_name`` that no local explains is a call the renamed
    method would answer. That is asked of every class that has the method by
    inheritance or by a mixed-in module, in whichever file it is.

    A Go name is also met by an import: `import "sort"` binds `sort` in its
    file, and Go refuses a package-level `sort` in any file of the package.
    ``{"reason": "name_in_use", "file", "line", "text", "note"}`` or None.
    """
    from ._name_nodes import BARE, Occurrence, go_dot_import, go_package_use, occurrences, star_import  # noqa: PLC0415

    unparsed = _named_in_unparsed(index, store, owner, name, files, new_name)
    if unparsed is not None:
        return unparsed
    languages = getattr(index, "file_languages", None) or {}
    language = sym.get("language") or languages.get(sym.get("file"))
    if text_blockers() and (language in NAME_IN_USE_LANGUAGES or _unparsed(index).intersection(files)):
        return {"reason": "no_stored_text", "note": NO_STORED_TEXT[0].upper() + NO_STORED_TEXT[1:] + "."}
    if language not in NAME_IN_USE_LANGUAGES:
        return None
    member = sym.get("kind") in MEMBER_KINDS
    by_file: dict[str, list] = {}
    for s in index.symbols:
        if s.get("file") in files:
            by_file.setdefault(s["file"], []).append(s)
    read = read or FileReader(index, store, owner, name)
    twin = _member_of_the_new_name(index, sym, new_name, read)
    if twin is not None:
        return _in_use(new_name, twin["file"], twin.get("line") or 1, read(twin["file"]) or "", True)
    ruby = _ruby(index, sym, read)
    elsewhere = set(ruby.maybe) | ruby.loose
    for s in index.symbols:
        if s.get("file") in elsewhere and s["file"] not in files:
            by_file.setdefault(s["file"], []).append(s)
    for fpath in sorted(set(files) | elsewhere):
        if member and fpath != sym.get("file") and fpath not in elsewhere:
            continue
        content = read(fpath)
        if not content:
            continue
        lang = language if fpath == sym.get("file") else languages.get(fpath, "")
        found = occurrences(content, lang, new_name)
        if lang == "go" and not member:
            line = go_package_use(content, new_name)
            if line is None and new_name[:1].isupper():
                line = go_dot_import(content)
            if line is not None:
                found.append(Occurrence(line, BARE, certain=False))
        if not found:
            continue
        symbols = by_file.get(fpath, [])
        if member or fpath not in files:
            here = fpath == sym.get("file")
            hit = _member_hit(found, index, sym) if here else None
            if hit is None and lang == "ruby":
                old = occurrences(content, lang, sym.get("name") or "")
                uses = _uses_of_old_name(old, sym, fpath)
                spans = [sp for sp in map(_line_span, symbols) if sp]
                hit = _ruby_hit(found, spans, uses, ruby.maybe.get(fpath, []), content)
                if hit is None and fpath in ruby.loose and any(
                    (occ.ruby == "call" and not occ.defines) or occ.on_self or not occ.certain for occ in old
                ):
                    hit = _ruby_hit(found, spans, uses, [(1, 1 << 60)], content)
        else:
            old = occurrences(content, lang, sym.get("name") or "")
            hit = _bare_hit(
                found,
                [sp for sp in map(_line_span, symbols) if sp],
                _uses_of_old_name(old, sym, fpath),
                bound=(
                    lang != "python" or fpath == sym.get("file") or star_import(content)
                    or any(occ.binds_module or not occ.certain for occ in old)
                ),
            )
        if hit is None:
            continue
        return _in_use(new_name, fpath, hit.line, content, bool(symbols))
    if language == "go" and not member:
        for fpath in go_dot_importers(index, sym["file"], read):
            content = read(fpath) or ""
            if any(occ.kind == BARE for occ in occurrences(content, "go", sym.get("name") or "")):
                hit = next((occ for occ in occurrences(content, "go", new_name) if occ.kind == BARE), None)
                if hit is not None:
                    return _in_use(new_name, fpath, hit.line, content, True)
    if ruby.overriding:
        first = ruby.overriding[0]
        return {
            "reason": "overridden_method", "file": first["file"], "line": first.get("line") or 1,
            "note": _overridden(sym.get("name") or ""),
        }
    return None


def _in_use(new_name: str, fpath: str, line: int, content: str, has_symbols: bool) -> dict:
    note = (
        f"{new_name!r} is already a name in {fpath} (line {line}) where the renamed "
        "symbol would meet it, though no indexed symbol of the files checked is called that: a "
        "variable, a parameter, an import alias, an attribute, or a method of a related class. "
        "Read that line first."
    )
    if not has_symbols:
        note += f" The index holds no symbols for {fpath}, so every use of the name there counts."
    return {
        "reason": "name_in_use",
        "file": fpath,
        "line": line,
        "text": "".join(content.split("\n")[line - 1: line]).strip()[:200],
        "note": note,
    }


def _member_of_the_new_name(index, sym: dict, new_name: str, read) -> Optional[dict]:
    """A member called *new_name* in another file that the renamed member would clash with.

    Ruby: of a class that has the method, of what such a class takes methods
    from (the renamed one would answer in its place), or of one below (it would
    answer in place of the renamed one). Go: of the same type.
    """
    if sym.get("kind") not in MEMBER_KINDS:
        return None
    named = [
        s for s in index.symbols
        if s.get("name") == new_name and s.get("kind") in MEMBER_KINDS and s["file"] != sym["file"]
    ]
    if not named:
        return None
    if sym["file"].endswith(".go"):
        owner = _go_owner(sym)
        package = set(go_package_files(index, sym["file"], read))
        return next((s for s in named if owner and s["file"] in package and _go_owner(s) == owner), None)
    family = _ruby(index, sym, read).family
    for s in named if family else ():
        parent = index.get_symbol(s["parent"]) if s.get("parent") else None
        if parent is not None and full_name(parent) in family and _same_side(s, sym, read):
            return s
    return None


def _go_owner(symbol: dict) -> str:
    """The type a Go member belongs to; a method in a file without its type has it in the signature only."""
    m = re.match(r"func\s*\(\s*(?:\w+\s+)?\*?\s*(\w+)", symbol.get("signature") or "")
    return m.group(1) if m else (symbol.get("qualified_name") or "").rpartition(".")[0]


def _same_side(a: dict, b: dict, read) -> bool:
    """Ruby: can both be methods of the class itself, or both of its objects?"""
    a_own, b_own = ((s.get("signature") or "").startswith("def self.") for s in (a, b))
    if a_own == b_own:
        return True
    other = b if a_own else a
    return re.search(r"\bclass[ \t]*<<", read(other["file"]) or "") is not None


def _unparsed(index) -> set[str]:
    """The files whose last parse failed."""
    from .index_folder import PARSE_FAILED_FILES_KEY  # noqa: PLC0415

    return set((getattr(index, "coverage", None) or {}).get(PARSE_FAILED_FILES_KEY) or ())


def _named_in_unparsed(index, store, owner: str, name: str, files, new_name: str) -> Optional[dict]:
    """The new name in the text of a file whose last parse failed.

    The index holds no symbols for one, so a function already called that was
    no conflict in the languages answered by symbols alone.
    """
    word = re.compile(word_pattern(new_name))
    for fpath in sorted(_unparsed(index).intersection(files)):
        content, err = _get_file_content_safe(store, owner, name, fpath)
        for n, line in enumerate(content.split("\n"), 1):
            if err or word.search(line):
                return {
                    "reason": "name_in_use",
                    "file": fpath,
                    "line": n,
                    "text": line.strip()[:200],
                    "note": (
                        f"{fpath} could not be parsed, so the index holds no symbols for it, and "
                        f"{new_name!r} may be defined there. Read that file first."
                    ),
                }
    return None


def _line_span(symbol: dict) -> Optional[tuple[int, int]]:
    try:
        lo = int(symbol.get("line") or 0)
        hi = int(symbol.get("end_line") or lo)
    except (TypeError, ValueError):
        return None
    return (lo, max(lo, hi)) if lo > 0 else None


def _uses_of_old_name(found: list, sym: dict, fpath: str) -> list[int]:
    """The lines that use the old name bare, the target's own definition of it left out."""
    from ._name_nodes import BARE  # noqa: PLC0415

    bare = [occ for occ in found if occ.kind == BARE]
    span = _line_span(sym) if fpath == sym.get("file") else None
    if span:
        own = next((occ for occ in bare if occ.defines and span[0] <= occ.line <= span[1]), None)
        if own is not None:
            bare.remove(own)
    return [occ.line for occ in bare]


def _bare_hit(found: list, spans: list, uses: list[int], bound: bool = True):
    """The first use of the new name that a renamed function would meet.

    ``bound``: the file holds the old name bare at module level, so the new
    name lands there too. False only where that is known not to be so.
    """
    from ._name_nodes import BARE  # noqa: PLC0415

    bare = [occ for occ in found if occ.kind == BARE]
    around = _innermost(spans, {occ.line for occ in bare}, sorted(uses))
    for occ in bare:
        shares = around.get(occ.line)
        if not occ.certain or (bound and (shares is None or occ.module_name)):
            return occ
        if shares:
            return occ
    return None


def _innermost(spans: list, lines: set[int], uses: list[int]) -> dict[int, bool]:
    """For each of *lines* that is in a span: is one of *uses* in the innermost?

    Two symbols on one line are equally innermost: either one counts.
    """
    out: dict[int, bool] = {}
    # The narrowest on top; of two as wide, one that holds a use.
    ordered = sorted({(lo, hi, bisect_left(uses, lo) == bisect_right(uses, hi)) for lo, hi in spans})
    open_: list[tuple[int, bool, int]] = []
    at = 0
    for line in sorted(lines):
        while at < len(ordered) and ordered[at][0] <= line:
            lo, hi, empty = ordered[at]
            heappush(open_, (hi - lo, empty, hi))
            at += 1
        while open_ and open_[0][2] < line:
            heappop(open_)
        if open_:
            out[line] = not open_[0][1]
    return out


#: What defines a method from the name it is given.
_RUBY_DEFINERS = re.compile(
    r"\b(?:define_method|define_singleton_method|alias|alias_method|attr_\w+|attribute|delegate\w*"
    r"|def_\w*delegator\w*|class_attribute|has_one|has_many|belongs_to|scope|enum)\b"
)


def _ruby_hit(found: list, spans: list, uses: list[int], owners: list, content: str):
    """The first use of the new name that a renamed Ruby method would meet.

    ``owners``: the lines of the classes that have the method.
    """
    found = [occ for occ in found if inside(occ.line, owners)]
    lines = content.split("\n") if found else []
    for occ in found:
        if occ.ruby == "call" or occ.on_self:
            return occ
        if occ.ruby is None and occ.kind == "bare" and _RUBY_DEFINERS.search(lines[occ.line - 1]):
            return occ
    uses = [line for line in uses if inside(line, owners)]
    covered = merged(spans)
    held = [occ for occ in found if occ.ruby == "local"]
    # A script, or a block of a spec: one run of code no symbol covers.
    if not all(inside(line, covered) for line in uses):
        for occ in held:
            if not inside(occ.line, covered):
                return occ
    return _bare_hit(held, spans, uses, bound=False)


def _member_hit(found: list, index, sym: dict):
    """The first use of the new name that a renamed member would meet."""
    from ._name_nodes import MEMBER, UNNAMED  # noqa: PLC0415

    parent = index.get_symbol(sym.get("parent")) if sym.get("parent") else None
    cls = parent.get("name") if parent else None
    span = _line_span(parent) if parent else None
    for occ in found:
        if not occ.certain:
            if span is None or span[0] <= occ.line <= span[1]:
                return occ
        elif occ.kind == MEMBER:
            if cls is None or occ.owner in (cls, UNNAMED):
                return occ
        elif occ.class_body is not None and (cls is None or occ.class_body in (cls, UNNAMED)):
            return occ
    return None


def _check_collision(index, new_name, sym_file, store, owner, name, depth, sym=None, read=None):
    """Check if new_name collides with existing symbols in affected files.

    ``safe`` is tri-state: ``None`` when nothing collided in the files checked
    but the importer graph could not reach ``sym_file``, so the files that use
    it were never checked (#879). ``True`` from an unreachable walk was a
    claim about files nobody looked at."""
    importer_files, unresolvable = importers_with_verdict(index, sym_file, depth)
    files_to_check = {sym_file} | set(importer_files)
    further: frozenset = frozenset()
    if sym is not None:
        read = read or FileReader(index, store, owner, name)
        met, unfollowed = files_that_meet(index, read, sym)
        further = met - files_to_check
        files_to_check |= further
        unresolvable = unresolvable or unfollowed

    conflicts = []
    for s in index.symbols:
        if s.get("file") in files_to_check and s.get("name", "").lower() == new_name.lower():
            if sym and read and s["file"] in further and not takes_the_name(s, new_name, sym, read):
                continue
            conflicts.append({"file": s["file"], "symbol_id": s["id"], "kind": s.get("kind")})

    if conflicts:
        return {"safe": False, "conflicts": conflicts}
    if unresolvable:
        return {"safe": None, "conflicts": [], "unresolvable": unresolvable}
    in_use = (
        name_in_use(index, store, owner, name, files_to_check, new_name, sym, read)
        if sym is not None else None
    )
    if in_use:
        return {"safe": None, "conflicts": [], "unresolvable": in_use}
    return {"safe": True, "conflicts": []}


# ---------------------------------------------------------------------------
# Move
# ---------------------------------------------------------------------------

def _merge_renamed_records(imports):
    """(L-373 review 3) One record per specifier for the records that carry renames.

    `_extract_symbol_with_deps` narrows a record with `aliases` to the
    bindings ONE body calls, so an extract of two symbols can return two
    narrowed copies of one import (`base as x` for one, `base as y` for the
    other). Deduplicating them by `(specifier, names)` kept the first and
    left the second symbol's call unbound. Their plain names and aliases are
    unioned here, in the shape `_bound_names` writes. A body that calls only
    the plain name gets a narrowed copy with NO aliases, so every record of a
    specifier that has a renamed record anywhere is merged; records of other
    specifiers pass through unchanged.
    """
    # A record with no `names` (a Rust full-path `use a::b as c;`) is written
    # from `rename`, never as a list, so it is never merged.
    renamed_specs = {imp["specifier"] for imp in imports if imp.get("aliases") and imp.get("names")}
    merged: dict[str, dict] = {}
    out: list = []
    for imp in imports:
        aliases = imp.get("aliases") or {}
        if imp["specifier"] not in renamed_specs or not imp.get("names"):
            out.append(imp)
            continue
        names = imp.get("names", [])
        renamed = list(aliases.values())
        plain = [n for n in dict.fromkeys(names) if names.count(n) > renamed.count(n)]
        spec = imp["specifier"]
        if spec not in merged:
            merged[spec] = {**imp, "names": [], "aliases": {}, "_plain": []}
            out.append(merged[spec])
        rec = merged[spec]
        rec["_plain"].extend(n for n in plain if n not in rec["_plain"])
        rec["aliases"].update(aliases)
    for rec in merged.values():
        plain = rec.pop("_plain")
        rec["names"] = [*plain, *rec["aliases"].values()]
    return out


def _extract_symbol_with_deps(store, owner, name, index, sym):
    """Get symbol source + determine which imports from its file it needs."""
    content, read_error = _get_file_content_safe(store, owner, name, sym["file"])
    if read_error:
        logger.warning(f"Could not read symbol source file: {read_error}")
        return "", []

    lines = content.splitlines()
    if sym["file"].endswith(".py"):
        sym = _py_decorated_sym(content, sym)
    body = _symbol_body(lines, sym)

    languages = getattr(index, "file_languages", None) or {}
    if languages.get(sym["file"]) == "python" or sym["file"].endswith(".py"):
        # (row 52) Read from the file's own statements, never the index.
        from_source = _python_needed_imports(content, body)
        if from_source is not None:
            return body, from_source

    # Find which imports from the file are used by the symbol
    # (L-383 review) Only the imports the file WROTE. An edge derived at
    # index time (`declared_by`, a Go module or Rust crate edge, #1376) is
    # no line of the file; matched by name, a JVM one was written out as
    # `import shop.util` beside the file's own `import shop.helper`.
    file_imports = written_imports(index.imports.get(sym["file"], []))
    needed_imports = []
    dead_wildcard = wildcard_edge_filter(index)
    languages = getattr(index, "file_languages", None) or {}
    # (L-380) `from m import *` is stored as `import m` is, so the file
    # says which Python modules are star-imported.
    py_star: frozenset[str] = frozenset()
    if languages.get(sym["file"]) == "python" or sym["file"].endswith(".py"):
        py_star = python_star_modules(content)
    # (L-379) The stored record has no `static` flag, so the source line says
    # which Java imports are `import static`, read with the extractor's regexes.
    static_named: frozenset[str] = frozenset()
    static_wild: frozenset[str] = frozenset()
    if languages.get(sym["file"]) == "java" or sym["file"].endswith(".java"):
        static_named, static_wild = java_static_imports(content)
    is_python = languages.get(sym["file"]) == "python" or sym["file"].endswith(".py")
    for imp in file_imports:
        if dead_wildcard(imp, sym["file"]):
            continue
        if imp.get(RUST_MOD_DECL_KEY):
            # (L-472) `mod x;` declares a module of this file's crate; it is
            # no `use` a moved body needs, and written as one it is wrong.
            continue
        if is_python and imp.get("names") and not _py_spec_written(content, imp.get("specifier", "")):
            # (row 52) A submodule candidate edge, never a line of the file.
            continue
        specifier = imp.get("specifier", "")
        imp_names = imp.get("names", [])
        if specifier in py_star:
            # (L-380) A star brings in names it does not list, so the body
            # cannot be checked against it: it moves with the body, as a
            # Rust glob does (L-368). The file's other lines from the same
            # module merged into this ONE record, in either order: a listed
            # name or a rename moves when the body calls it (the L-373
            # narrowing), and `import m` when the body uses `m.x`.
            needed_imports.append({"specifier": specifier, "names": [], "star": True})
            aliases = imp.get("aliases") or {}
            plain = [n for n in dict.fromkeys(imp_names) if re.search(word_pattern(n), body)]
            kept = {loc: name for loc, name in aliases.items() if re.search(word_pattern(loc), body)}
            if plain or kept:
                needed_imports.append({**imp, "names": [*plain, *kept.values()], "aliases": kept})
            # Only when the file has that `import m` line: a parameter named
            # `m`, or `m` in a string, is no reason to write one, and a
            # relative module has no `import .m` form at all.
            if _check_qualified_import_used(body, specifier) and re.search(
                r"^[ \t]*import[ \t]+" + re.escape(specifier) + word_right(specifier), content, re.MULTILINE
            ):
                needed_imports.append({"specifier": specifier, "names": []})
            continue
        if specifier in static_wild and not imp_names:
            # (L-379) `import static a.b.C.*` brings in members it does not
            # name, so the body cannot be checked against it: it moves with
            # the body, as a Rust glob does (L-368).
            needed_imports.append({**imp, "static": True})
            continue
        if "::" in specifier and (imp.get("glob") or imp.get("rename") == "_"):
            # (L-368) `use a::b::*` brings in items it does not name, and
            # `use a::Trait as _` binds no name at all: the body cannot be
            # checked against either, so the use moves with it. An unused
            # `use` is a warning; a missing one does not compile.
            needed_imports.append(imp)
            continue
        # Fix B: Check if any imported name appears in the symbol body.
        # (L-373) An `as` name is what the body calls (`round as rnd` binds
        # `rnd`), so each alias's local name is checked too; `aliases` maps
        # local name -> imported name in every extractor that records it.
        if imp_names:
            aliases = imp.get("aliases") or {}
            if aliases:
                # (L-373 review) `from h import a` and `from h import a as b`
                # merge into ONE record with the same shape as a lone
                # `a as b`, so the record cannot say whether `a` is bound
                # plain. The body can: keep the plain name only if the body
                # calls it, and each alias only if the body calls its local
                # name. `names` gets one entry per kept binding, the shape
                # `_bound_names` writes.
                plain = [n for n in dict.fromkeys(imp_names) if re.search(word_pattern(n), body)]
                kept = {loc: imp_ for loc, imp_ in aliases.items() if re.search(word_pattern(loc), body)}
                if plain or kept:
                    needed_imports.append(
                        {**imp, "names": [*plain, *kept.values()], "aliases": kept}
                    )
                continue
            for n in imp_names:
                if re.search(word_pattern(n), body):
                    needed_imports.append(imp)
                    break
        elif specifier and "::" in specifier:
            # (L-368) `use a::b::f;` binds `f`, or its `as` name: the body
            # calls that, never the `::` path it was imported by.
            bound = imp.get("rename") or specifier_stem(specifier)
            if bound and re.search(word_pattern(bound), body):
                needed_imports.append(imp)
        elif specifier:
            # Fix B: Check ALL parts of qualified imports (os.path -> check os AND path)
            if _check_qualified_import_used(body, specifier):
                needed_imports.append(imp)

    if static_named:
        # (L-379) Mark a kept `import static a.b.C.m;` on a COPY, so the
        # writer keeps `static` and the stored index is never changed.
        needed_imports = [
            {**imp, "static": True} if imp.get("specifier") in static_named and not imp.get("static") else imp
            for imp in needed_imports
        ]
    return body, needed_imports


def _plan_move(index, store, owner, name, sym, new_file, depth):
    """Generate move edit plan."""
    sym_name = sym["name"]
    sym_file = sym["file"]
    lang = index.file_languages.get(sym_file, "python")

    # Check if destination already has a symbol with this name (collision)
    dest_collision = None
    for s in index.symbols:
        if s.get("file") == new_file and s.get("name", "").lower() == sym_name.lower():
            dest_collision = {"file": new_file, "symbol_id": s["id"], "kind": s.get("kind")}
            break

    # Get symbol source + its import dependencies
    body, needed_imports = _extract_symbol_with_deps(store, owner, name, index, sym)

    # Bug 1: Check same-file dependencies (symbols in source file that reference this symbol)
    dep_warnings = _find_inter_symbol_deps(index, store, owner, name, [sym], sym_file)

    # Source removal block
    content, read_error = _get_file_content_safe(store, owner, name, sym_file)
    if read_error:
        return {"error": f"Could not read source file: {read_error}"}
    lines = content.splitlines()
    line_sep = _detect_line_sep(content)
    span = _py_decorated_sym(content, sym) if lang == "python" else sym
    start = span.get("line", 1) - 1
    end = span.get("end_line", start + 1)
    # LE-2: Use content's line separator instead of hardcoded "\n"
    old_text = line_sep.join(lines[start:end])

    source_removal = {
        "file": sym_file,
        "old_text": old_text,
        "new_text": "",
        "note": f"Remove {sym_name} from source file",
    }

    # Destination content
    needed_import_lines = [_format_import_line(imp, lang) for imp in needed_imports]
    destination = {
        "file": new_file,
        "symbol_source": body,
        "needed_imports": needed_import_lines,
    }

    # Bug 1: Add import of moved symbol back to source file (for same-file internal references)
    # Bug 5: Only add import if staying symbols actually reference the moved symbol
    new_module = PurePosixPath(new_file).with_suffix("").as_posix()
    
    # Check if any staying symbol references the moved symbol
    needs_source_import = any(
        w.get("direction") == "staying_calls_extracted" 
        for w in dep_warnings
    )
    
    if lang in ("typescript", "javascript"):
        add_import_line = f"import {{ {sym_name} }} from '{new_module}';"
    elif lang == "rust":
        add_import_line = "use " + new_module.replace("/", "::") + ";"
    elif lang == "go":
        add_import_line = f'import "{new_module}"'
    elif lang == "python":
        add_import_line = f"from {_file_to_module(new_file, index.source_files)} import {sym_name}"
    else:
        add_import_line = f"from {new_module.replace('/', '.')} import {sym_name}"

    # Import rewrites for all importers
    affected, unresolvable = _find_affected_files(index, store, owner, name, sym_file, sym_name, depth)
    if lang == "python":
        affected = sorted(set(affected) | set(_py_scan_importers(index, store, owner, name, sym_file, [sym_name], affected)))
    import_rewrites, rewrite_warnings = _generate_import_rewrites(
        index, store, owner, name, affected, sym_name, sym_file, new_file, lang
    )

    result = {
        "type": "move",
        "source_removal": source_removal,
        "destination": destination,
        "import_rewrites": import_rewrites,
        "collision_check": {"safe": dest_collision is None, "conflict": dest_collision},
        "summary": {"importers_rewritten": len(import_rewrites)},
    }
    if unresolvable:
        result["affected_files_unresolvable"] = unresolvable
    
    # Bug 5: Only include add_import if staying symbols reference the moved symbol
    if needs_source_import:
        result["add_import"] = {"file": sym_file, "import_line": add_import_line}
    
    # Include warnings for failed rewrites and same-file dependencies
    if rewrite_warnings:
        result["warnings"] = rewrite_warnings
    if dep_warnings:
        result["dep_warnings"] = dep_warnings

    # Token savings
    _record_savings(len(affected) + 1, result)
    return result


def _generate_import_rewrites(index, store, owner, name, affected_files, sym_name, old_file, new_file, language):
    """Generate import rewrite blocks for each affected file.
    
    Returns list of rewrites and collects warnings for unrewritable imports.
    """
    if language == "python":
        return _python_move_rewrites(index, store, owner, name, affected_files, sym_name, old_file, new_file)
    rewrites = []
    warnings = []
    old_module = _file_to_module(old_file)
    new_module = _file_to_module(new_file)

    for fpath in affected_files:
        content, read_error = _get_file_content_safe(store, owner, name, fpath)
        if read_error:
            warnings.append({"file": fpath, "reason": "file_read_error", "error": read_error})
            continue
        if not content:
            continue

        for i, line in enumerate(content.splitlines()):
            if not (_IMPORT_PATTERNS.get(language, _DEFAULT_IMPORT_PATTERN)).match(line.strip()):
                continue
            if not re.search(word_pattern(sym_name), line):
                continue

            # Handle multi-import lines: "from X import a, b" when only "a" moves
            if language == "python" and "," in line and sym_name in line:
                new_line = _split_python_import(line, sym_name, old_module, new_module)
                if new_line != line:
                    rewrites.append({"file": fpath, "old_text": line.rstrip(), "new_text": new_line.rstrip()})
            else:
                # Fix A: Handle tuple return with warning
                new_line, rewrite_warning = _compute_new_import(line, old_file, new_file, sym_name, language)
                if new_line != line:
                    rewrites.append({"file": fpath, "old_text": line.rstrip(), "new_text": new_line.rstrip()})
                elif rewrite_warning:
                    warnings.append({"file": fpath, "line": i + 1, "reason": "import_rewrite_failed", "warning": rewrite_warning})

    return rewrites, warnings


def _split_python_import(line, moving_name, old_module, new_module):
    """Handle 'from X import a, b' when only one name is moving.
    
    Bug 4: Handle aliased imports like 'from X import User as U, Admin'
    where 'User as U' should match 'User' (strip alias when comparing).
    """
    match = re.match(r"^(\s*)(from\s+\S+\s+import\s+)(.+)$", line)
    if not match:
        return line
    indent, from_keyword, names_str = match.group(1), match.group(2), match.group(3)
    prefix = indent + from_keyword
    names = [n.strip() for n in names_str.split(",")]

    # Bug 4: Strip alias part when matching (e.g., "User as U" -> "User")
    def get_base_name(name: str) -> str:
        # Split on " as " and take first part
        if " as " in name:
            return name.split(" as ")[0].strip()
        return name

    # Find the moving import (may have alias)
    moving_import = None
    remaining = []
    for n in names:
        base_name = get_base_name(n)
        if base_name == moving_name:
            moving_import = n  # Keep original form (with alias if present)
        else:
            remaining.append(n)

    if moving_import and remaining:
        # Keep remaining imports + add new import on next line
        kept = prefix + ", ".join(remaining)
        # B-3: Use moving_import to preserve alias (e.g., "User as U")
        added = f"{indent}from {new_module} import {moving_import}"
        return kept + "\n" + added
    elif moving_import:
        # All names moved — just rewrite the module
        # B-3: Use moving_import to preserve alias (e.g., "User as U")
        return f"{indent}from {new_module} import {moving_import}"
    else:
        # Moving name not found in import - return unchanged
        return line


# ---------------------------------------------------------------------------
# Extract
# ---------------------------------------------------------------------------

def _plan_extract(index, store, owner, name, syms, new_file, depth):
    """Generate extract edit plan for one or more symbols."""
    # All symbols must come from the same file
    files = {s["file"] for s in syms}
    if len(files) > 1:
        return {"error": "All symbols must be from the same file for extract"}
    source_file = syms[0]["file"]
    lang = index.file_languages.get(source_file, "python")

    # Check if destination already has a symbol with same name (collision)
    dest_collision = None
    for sym in syms:
        sym_name = sym["name"]
        for s in index.symbols:
            if s.get("file") == new_file and s.get("name", "").lower() == sym_name.lower():
                dest_collision = {"file": new_file, "symbol_id": s["id"], "kind": s.get("kind"), "name": sym_name}
                break
        if dest_collision:
            break

    # Collect sources and dependencies
    all_bodies = []
    all_imports = []
    sym_names = []
    for sym in sorted(syms, key=lambda s: s.get("line", 0)):
        body, needed = _extract_symbol_with_deps(store, owner, name, index, sym)
        all_bodies.append(body)
        all_imports.extend(needed)
        sym_names.append(sym["name"])

    # Deduplicate imports
    seen_specs = set()
    unique_imports = []
    for imp in _merge_renamed_records(all_imports) if lang in _LIST_IMPORT_LANGUAGES else all_imports:
        key = (imp["specifier"], tuple(imp.get("names", [])))
        if key not in seen_specs:
            seen_specs.add(key)
            unique_imports.append(imp)

    # Check inter-symbol dependencies
    dep_warnings = _find_inter_symbol_deps(index, store, owner, name, syms, source_file)

    # Build new file content
    import_lines = [_format_import_line(imp, lang) for imp in unique_imports]
    new_file_content = _build_new_file_content(all_bodies, import_lines, lang)

    # Source removals
    content, read_error = _get_file_content_safe(store, owner, name, source_file)
    if read_error:
        return {"error": f"Could not read source file: {read_error}"}
    lines = content.splitlines()
    line_sep = _detect_line_sep(content)
    source_removals = []
    for sym in sorted(syms, key=lambda s: s.get("line", 0), reverse=True):
        # Reverse order so line numbers stay valid during removal
        span = _py_decorated_sym(content, sym) if lang == "python" else sym
        start = span.get("line", 1) - 1
        end = span.get("end_line", start + 1)
        # LE-3: Use content's line separator instead of hardcoded "\n"
        old_text = line_sep.join(lines[start:end])
        source_removals.append({
            "file": source_file,
            "old_text": old_text,
            "new_text": "",
        })

    # Add import of extracted symbols to source file
    new_module = PurePosixPath(new_file).with_suffix("").as_posix()
    if lang in ("typescript", "javascript"):
        add_import = f"import {{ {', '.join(sym_names)} }} from '{new_module}';"
    elif lang == "rust":
        add_import = "use " + new_module.replace("/", "::") + ";"
    elif lang == "go":
        add_import = f'import "{new_module}"'
    elif lang == "python":
        add_import = f"from {_file_to_module(new_file, index.source_files)} import {', '.join(sym_names)}"
    else:
        add_import = f"from {new_module.replace('/', '.')} import {', '.join(sym_names)}"

    # Import rewrites for external importers
    all_affected = set()
    unresolvable = None
    for sym in syms:
        affected, gap = _find_affected_files(index, store, owner, name, source_file, sym["name"], depth)
        all_affected.update(affected)
        unresolvable = unresolvable or gap
    if lang == "python":
        all_affected.update(_py_scan_importers(index, store, owner, name, source_file, sym_names, all_affected))

    import_rewrites = []
    rewrite_warnings = []
    if lang == "python":
        # (row 52) One pass over every extracted name: a statement naming two
        # of them is one edit, not two that disagree.
        import_rewrites, rewrite_warnings = _python_move_rewrites(
            index, store, owner, name, sorted(all_affected), sym_names, source_file, new_file
        )
    else:
        for sn in sym_names:
            rw, warns = _generate_import_rewrites(
                index, store, owner, name, list(all_affected), sn, source_file, new_file, lang
            )
            import_rewrites.extend(rw)
            rewrite_warnings.extend(warns)

    # Only add import to source file if staying symbols reference extracted symbols
    needs_source_import = any(
        w.get("direction") == "staying_calls_extracted"
        for w in dep_warnings
    )

    result = {
        "type": "extract",
        "new_file": {
            "file": new_file,
            "content": new_file_content,
            "note": "Create with Write tool",
        },
        "source_removals": source_removals,
        "import_rewrites": import_rewrites,
        "collision_check": {"safe": dest_collision is None, "conflict": dest_collision},
        "summary": {
            "symbols_extracted": len(syms),
            "importers_rewritten": len(import_rewrites),
            "new_file": new_file,
        },
    }
    if needs_source_import:
        result["add_import"] = {"file": source_file, "import_line": add_import}
    if dep_warnings:
        result["dep_warnings"] = dep_warnings
    if rewrite_warnings:
        result["warnings"] = rewrite_warnings
    if unresolvable:
        result["affected_files_unresolvable"] = unresolvable

    # Token savings
    _record_savings(len(all_affected) + len(syms), result)
    return result


def _build_new_file_content(bodies, import_lines, language):
    """Assemble a well-formatted new file."""
    # Fix 4: Build result directly to avoid double trailing newline
    if import_lines:
        imports = "\n".join(sorted(set(import_lines)))
        return imports + "\n\n" + "\n\n".join(bodies) + "\n"
    return "\n\n".join(bodies) + "\n"


def _find_inter_symbol_deps(index, store, owner, name, syms, source_file):
    """Check if extracting these symbols breaks references to symbols staying behind.
    
    Bug 1: Check BOTH directions:
    - Extracted symbol references staying symbol (needs import in new file)
    - Staying symbol references extracted symbol (needs import in source file)
    """
    extracting_names = {s["name"] for s in syms}
    content, read_error = _get_file_content_safe(store, owner, name, source_file)
    if read_error:
        return [{"reason": "file_read_error", "error": read_error, "file": source_file}]
    if not content:
        return []

    warnings = []
    lines = content.splitlines()
    file_symbols = [s for s in index.symbols if s["file"] == source_file]
    staying = [s for s in file_symbols if s["name"] not in extracting_names]

    # Direction 1: Extracted symbol references staying symbol
    for sym in syms:
        body = _symbol_body(lines, sym)
        for stay_sym in staying:
            if re.search(word_pattern(stay_sym["name"]), body):
                warnings.append({
                    "extracted": sym["name"],
                    "references": stay_sym["name"],
                    "direction": "extracted_calls_staying",
                    "note": f"{sym['name']} calls {stay_sym['name']} which stays in {source_file}. Add import or extract together.",
                })

    # Bug 1: Direction 2: Staying symbol references extracted symbol
    for stay_sym in staying:
        stay_body = _symbol_body(lines, stay_sym)
        for sym in syms:
            if re.search(word_pattern(sym["name"]), stay_body):
                warnings.append({
                    "extracted": sym["name"],
                    "references": stay_sym["name"],
                    "direction": "staying_calls_extracted",
                    "note": f"{stay_sym['name']} calls {sym['name']} which is being extracted. Add import to {source_file}.",
                })

    return warnings


# ---------------------------------------------------------------------------
# Signature Change
# ---------------------------------------------------------------------------

def _plan_signature_change(index, store, owner, name, sym, new_signature, depth):
    """Generate signature change plan with call site discovery."""
    sym_name = sym["name"]
    sym_file = sym["file"]
    lang = index.file_languages.get(sym_file, "python")

    # Definition edit
    content, read_error = _get_file_content_safe(store, owner, name, sym_file)
    if read_error:
        return {"error": f"Could not read source file: {read_error}"}
    lines = content.splitlines()
    def_line_idx = sym.get("line", 1) - 1
    end_line_idx = def_line_idx  # Default, will be updated for TypeScript overloads
    
    # Fix D: Handle TypeScript method overloads (consecutive signatures)
    if lang == "typescript":
        line_sep = _detect_line_sep(content)
        old_def, end_line_idx = _extract_ts_overload_signatures(lines, def_line_idx, sym_name, line_sep)
        sig_end_idx = end_line_idx  # Align with the generic skip variable
        # Build new definition for all overload signatures
        indent = re.match(r"^(\s*)", lines[def_line_idx]).group(1)
        # For overloads, we replace all signatures with the new one
        new_def = f"{indent}function {new_signature}"
    else:
        def_line_idx = sym.get("line", 1) - 1
        first_line = lines[def_line_idx]
        indent = re.match(r"^(\s*)", first_line).group(1)

        # B-1: Check if this is an async def
        is_async = first_line.strip().startswith("async ")

        if lang == "python":
            # Python: signature ends with ":" — custom loop for colon check
            sig_lines = [first_line.rstrip()]
            paren_depth = first_line.count("(") - first_line.count(")")
            current_idx = def_line_idx + 1

            while paren_depth > 0 and current_idx < len(lines):
                next_line = lines[current_idx]
                sig_lines.append(next_line.rstrip())
                paren_depth += next_line.count("(") - next_line.count(")")
                if paren_depth == 0 and next_line.rstrip().endswith(":"):
                    break
                current_idx += 1

            line_sep = _detect_line_sep(content)
            old_def = line_sep.join(sig_lines)
            new_def = f"{indent}{'async ' if is_async else ''}def {new_signature}:"
            sig_end_idx = def_line_idx + len(sig_lines) - 1

        elif lang == "rust":
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            vis_match = re.match(r"^(\s*(?:pub\s*(?:\([^)]*\)\s*)?)?)", first_line)
            vis_prefix = vis_match.group(1) if vis_match else indent
            new_def = f"{vis_prefix}fn {new_signature}"

        elif lang == "go":
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            recv_match = re.match(r"^(\s*func\s+\([^)]+\)\s+)", first_line)
            if recv_match:
                new_def = f"{recv_match.group(1)}{new_signature}"
            else:
                new_def = f"{indent}func {new_signature}"

        elif lang in ("java", "csharp", "kotlin"):
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            mod_match = re.match(
                r"^(\s*(?:(?:public|private|protected|internal|static|abstract|override|virtual|sealed|final|open|suspend|inline)\s+)*)",
                first_line,
            )
            mod_prefix = mod_match.group(1) if mod_match else indent
            if lang == "kotlin":
                new_def = f"{mod_prefix}fun {new_signature}"
            else:
                new_def = f"{mod_prefix}{new_signature}"

        elif lang == "swift":
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            mod_match = re.match(
                r"^(\s*(?:(?:public|private|internal|open|fileprivate|static|class|mutating|nonmutating|@\w+)\s+)*)",
                first_line,
            )
            mod_prefix = mod_match.group(1) if mod_match else indent
            new_def = f"{mod_prefix}func {new_signature}"

        elif lang == "scala":
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            mod_match = re.match(r"^(\s*(?:(?:private|protected|override|implicit|lazy|final|sealed|abstract)\s+)*)", first_line)
            mod_prefix = mod_match.group(1) if mod_match else indent
            new_def = f"{mod_prefix}def {new_signature}"

        elif lang == "dart":
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            mod_match = re.match(r"^(\s*(?:(?:static|abstract|external|factory)\s+)*)", first_line)
            mod_prefix = mod_match.group(1) if mod_match else indent
            new_def = f"{mod_prefix}{new_signature}"

        elif lang == "php":
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            mod_match = re.match(r"^(\s*(?:(?:public|private|protected|static|abstract|final)\s+)*)", first_line)
            mod_prefix = mod_match.group(1) if mod_match else indent
            new_def = f"{mod_prefix}function {new_signature}"

        elif lang == "ruby":
            old_def = first_line.rstrip()
            new_def = f"{indent}def {new_signature}"
            sig_end_idx = def_line_idx

        elif lang == "elixir":
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            keyword = "defp" if first_line.strip().startswith("defp") else "def"
            new_def = f"{indent}{keyword} {new_signature}"

        elif lang in ("c", "cpp", "arduino"):
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            new_def = f"{indent}{new_signature}"

        elif lang in ("vhdl", "verilog"):
            old_def = first_line.rstrip()
            new_def = f"{indent}{new_signature}"
            sig_end_idx = def_line_idx

        elif lang in ("lua", "luau"):
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            local_prefix = "local " if first_line.strip().startswith("local ") else ""
            new_def = f"{indent}{local_prefix}function {new_signature}"

        elif lang == "perl":
            old_def = first_line.rstrip()
            new_def = f"{indent}sub {new_signature}"
            sig_end_idx = def_line_idx

        elif lang == "julia":
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            new_def = f"{indent}function {new_signature}"

        elif lang == "gleam":
            sig_lines, line_sep, sig_end_idx = _capture_multiline_sig(lines, def_line_idx, content)
            old_def = line_sep.join(sig_lines)
            pub_prefix = "pub " if first_line.strip().startswith("pub ") else ""
            new_def = f"{indent}{pub_prefix}fn {new_signature}"

        else:
            old_def = first_line.rstrip()
            new_def = f"{indent}{new_signature}"
            sig_end_idx = def_line_idx

    definition_edit = {
        "file": sym_file,
        "old_text": old_def,
        "new_text": new_def,
    }

    # Find call sites
    affected, unresolvable = _find_affected_files(index, store, owner, name, sym_file, sym_name, depth)
    read = FileReader(index, store, owner, name)
    only, unsure, unfollowed = _add_files_that_meet(index, read, sym, affected)
    unresolvable = unresolvable or unfollowed or named_in_left_out_files(index, (sym_name,))
    # Also scan definition file for internal calls
    all_files = [sym_file] + [f for f in affected if f != sym_file]

    call_sites = []
    file_read_warnings = []
    for fpath in all_files:
        file_content, read_error = _get_file_content_safe(store, owner, name, fpath)
        if read_error:
            file_read_warnings.append({"file": fpath, "reason": "file_read_error", "error": read_error})
            continue
        if not file_content:
            continue
        file_lines = file_content.splitlines()
        pattern = re.compile(word_left(sym_name) + re.escape(sym_name) + r"\s*\(")
        here = _by_line(file_content, only[fpath]) if fpath in only else None

        for i, line in enumerate(file_lines):
            # Skip all lines that are part of the definition signature
            # (handles multi-line signatures for all languages)
            if fpath == sym_file and def_line_idx <= i <= sig_end_idx:
                continue
            if not pattern.search(line) or (here is not None and i not in here):
                continue

            # Extract call expression (handle multi-line)
            call_expr = _extract_call_expression(file_lines, sym_name, i)

            # Context: 1 line above and below
            ctx_start = max(0, i - 1)
            ctx_end = min(len(file_lines), i + 2)
            context = "\n".join(file_lines[ctx_start:ctx_end])

            call_sites.append({
                "file": fpath,
                "line": i + 1,
                "current_call": call_expr,
                "context": context,
            })

    result = {
        "type": "signature",
        "definition_edit": definition_edit,
        "call_sites": call_sites,
        "summary": {"call_sites_found": len(call_sites)},
    }
    
    # Fix F: Include warnings for file read errors
    if warned := unsure + file_read_warnings:
        result["warnings"] = warned
    if unresolvable:
        result["affected_files_unresolvable"] = unresolvable

    # Token savings
    _record_savings(len(all_files), result)
    return result


def _extract_call_expression(lines, func_name, start_line_idx):
    """Extract a full function call, handling multi-line with paren balancing."""
    line = lines[start_line_idx]
    # Find the function name and opening paren
    match = re.search(word_left(func_name) + re.escape(func_name) + r"\s*\(", line)
    if not match:
        return line.strip()

    # Balance parentheses - start from match position, not beginning of line
    # Bug 5: Skip string literals when counting parens
    # B-2: Skip triple-quoted strings before single-char toggle
    depth = 0
    result_lines = []
    started = False
    in_string = None  # Track if we're inside a string: None, '"', "'", or '`'
    escape_next = False  # Track if next char is escaped
    in_triple = False  # Track if we're inside a triple-quoted string
    triple_char = None  # The triple-quote character(s): ''' or """
    
    for i in range(start_line_idx, min(start_line_idx + 10, len(lines))):
        line_content = lines[i]
        start_pos = match.start() if i == start_line_idx else 0
        j = start_pos
        while j < len(line_content):
            ch = line_content[j]
            
            if escape_next:
                escape_next = False
                j += 1
                continue
            
            if ch == '\\' and in_string and not in_triple:
                escape_next = True
                j += 1
                continue
            
            # B-2: Handle triple-quoted strings - check before single-char toggle
            if not in_string and not in_triple:
                # Check for triple quotes starting at current position
                if line_content[j:j+3] in ('"""', "'''"):
                    in_triple = True
                    triple_char = line_content[j:j+3]
                    j += 3
                    continue
            elif in_triple:
                # Inside triple-quoted string - look for closing triple
                if line_content[j:j+3] == triple_char:
                    in_triple = False
                    triple_char = None
                    j += 3
                    continue
                j += 1
                continue
            
            # Handle string boundaries (single-char strings only when not in triple)
            if ch in ('"', "'", '`') and in_string is None:
                in_string = ch
                j += 1
                continue
            elif ch == in_string and in_string is not None:
                in_string = None
                j += 1
                continue
            
            # Only count parens outside strings
            if in_string is None and not in_triple:
                if ch == "(":
                    depth += 1
                    started = True
                elif ch == ")":
                    depth -= 1
                # Bug 2: Break inner loop immediately when parens balanced
                if started and depth == 0:
                    j += 1  # Include the closing paren
                    break
            j += 1
        
        result_lines.append(line_content[:j].rstrip())
        if started and depth == 0:
            break

    return "\n".join(result_lines).strip()


# ---------------------------------------------------------------------------
# Token savings helper
# ---------------------------------------------------------------------------

def _record_savings(num_files: int, result: dict) -> None:
    """Estimate tokens saved and record + attach to result."""
    estimated_savings = num_files * 500
    record_savings(estimated_savings, tool_name="plan_refactoring")
    result["_meta"] = {"tokens_saved": estimated_savings}
