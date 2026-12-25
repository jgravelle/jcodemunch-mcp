"""Extract import statements from source files using language-specific regex patterns."""

import functools
import json
import logging
import posixpath
import re
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Iterable, Optional

from ..path_names import join_local
from .astro_shared import mask_html_comments_keep_offsets, split_astro_frontmatter
from .languages import template_underlying_language
from .template_shared import TEMPLATE_ENGINE_LANGUAGES, mask_template_keep_offsets


# ---------------------------------------------------------------------------
# Per-language regex patterns
# ---------------------------------------------------------------------------

# JS/TS: import { A, B } from 'specifier'
_JS_IMPORT_FROM = re.compile(
    r"""(?:^|\n)\s*(?:import|export)\s+(?:type\s+)?"""
    r"""(?:\*\s+as\s+\w+|\{([^}]*)\}|(\w+)(?:\s*,\s*\{([^}]*)\})?)\s+from\s+['"]([^'"]+)['"]""",
    re.MULTILINE,
)
# JS/TS: import 'specifier' (side-effect)
_JS_SIDE_EFFECT = re.compile(r"""(?:^|\n)\s*import\s+['"]([^'"]+)['"]""", re.MULTILINE)
# JS/TS: require('specifier')
_JS_REQUIRE = re.compile(r"""require\s*\(\s*['"]([^'"]+)['"]\s*\)""", re.MULTILINE)
# (L-177) JS/TS: const { a, b: x } = require('specifier'), on one line or several.
# `[^{}]` refuses a nested pattern (`{ a: { b } }`), which keeps the plain edge.
_JS_REQUIRE_DESTRUCTURE = re.compile(
    r"""\b(?:const|let|var)\s*\{([^{}]*)\}\s*=\s*require\s*\(\s*['"]([^'"]+)['"]\s*\)"""
)
# One binding: `a`, `a: x`, `a = 1`, `a: x = 1`.
_JS_BINDING = re.compile(r"""^([A-Za-z_$][\w$]*)(?:\s*:\s*[A-Za-z_$][\w$]*)?(?:\s*=\s*[^,]+)?$""")
# JS/TS: export { A, B as C } from 'specifier'  (selective re-export)
# Captures the brace contents so the graph builder can do per-name barrel
# routing — `import { A } from './barrel'` credits the leaf `A` came from,
# not every leaf the barrel re-exports.
_JS_REEXPORT_NAMED = re.compile(
    r"""(?:^|\n)\s*export\s+\{([^}]*)\}\s+from\s+['"]([^'"]+)['"]""",
    re.MULTILINE,
)
# JS/TS: export * from 'specifier'  or  export * as ns from 'specifier'  (wildcard re-export = barrel)
# Wildcard means "anyone importing this barrel could be using any exported
# symbol", so the graph builder transitively credits every re-exported leaf.
_JS_REEXPORT_STAR = re.compile(
    r"""(?:^|\n)\s*export\s*\*\s*(?:as\s+\w+\s+)?from\s+['"]([^'"]+)['"]""",
    re.MULTILINE,
)


def _parse_reexport_clause(raw: str) -> list[dict]:
    """Parse the brace contents of `export { ... } from <spec>`.

    Returns a list of {exposed, original} dicts. Handles:
        Foo              -> {exposed: Foo, original: Foo}
        Foo as Bar       -> {exposed: Bar, original: Foo}
        default as Qux   -> {exposed: Qux, original: default}
        type Foo         -> {exposed: Foo, original: Foo}  (TS type-only)
    """
    origins: list[dict] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        # Strip TS `type ` prefix.
        part = re.sub(r"^type\s+", "", part).strip()
        if not part:
            continue
        m = re.match(r"^(\S+)\s+as\s+(\S+)$", part)
        if m:
            origins.append({"original": m.group(1), "exposed": m.group(2)})
        else:
            # Single token; may be `default` (covers `export { default } from`).
            tok = part.split()[0]
            origins.append({"original": tok, "exposed": tok})
    return origins
# JS/TS: import('specifier') — dynamic import (Vue Router lazy routes, code splitting)
_JS_DYNAMIC_IMPORT = re.compile(r"""import\s*\(\s*['"]([^'"]+)['"]\s*\)""", re.MULTILINE)

# Python: from .module import A, B  /  import os
# Allow optional leading whitespace so function-local imports inside def/class
# bodies are also captured (common pattern for breaking circular imports).
logger = logging.getLogger(__name__)

_PY_FROM = re.compile(
    r"""^[ \t]*from\s+(\.{0,4}[\w.]*)\s+import\s+(.+)$""", re.MULTILINE
)
# (L-177) The first character may be the backslash of `import \` continued on
# the next line; `_py_from_clause` reads the rest.
_PY_IMPORT = re.compile(r"""^[ \t]*import\s+([\w.,\\][^\n]*)$""", re.MULTILINE)

# Go: import "pkg"  or import ( ... )
_GO_IMPORT_BLOCK = re.compile(r"""import\s*\((.*?)\)""", re.DOTALL)
_GO_IMPORT_LINE = re.compile(r"""import\s+(?:\w+\s+)?["']([^"']+)["']""")
_GO_IMPORT_ENTRY = re.compile(r"""(?:\w+\s+)?["']([^"']+)["']""")

# Java/Kotlin: import com.example.Foo
# (L-177) Kotlin's `import a.b.D as E` names `D`; without the alias clause the
# line matched nothing and the file had no edge to `a.b.D`. Java has no `as`.
# (#1374) `[ \t\r]*` before the anchor: `$` stops at the newline, so a bare
# `;?$` lost every `;`-terminated import followed by a carriage return (a
# CRLF checkout) or by trailing spaces. That is every Java import; Kotlin
# without `;` was unaffected.
_JAVA_IMPORT = re.compile(r"""^import\s+(?:static\s+)?([\w.]+)(?:\s+as\s+(\w+))?\s*;?[ \t\r]*$""", re.MULTILINE)

# (#1375) `import a.b.*` names a package, `import static a.b.C.*` a class's
# members. `_JAVA_IMPORT` cannot match either: `[\w.]+` stops at the `*`.
_JAVA_WILDCARD_IMPORT = re.compile(r"""^import\s+(static\s+)?([\w.]+)\.\*\s*;?[ \t\r]*$""", re.MULTILINE)
# (#1377) The file's own package: Java ends the line with `;`, Kotlin need not,
# and a Kotlin segment may be backticked. Read from the body with comments and
# strings removed, so a trailing comment does not hide it and a `package` line
# inside a comment or a raw string is not taken for it.
_JVM_PACKAGE = re.compile(r"""^[ \t]*package\s+([\w.`]+)\s*;?[ \t\r]*$""", re.MULTILINE)
# What the type names of a JVM file are read from: comments and string
# literals removed first, so a name in a doc comment or a string is no use.
_JVM_NOISE = re.compile(
    r"""/\*.*?\*/|//[^\n]*|\"\"\".*?\"\"\"|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""",
    re.DOTALL,
)
# A type name used bare: not after `.` (a member, `Hosts.MAX`, or a fully
# qualified name, `com.other.Hosts`, neither of which the wildcard supplies).
_JVM_TYPE_NAME = re.compile(r"""(?<![\w.$])([A-Z][A-Za-z0-9_]*)\b""")
# A constant (`MAX_VALUE`) is no class name.
_JVM_CONSTANT = re.compile(r"""^[A-Z][A-Z0-9]*_[A-Z0-9_]*$""")
# A declaration keyword, not `Hosts::class` or `x.object`, then the name on
# the same line: `\s+` let `Hosts::class` at a line end declare the first
# name of the next line, which then shadowed the wildcard.
_JVM_DECLARED_TYPE = re.compile(
    r"""(?<![\w.:$])(?:class|interface|enum|record|object|typealias)[ \t]+([A-Z][A-Za-z0-9_]*)"""
)

# Rust: use crate::foo::{Bar, Baz}. (L-362) `pub use`, `pub(crate) use` and an
# indented `use` (inside a `mod` block or a function) are imports too. Group 1
# is the indent: an indented `self::`/`super::` path is relative to an inline
# module the resolver cannot see, so the extractor drops it.
#
# A `//` or `/* */` comment inside a brace group (`use a::{b, // note` then
# `c};`) is part of the statement: the group text may hold one, and
# `_RUST_COMMENT` blanks it before the group is read. Before, the first `/`
# ended the match and the whole statement made no edge.
#
# Each comment is matched through a lookahead and a back-reference, so it is
# taken whole or not at all: a plain `//[^\n]*` or `/\*.*?\*/` can end early
# and the match then retries every split of every comment (exponential). The
# body stops at the next `use` keyword, which no statement holds, so a run of
# lines with no `;` costs one pass and not one pass per `use`.
#
# Two limits. A nested block comment (`/* a /* b */ c */`, legal Rust) is
# not read as one: the inner `*/` closes it, so text after it can become
# a path (`use crate::{a, /* x /* y */ tax::rate}; */ b};` gives
# `crate::tax::rate`). A block comment longer than 1000 characters is not
# matched, and that statement makes no edge, as before.
_RUST_COMMENT = re.compile(r"""//[^\n]*|/\*(?:[^*]|\*(?!/)){0,1000}\*/""")
# (L-472) `mod pricing;` at file scope declares that `pricing.rs` (or
# `pricing/mod.rs`) beside this module is part of the crate; `pricing::rate()`
# then reaches it with no `use` line, so before this the file had no importer
# and read dead at 1.0. Only an UNINDENTED declaration counts: an indented one
# sits in an inline `mod x { ... }` and names a directory below it, the same
# rule as an indented `self::` path. Comments are blanked to spaces first, so
# a declaration inside one is indented and skipped. A declaration under a
# `#[path = "..."]` attribute names its file by the attribute, not the name,
# so it makes no edge (a `y.rs` beside it is another file). Raw strings are
# not blanked: a column-0 `mod x;` inside `r#"..."#` is read, which errs
# toward keeping a file live.
_RUST_MOD_DECL = re.compile(r"""^(?:pub(?:\([^)]*\))?[ \t]+)?mod[ \t]+(?:r#)?(\w+)[ \t]*;""", re.MULTILINE)
# The key that marks an edge as a `mod x;` declaration rather than a `use`:
# a consumer that writes `use` lines back (`plan_refactoring`) skips it.
RUST_MOD_DECL_KEY = "mod_decl"
_RUST_USE = re.compile(
    r"""^([ \t]*)(?:pub(?:\([^)]*\))?[ \t]+)?use\s+"""
    r"""((?:(?!(?<!\w)use\b)[\w::{},\s*]|(?=(//[^\n]*))\3|(?=(/\*(?:[^*]|\*(?!/)){0,1000}\*/))\4)+)\s*;""",
    re.MULTILINE,
)

# C/C++/ObjC: #include <foo>  or  #include "foo"
# (#1315) Every spelling a preprocessor accepts: indented, with space after the
# `#` (both common inside `#if` blocks), Objective-C's `#import` (the usual form
# there) and GCC's `#include_next`. Only the bare `#include` was read before.
# ⚠ Read line by line, not preprocessed: an include inside `#if 0` or a
# `/* */` block is an edge too (the bare form already was), MSVC's `#import
# "x.tlb"` gives an edge that never resolves, and a backslash-continued
# include is not read.
_C_INCLUDE = re.compile(r"""^[ \t]*#[ \t]*(?:include_next|include|import)[ \t]*[<"]([^>"\n]+)[>"]""", re.MULTILINE)

# Assembly: .include "foo" / .incbin "foo" / %include "foo"
_ASM_INCLUDE = re.compile(r"""^\s*[.%]include\s+["']([^"']+)["']""", re.MULTILINE | re.IGNORECASE)

# VHDL: library ieee; / use ieee.std_logic_1164.all;
_VHDL_LIBRARY = re.compile(r"""^\s*library\s+(\w+)\s*;""", re.MULTILINE | re.IGNORECASE)
_VHDL_USE = re.compile(r"""^\s*use\s+([\w.]+)\s*;""", re.MULTILINE | re.IGNORECASE)

# Verilog/SystemVerilog: `include "foo.vh"
_VERILOG_INCLUDE = re.compile(r"""^\s*`include\s+["']([^"']+)["']""", re.MULTILINE)

# Ruby: require 'foo' / require_relative 'bar'
_RUBY_REQUIRE = re.compile(r"""(?:require|require_relative)\s+['"]([^'"]+)['"]""", re.MULTILINE)

# C#: using System.Foo;  /  global using static A.B;  /  using X = A.B<int>;
# Indented too: a using directive may sit inside a namespace block. Matched on
# the body with comments and strings removed (`_CSHARP_NOISE`). A `using var x`
# declaration and a `using (...)` statement never end in `name;` and do not match.
_CSHARP_USING = re.compile(
    r"""^[ \t]*(global[ \t]+)?using[ \t]+(static[ \t]+)?(?:(\w+)\s*=\s*)?(?:global::)?([\w.]+)(?:<[^;]{0,400}>)?\s*;""",
    re.MULTILINE,
)
# What a C# file's declarations and type uses are read from: comments, string
# and char literals (raw, verbatim, interpolated, plain) removed first. An
# unclosed comment or raw string runs to end of file: without that, each one
# rescans the rest of the file. `@"""` opens a verbatim string, never a raw one.
_CSHARP_NOISE = re.compile(
    r'''/\*.*?(?:\*/|\Z)|//[^\n]*|\${0,8}"""+.*?(?:"""+|\Z)|(?:\$@|@\$|@)"(?:""|[^"])*"|\$?"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*\'''',
    re.DOTALL,
)
# The tokens a C# file's namespace and type structure is read from, in order.
_CSHARP_STRUCTURE = re.compile(
    r"""(?<![\w.])namespace\s+(?:global::)?([\w.]+)\s*([;{])"""
    r"""|(?<![\w.])(?:class|struct|interface|enum|record(?:\s+(?:class|struct))?)\s+@?([A-Za-z_]\w*)"""
    r"""|(?<![\w.])delegate\s+[^;{}()]{0,400}?\s@?([A-Za-z_]\w*)\s*(?:<[^;{}()]{0,400}>)?\s*\("""
    r"""|([{};])"""
)
# A type name used where code names a type: an identifier starting upper-case,
# not after `.` (a member or a qualified name, read whole from its first
# segment), with the dotted segments that follow it. `global::` is removed first.
_CSHARP_TYPE_USE = re.compile(r"""(?<![\w.@$])([A-Z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)""")
_CSHARP_NAMESPACE_NAME = re.compile(r"""(?<![\w.])namespace\s+(?:global::)?[\w.]+""")
# A use in a type position: after `new`, `typeof(`, `is`, `as`, `<` or a
# declaration keyword, or followed (past generic arguments, `?` and `[]`) by
# the name it declares (`Shot shot`, `Color Color {`). Inside a type, a member
# of the same name shadows a type only outside such a position (C#'s simple
# name lookup; `augment_csharp_type_edges`).
_CSHARP_TYPE_BEFORE = re.compile(
    r"""(?:\bnew|\btypeof\s*\(|\bdefault\s*\(|\bis|\bas|<|\b(?:class|struct|interface|enum|record))\s*\Z"""
)
_CSHARP_TYPE_AFTER = re.compile(
    r"""(?:\s*<[^;{}()=]{0,400}?>)?\s*\??(?:\s*\[[\s,]*\])*\??\s+"""
    r"""(?!(?:is|as|and|or|not|when|in|switch|with|where|on|equals|by|into|ascending|descending)\b)@?[A-Za-z_]"""
)
# A generic constraint (`where T : class`) is no declaration of a type `where`.
_CSHARP_NOT_A_TYPE = frozenset({"where", "new", "notnull", "unmanaged"})
# What follows a declared type's name up to its body: type parameters, then bases.
_CSHARP_HEADER = re.compile(r"""\s*(?:<([^<>(){};]{0,400})>)?([^{;]{0,2000})""")
# `Item = 1`: the target of an assignment or an initializer, which is no type.
_CSHARP_ASSIGNED = re.compile(r"""\s*=(?![=>])""")
# The most segments of a dotted use kept: enough for `Ns.Sub.Type.Member`.
_CSHARP_MAX_SEGMENTS = 5
# The most namespace and type levels `_csharp_scope` names.
_CSHARP_MAX_NESTING = 32
# A directive that opens, continues or closes an `#if` chain.
_CSHARP_CONDITIONAL = re.compile(r"""[ \t]*#[ \t]*(if|elif|else|endif)\b""")


def _csharp_without_directives(text: str) -> tuple[str, str]:
    """``text`` with its preprocessor lines blanked, and the same with only the first branch of each ``#if`` chain.

    Both keep ``text``'s length, so one offset names the same place in each.
    The compiler sees one branch; reading the braces of every branch opens a
    scope per branch where one closes. The first branch stands for the chain,
    since which symbols are defined is unknown.
    """
    body: list[str] = []
    structure: list[str] = []
    active = True
    chains: list[bool] = []  # per open `#if`: whether the text around it is read
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        blank = " " * len(stripped) + line[len(stripped):]
        if stripped.lstrip().startswith("#"):
            directive = _CSHARP_CONDITIONAL.match(stripped)
            word = directive.group(1) if directive else ""
            if word == "if":
                chains.append(active)
            elif word in ("elif", "else") and chains:
                active = False
            elif word == "endif" and chains:
                active = chains.pop()
            body.append(blank)
            structure.append(blank)
            continue
        body.append(line)
        structure.append(line if active else blank)
    return "".join(body), "".join(structure)

# PHP: use App\Foo\Bar;  /  require/include
_PHP_USE = re.compile(r"""^use\s+([\w\\]+)(?:\s+as\s+\w+)?\s*;""", re.MULTILINE)
# (L-177) PHP group use: `use App\Models\{User, Post};`, on one line or several.
# `[^{};]` keeps the body to one statement: a brace that never closes stops at
# the next `;` or `{` and matches nothing.
_PHP_GROUP_USE = re.compile(r"""^use\s+([\w\\]+?)\\\{([^{};]*)\}\s*;""", re.MULTILINE)
_PHP_GROUP_ITEM = re.compile(r"""^(?:(?:function|const)\s+)?([\w\\]+)(?:\s+as\s+\w+)?$""")
_PHP_REQUIRE = re.compile(r"""(?:require|include)(?:_once)?\s+['"]([^'"]+)['"]""", re.MULTILINE)

# Swift: import Foundation
_SWIFT_IMPORT = re.compile(r"""^import\s+(\w+)""", re.MULTILINE)

# Scala: import scala.collection.mutable  /  import a.b.{C, D => E}
# (L-177) The selector body may span lines; `[^{}]` stops a brace that never
# closes at the next one, so it matches only the path.
# (L-386) Indentation is allowed: Scala imports inside a nested `package`
# block, an `object`, a `class` or a method. The extractor matches against the
# text with comments and strings removed (`_scala_code_only`, which follows
# nested block comments), so an indented `import` line in a comment or a
# multi-line string is not taken for one.
_SCALA_IMPORT = re.compile(r"""^[ \t]*import\s+([\w.]+)(?:\{([^{}]*)\})?""", re.MULTILINE)
# Where a comment, a string, a char literal or a backticked name can start.
_SCALA_SPECIAL = re.compile(r"""[/"'`]""")
# (L-377) Scala 3 renames one member without braces: `import a.b.C as D`.
_SCALA_BARE_RENAME = re.compile(r"""[ \t]+as[ \t]+(\w+)""")
# (L-383) Scala joins import clauses with commas: `import a.b.C, c.d.E as F`.
# A newline before or after the comma does not end the import, because a
# statement cannot begin with `,` and a comma cannot end one, so a formatter's
# `import a.b.C,\n  c.d.E` is one import of two clauses.
_SCALA_NEXT_CLAUSE = re.compile(r"""\s*,\s*([\w.]+)(?:\{([^{}]*)\})?""")
# One selector: `C`, `C => D`, `C as D` (Scala 3). `C => _` hides C, and `_`,
# `*` and `given` select no name.
_SCALA_SELECTOR = re.compile(r"""^(\w+)(?:\s*(?:=>|as)\s*(\w+))?$""")

# Haskell: import Data.Map (fromList)
# (L-177) The module stops at `(`: `import A.B(c)` with no space recorded `A.B(c)`.
_HASKELL_IMPORT = re.compile(r"""^import\s+(?:qualified\s+)?([^\s(]+)""", re.MULTILINE)
# (L-177) What may sit between the module and its import list.
_HASKELL_LIST_HEAD = re.compile(
    r"""\s*(?:qualified\s+)?(?:as\s+[\w.]+\s*)?(hiding\s*)?\("""
)
_HASKELL_OPERATOR = re.compile(r"""^[!#$%&*+./<=>?@\\^|~:-]+$""")

# Gleam: import gleam/option.{type Option, None, Some} as opt
# Module paths are lowercase snake_case segments joined by '/'. The optional
# `.{...}` clause lists unqualified imports (values, constructors, and
# `type X` entries); the optional trailing `as` alias renames the module but
# does not change the specifier. gleam format may wrap long `.{...}` lists
# across lines, so the brace body must span newlines ([^}] does).
_GLEAM_IMPORT = re.compile(
    r"""^\s*import\s+([a-z][a-z0-9_]*(?:/[a-z][a-z0-9_]*)*)(?:\.\{([^}]*)\})?""",
    re.MULTILINE,
)


def _clean_names(raw: str) -> list[str]:
    """Parse comma-separated names from an import clause, stripping aliases/whitespace."""
    names = []
    for part in raw.split(","):
        # Handle 'Foo as Bar' or 'type Foo' — take the original name
        part = part.strip()
        if not part:
            continue
        # Remove 'type' keyword prefix (TS)
        part = re.sub(r"^type\s+", "", part)
        # Take first token before 'as'
        names.append(part.split()[0])
    return [n for n in names if n]


_ALIAS_IDENT = re.compile(r"^[A-Za-z_$][\w$]*$")


def _clean_aliases(raw: str) -> dict[str, str]:
    """(L-360) ``{local name: imported name}`` for each `name as local` item of a clause.

    `_clean_names` keeps the imported name and drops the alias; this keeps
    what it drops, so the call graph can match a call written under the
    local name. It reads the same clause the language's own extractor
    matched, so it is gated by language and by statement like the names
    are. An item whose two names agree renames nothing.
    `_` is never a local name: Rust's `use Trait as _` binds none, and a
    body that uses `_` would read as a caller (L-360 review).
    """
    out: dict[str, str] = {}
    for part in raw.split(","):
        part = re.sub(r"^type\s+", "", part.strip().strip("()").strip())
        bits = part.split()
        if (
            len(bits) == 3
            and bits[1] == "as"
            and bits[0] != bits[2]
            and _ALIAS_IDENT.match(bits[0])
            and _ALIAS_IDENT.match(bits[2])
            and bits[2] != "_"
        ):
            out.setdefault(bits[2], bits[0])
    return out


def _merge_aliases(edge: dict, aliases: dict[str, str]) -> None:
    """Add *aliases* to *edge*'s, the first spelling of a local name winning (L-360)."""
    if not aliases:
        return
    held = edge.setdefault("aliases", {})
    for local, imported in aliases.items():
        held.setdefault(local, imported)


def _js_destructured_names(raw: str) -> list[str]:
    """The names a destructuring `require` binds, or [] when the pattern is not plain (LEDGER L-177).

    `const {a, b} = require("./m")` recorded the edge with no names, so
    `find_references("a")` did not see the file. A `...rest` element takes
    everything the module exports, which is what [] already means, and a
    pattern this reader cannot read whole (a nested one, a default holding a
    comma) also records [], as before.
    """
    raw = re.sub(r"/\*.*?\*/", " ", raw, flags=re.DOTALL)
    raw = re.sub(r"//[^\n]*", " ", raw)
    names: list[str] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        m = _JS_BINDING.match(item)
        if not m:
            return []
        names.append(m.group(1))
    return names


def _js_destructured_aliases(raw: str) -> dict[str, str]:
    """(L-360) ``{local: imported}`` for each `a: b` of a destructuring `require`.

    Empty whenever `_js_destructured_names` cannot read the pattern whole.
    """
    if not _js_destructured_names(raw):
        return {}
    raw = re.sub(r"/\*.*?\*/", " ", raw, flags=re.DOTALL)
    raw = re.sub(r"//[^\n]*", " ", raw)
    out: dict[str, str] = {}
    for item in raw.split(","):
        m = re.match(r"^\s*([A-Za-z_$][\w$]*)\s*:\s*([A-Za-z_$][\w$]*)", item)
        if m and m.group(1) != m.group(2):
            out.setdefault(m.group(2), m.group(1))
    return out


def _extract_js_imports(content: str) -> list[dict]:
    edges: list[dict] = []
    seen: set[str] = set()

    def add(
        specifier: str,
        names: list[str],
        *,
        is_re_export: bool = False,
        re_export_kind: Optional[str] = None,
        re_export_origins: Optional[list[dict]] = None,
        aliases: Optional[dict[str, str]] = None,
    ) -> None:
        if specifier not in seen:
            seen.add(specifier)
            edge: dict = {"specifier": specifier, "names": names}
            if aliases:
                edge["aliases"] = dict(aliases)
            if is_re_export:
                edge["is_re_export"] = True
                if re_export_kind:
                    edge["re_export_kind"] = re_export_kind
                if re_export_origins:
                    edge["re_export_origins"] = list(re_export_origins)
            edges.append(edge)
            return
        # Merge into existing entry. Promote to re-export if either source
        # flagged it. For mixed-kind merges (selective + wildcard against the
        # same specifier — `export { X } from './x'; export * from './x'`),
        # wildcard wins because it's the looser semantic.
        for e in edges:
            if e["specifier"] != specifier:
                continue
            # ⚠ A union: [] is "everything" only to `expand_barrel_leaves` and
            # "nothing" to every other reader (`find_references` indexes a file
            # under its names), so letting [] win erased real names beside a
            # type-position `import()` or a commented `require` (L-177 review).
            # The whole-module fact needs its own field: LEDGER L-201.
            e["names"] = sorted(set(e["names"]) | set(names))
            if aliases:
                _merge_aliases(e, aliases)
            if not is_re_export:
                return
            e["is_re_export"] = True
            existing_kind = e.get("re_export_kind")
            if re_export_kind == "wildcard" or existing_kind == "wildcard":
                e["re_export_kind"] = "wildcard"
                # Wildcard supersedes selective origins; drop them.
                e.pop("re_export_origins", None)
            elif re_export_kind == "selective":
                e["re_export_kind"] = "selective"
                if re_export_origins:
                    existing = e.get("re_export_origins", [])
                    seen_exposed = {o["exposed"] for o in existing}
                    for o in re_export_origins:
                        if o["exposed"] not in seen_exposed:
                            existing.append(o)
                            seen_exposed.add(o["exposed"])
                    e["re_export_origins"] = existing
            return

    for m in _JS_IMPORT_FROM.finditer(content):
        named_group, default_group, extra_named, specifier = m.group(1), m.group(2), m.group(3), m.group(4)
        names: list[str] = []
        if named_group:
            names.extend(_clean_names(named_group))
        if default_group:
            names.append(default_group)
        if extra_named:
            names.extend(_clean_names(extra_named))
        # (L-360 review) A re-export (`export { a as b } from`) binds no local
        # name, so only an `import` records an alias.
        aliases = (
            {**_clean_aliases(named_group or ""), **_clean_aliases(extra_named or "")}
            if m.group(0).lstrip().startswith("import")
            else {}
        )
        add(specifier, names, aliases=aliases)

    for m in _JS_SIDE_EFFECT.finditer(content):
        add(m.group(1), [])

    destructured: set[int] = set()
    for m in _JS_REQUIRE_DESTRUCTURE.finditer(content):
        destructured.add(m.end())
        add(m.group(2), _js_destructured_names(m.group(1)), aliases=_js_destructured_aliases(m.group(1)))

    for m in _JS_REQUIRE.finditer(content):
        if m.end() in destructured:
            continue  # read above with its bindings; [] here would erase them
        add(m.group(1), [])

    for m in _JS_REEXPORT_NAMED.finditer(content):
        # Selective re-export `export { X, Y as Z } from <spec>`.
        # Tagged with re_export_kind="selective" + re_export_origins so the
        # graph builder routes per-name: importers of `X` from the barrel
        # credit the leaf, importers of unrelated names do not.
        raw_names, specifier = m.group(1), m.group(2)
        origins = _parse_reexport_clause(raw_names)
        if not origins:
            continue
        exposed_names = [o["exposed"] for o in origins]
        add(
            specifier,
            exposed_names,
            is_re_export=True,
            re_export_kind="selective",
            re_export_origins=origins,
        )

    for m in _JS_REEXPORT_STAR.finditer(content):
        # Wildcard re-export `export * from <spec>` — barrel pattern.
        # Anyone importing the barrel could be using any re-exported symbol,
        # so the graph builder transitively credits every leaf.
        add(m.group(1), [], is_re_export=True, re_export_kind="wildcard")

    for m in _JS_DYNAMIC_IMPORT.finditer(content):
        add(m.group(1), [])

    return edges


# One item of a clause: `name` or `name as alias`.
_PY_CLAUSE_ITEM = re.compile(r"^\w+(?:\s+as\s+\w+)?$")
# One item of a plain `import`: a dotted module, `as` an alias (L-177).
_PY_IMPORT_ITEM = re.compile(r"^\w+(?:\.\w+)*(?:\s+as\s+\w+)?$")
_BACKSLASH = chr(92)


def _py_from_clause(content: str, first: str, pos: int, item: re.Pattern = _PY_CLAUSE_ITEM) -> str:
    """The whole name clause of a `from ... import`, wherever the statement ends (LEDGER L-176).

    ⚠⚠ `_PY_FROM` matches ONE line. For the form every formatter writes,

        from pkg.utils import (
            solve,
        )

    that line holds `(` and nothing else, so the edge was recorded with NO
    names: `find_references("solve")` answered 0, `check_references` counted
    no import, and the per-name module edges of #550 were never offered. A
    backslash continuation kept the names of its first line only.

    *first* is the rest of the matched line and *pos* the offset where that
    line ends. Comments are dropped before anything is split: a clause holds
    no string, so `#` always starts one. A trailing backslash joins the next
    line in either form, and a parenthesis may open on the line after one.

    ⚠⚠ The following lines are believed only when the statement is WHOLE:
    it closes (a `)`, or a continuation's last line) and every item is
    `name` or `name as alias`. Otherwise the clause is what the
    opening line holds, which is what was recorded before. So a parenthesis
    that never closes (a file cut short, prose in a docstring that reads
    like an import) adds no name: review of the first draft found it
    recording the words of the prose that followed.
    ⚠ The read WALKS to the closing parenthesis, the end of the continuation
    or the next line that starts `from` or `import`, whichever is first.
    Every `_PY_FROM` match is such a line, so no line is walked twice and
    the pass over a file stays linear (a test counts the reader's steps).

    (L-177) A plain `import os, \\` continued on the next line is read the
    same way, with *item* the dotted shape `_PY_IMPORT_ITEM`: its second
    line was dropped, and the backslash recorded as a specifier.
    """
    head = first.split("#", 1)[0].strip()
    if not head.startswith("(") and not head.endswith(_BACKSLASH):
        return head
    opening = head.lstrip("(").rstrip(_BACKSLASH)
    if head.startswith("(") and ")" in head:
        return head[1:].split(")", 1)[0]

    parts: list[str] = []
    parenthesised = started = closed = False
    line = head
    size = len(content)
    while True:
        more = line.endswith(_BACKSLASH)
        if more:
            line = line[:-1].rstrip()
        if not started and line.startswith("("):
            parenthesised = True
            line = line[1:]
        if line or parenthesised:
            started = True
        body, hit, _ = line.partition(")") if parenthesised else (line, "", "")
        parts.append(body)
        if hit or (started and not parenthesised and not more):
            closed = True
            break
        if pos >= size:
            break
        nxt = content.find("\n", pos + 1)
        if nxt == -1:
            nxt = size
        line = content[pos + 1:nxt].split("#", 1)[0].strip()
        pos = nxt
        if line.split(None, 1)[:1] in (["from"], ["import"]):
            break  # the next statement: this one never closed

    if not closed:
        return opening
    clause = " ".join(parts)
    items = [part.strip() for part in clause.split(",")]
    if not all(item.match(part) for part in items if part):
        return opening
    return clause


def python_star_modules(content: str) -> frozenset[str]:
    """(L-380) The modules a Python file imports with `from m import *`.

    The stored record of `from m import *` is `{specifier: m, names: []}`,
    the same as `import m`, so a reader that must tell them apart asks the
    file. It reads with the extractor's own `_PY_FROM` and
    `_py_from_clause`, so a line counts here exactly when it is an edge there.
    """
    out: set[str] = set()
    for m in _PY_FROM.finditer(content):
        module = m.group(1).strip()
        if module == "__future__":
            continue
        clause = _py_from_clause(content, m.group(2), m.end())
        if any(n.strip("()") == "*" for n in _clean_names(clause)):
            out.add(module)
    return frozenset(out)


def _extract_python_imports(content: str) -> list[dict]:
    edges = []
    seen: set[str] = set()

    for m in _PY_FROM.finditer(content):
        module, names_str = m.group(1), _py_from_clause(content, m.group(2), m.end())
        # Skip 'from __future__ import ...'
        if module.strip() == "__future__":
            continue
        specifier = module.strip()
        names = _clean_names(names_str)
        # Handle 'from foo import (A, B)' — strip parens
        names = [n.strip("()") for n in names]
        names = [n for n in names if n and n != "*"]
        aliases = _clean_aliases(names_str)
        if specifier not in seen:
            seen.add(specifier)
            edge = {"specifier": specifier, "names": names}
            if aliases:
                edge["aliases"] = aliases
            edges.append(edge)
        elif aliases:
            for prior in edges:
                if prior["specifier"] == specifier:
                    _merge_aliases(prior, aliases)
                    break

        # ⚠⚠ `from . import receipts` is a dependency on the SIBLING MODULE
        # `receipts`, not on the package's `__init__.py` (#550, @rknighton).
        # The specifier is a bare `.`, which names the package, so the resolver
        # -- which only ever sees the specifier -- had no way to reach the
        # sibling and every such edge pointed at `__init__.py`. This repo uses
        # the form 49 times across 16 files, and it alone reported 20 live files
        # as dead.
        #
        # ⚠ Emitted ALONGSIDE the bare specifier, never instead of it, and that
        # is what makes this safe without touching the 26 `resolve_specifier`
        # call sites. `from . import x` is `x` the submodule OR `x` an
        # attribute of `__init__.py`, and which one cannot be known from the
        # importing file. So both edges are offered: `.x` resolves when the
        # submodule exists, resolves to None (harmless, skipped by every
        # consumer) when it does not, and the `__init__.py` edge that already
        # worked is left exactly as it was.
        #
        # ⚠ The per-name loop runs even when the bare specifier was already
        # seen. `from . import a` followed by `from . import b` in one file
        # otherwise loses `b` entirely -- the dedup keys on the specifier, and
        # every bare-dot import in a file shares the same one.
        #
        # ⚠⚠ The guard was `set(specifier) == {"."}`, i.e. BARE dots only, so
        # #550 was fixed for `from . import x` and left standing for
        # `from ..retrieval import embed_drift` -- the same dependency on a
        # sibling module, written with the package named. Every reason above
        # applies to it word for word; only the spelling differs. Measured over
        # this repo's `src/`: 21 SYNTHESISED edges that resolve, from 18
        # importer files, reaching 12 modules -- `evidence/producers.py`,
        # `evidence/receipts.py`, `retrieval/embed_drift.py`,
        # `storage/embedding_matrix.py`, `storage/token_tracker.py` and seven
        # more, every one of which `find_importers` reported as having zero
        # importers while its importer sat at module scope in an indexed, live
        # file (#566).
        #
        # ⚠⚠ The first count written here was 134, and it was wrong the way a
        # measurement is usually wrong: it counted every edge matching the
        # SHAPE rather than the ones this change creates. `from .tools.index_repo
        # import index_repo` -- the convention where a module and its chief
        # export share a name -- is hand-written, already resolved, and looks
        # identical to a synthesised edge unless the raw source is consulted.
        # 113 of the 134 were that. **Compare against the import statements
        # actually written in the file, never against the specifier's spelling.**
        #
        # ⚠ A bare-dot specifier already ends in the separator (`.` + `x` is
        # `.x`); a named one needs it (`..retrieval` + `embed_drift` is
        # `..retrieval.embed_drift`). Absolute specifiers take the same path --
        # `from pkg.storage import matrix` yields `pkg.storage.matrix`, which
        # the module-path branch of `resolve_specifier` resolves.
        if names:
            _prefix = specifier if set(specifier) == {"."} else f"{specifier}."
            for _name in names:
                _sub = f"{_prefix}{_name}"
                if _sub not in seen:
                    seen.add(_sub)
                    edges.append({"specifier": _sub, "names": [_name]})

    for m in _PY_IMPORT.finditer(content):
        clause = _py_from_clause(content, m.group(1), m.end(), _PY_IMPORT_ITEM)
        for mod in clause.split(","):
            # ⚠⚠ `[0]` on an empty split raised IndexError, and `extract_imports`
            # swallows it and returns [], so ONE bad line cost the file EVERY
            # import edge it had. Found 2026-08-26 on this repo's own
            # `watcher.py`, whose docstring wraps to a line reading
            # "import keeps the core watcher free of a hard dependency ...," --
            # `_PY_IMPORT` matches any line starting `import `, prose included,
            # and a trailing comma leaves an empty final part.
            #
            # ⚠ A bogus specifier lifted out of prose is harmless: it resolves
            # to None and every consumer skips it. The CRASH was the defect,
            # and it was invisible because the file simply had no edges.
            parts = mod.strip().split()
            if not parts:
                continue
            mod = parts[0]  # handle 'import os as operating_system'
            if mod and mod not in seen:
                seen.add(mod)
                edges.append({"specifier": mod, "names": []})

    if "__import__" in content or "import_module" in content:
        edges.extend(_python_dynamic_imports(content, seen))

    return edges


# (#876) The marker edge for a dynamic import whose target is not a literal.
# Its specifier resolves to nothing, so every consumer skips it the way it
# skips any unresolvable specifier; `get_blast_radius.blast_verdict` reads it:
# a `package`/`prefix:` scope that reaches the file refuses an empty walk,
# naming the site; an `opaque` one is disclosed beside it (jjg, 2026-09-29).
DYNAMIC_IMPORT_UNRESOLVED = "<dynamic-import>"


def _is_dynamic_import_call(node) -> bool:
    import ast

    func = node.func
    if isinstance(func, ast.Name):
        return func.id in ("__import__", "import_module")
    if isinstance(func, ast.Attribute):
        return func.attr == "import_module" or func.attr == "__import__"
    return False


def _python_dynamic_imports(content: str, seen: set) -> list[dict]:
    """Dynamic imports as edges (#876), bounded: no symbolic execution.

    A target becomes edges when it is knowable:
    - a string literal;
    - a module-level literal table, indexed along its subscript path
      (``GRAMMARS[name][1]`` is each value's element 1, never a dict key);
    - a loop variable over a literal tuple/list (``for m in ("a", "b")``),
      when EVERY binding of that name in the file is such a loop;
    - a literal passed ONE step into a parameter of a function in this file
      that feeds one, by position or keyword -- only while the parameter is
      never rebound in that function, and only when EVERY use of the function
      in this file is a direct call (a function passed to ``map``, registered,
      or called on another object can receive anything).
    Otherwise the call site is recorded once per scope as a marker edge,
    ``dynamic_scope`` saying what it can reach: ``package`` (built from this
    package's own name, the #569 shape, or a leading-dot name anchored on it
    with ``package=``), ``prefix:<dotted>`` (a literal module prefix, or
    ``X.__name__`` of an imported module ``X``), or ``opaque``.
    ``blast_verdict`` refuses an empty walk only for a scope that reaches the
    file; an opaque site is disclosed, not refused (jjg, 2026-09-29: a
    registry-driven loader exists in most repos, and a refusal that fires on
    every empty result teaches people to ignore it).
    """
    import ast

    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        # Unparseable (py2, a template): no edges and no marker. One such file
        # must not become a boundary for the whole repository (review of #876).
        logger.debug("dynamic-import scan skipped: file does not parse", exc_info=True)
        return []

    out: list[dict] = []
    scopes: set[str] = set()

    def add(spec: str) -> None:
        if spec and spec not in seen:
            seen.add(spec)
            out.append({"specifier": spec, "names": [], "dynamic": True})

    def literal(node) -> Optional[str]:
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    # THE one walk of the file (LEDGER L-147). `all_nodes` is every node in
    # `ast.walk` order, so each pass below reads the list instead of walking
    # the tree again, and `parent_of` is what a per-name question needs. The
    # scan used to walk the whole tree once per pass, plus twice per literal
    # table and once per loop variable: a file's cost grew with the number of
    # names in it.
    all_nodes: list = []
    parent_of: dict[int, ast.AST] = {}
    todo: deque[ast.AST] = deque([tree])
    while todo:
        node = todo.popleft()
        all_nodes.append(node)
        for child in ast.iter_child_nodes(node):
            parent_of[id(child)] = node
            todo.append(child)

    whole: dict = {}
    bound_under: dict[int, dict[str, int]] = {}

    def _whole_file() -> dict:
        """How often each name is bound in the file, and which names have a
        use that is not a read: the answers `stores(tree, x)` and the old
        per-name `_only_read` walk gave, for every name at once."""
        if not whole:
            bound: dict[str, int] = {}
            not_read: set[str] = set()
            for node in all_nodes:
                if isinstance(node, ast.Name):
                    if isinstance(node.ctx, (ast.Store, ast.Del)):
                        bound[node.id] = bound.get(node.id, 0) + 1
                    elif isinstance(node.ctx, ast.Load):
                        parent = parent_of.get(id(node))
                        if parent is not None and not _use_is_a_read(parent, node):
                            not_read.add(node.id)
                elif isinstance(node, ast.arg):
                    bound[node.arg] = bound.get(node.arg, 0) + 1
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for a in node.names:
                        key = a.asname or a.name.split(".")[0]
                        bound[key] = bound.get(key, 0) + 1
            whole["bound"], whole["not_read"] = bound, not_read
        return whole

    def stores(root, name: str) -> int:
        """Bindings of ``name`` under ``root``: assignment targets and parameters."""
        if root is tree:
            return _whole_file()["bound"].get(name, 0)
        # One walk per subtree asked about, whatever the number of names:
        # a function holding sixty dynamic imports is walked once, not sixty
        # times (review of L-147).
        bound = bound_under.get(id(root))
        if bound is None:
            bound = bound_under[id(root)] = {}
            for node in ast.walk(root):
                if isinstance(node, ast.Name):
                    if isinstance(node.ctx, (ast.Store, ast.Del)):
                        bound[node.id] = bound.get(node.id, 0) + 1
                elif isinstance(node, ast.arg):
                    bound[node.arg] = bound.get(node.arg, 0) + 1
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for a in node.names:
                        key = a.asname or a.name.split(".")[0]
                        bound[key] = bound.get(key, 0) + 1
        return bound.get(name, 0)

    def _frozen(node) -> bool:
        return isinstance(node, ast.Constant) or (
            isinstance(node, ast.Tuple) and all(_frozen(e) for e in node.elts)
        )

    def _frozen_below(node) -> bool:
        """Everything under the top level is a constant or a tuple of them.

        Only the table's own name is guarded against change (`_only_read`); a
        mutable value reached through it (`T["a"].append(cfg)`,
        `for v in T.values(): v.append(cfg)`) is a change no name-level rule
        sees, so such a table is not a literal at all (review of #876).
        """
        elts = node.values if isinstance(node, ast.Dict) else node.elts
        keys_ok = all(k is None or _frozen(k) for k in node.keys) if isinstance(node, ast.Dict) else True
        return keys_ok and all(_frozen(e) for e in elts)

    # Module-level literal tables.
    tables: dict[str, ast.AST] = {}
    for stmt in tree.body:
        targets = stmt.targets if isinstance(stmt, ast.Assign) else (
            [stmt.target] if isinstance(stmt, ast.AnnAssign) and stmt.value is not None else []
        )
        value = getattr(stmt, "value", None)
        if isinstance(value, (ast.Dict, ast.List, ast.Tuple, ast.Set)) and _frozen_below(value):
            for t in targets:
                if isinstance(t, ast.Name):
                    tables[t.id] = value
    # A table is the literal it was only while nothing can change what it
    # holds: a rebinding, `T[k] = cfg`, `del T[k]`, a mutating method
    # (`T.update(...)`), an alias (`U = T`) or handing `T` to a function we
    # cannot see all make it a site (review of #876). Reads stay reads:
    # `T[k]`, `k in T`, `for k in T`, `sorted(T)`, `T.get(k)`.
    read_methods = {"get", "keys", "values", "items", "copy", "index", "count"}
    read_builtins = {
        "sorted", "len", "list", "tuple", "set", "frozenset", "dict", "iter",
        "enumerate", "reversed", "any", "all", "min", "max", "str", "repr", "print",
    }

    def _use_is_a_read(parent, child) -> bool:
        if isinstance(parent, ast.Subscript):
            return parent.value is child and isinstance(parent.ctx, ast.Load)
        if isinstance(parent, ast.Attribute):
            return parent.attr in read_methods
        if isinstance(parent, ast.Call):
            return (
                child in parent.args and isinstance(parent.func, ast.Name)
                and parent.func.id in read_builtins
            )
        if isinstance(parent, (ast.For, ast.AsyncFor, ast.comprehension)):
            return parent.iter is child
        return isinstance(parent, (ast.Compare, ast.FormattedValue, ast.BoolOp, ast.UnaryOp, ast.If, ast.While))

    def _only_read(name: str) -> bool:
        return stores(tree, name) == 1 and name not in _whole_file()["not_read"]

    tables = {k: v for k, v in tables.items() if _only_read(k)}

    def _select(nodes: list, key) -> Optional[list]:
        """Apply one subscript to candidate container nodes; None when unknowable."""
        k = key.value if isinstance(key, ast.Constant) else None
        out_nodes: list = []
        for n in nodes:
            if isinstance(n, ast.Dict):
                if k is None:
                    out_nodes.extend(n.values)
                else:
                    hits = [v for kk, v in zip(n.keys, n.values) if isinstance(kk, ast.Constant) and kk.value == k]
                    out_nodes.extend(hits)
            elif isinstance(n, (ast.List, ast.Tuple)):
                if isinstance(k, int) and -len(n.elts) <= k < len(n.elts):
                    out_nodes.append(n.elts[k])
                elif k is None:
                    out_nodes.extend(n.elts)
                else:
                    return None
            else:
                return None
        return out_nodes

    def table_candidates(node) -> Optional[list[str]]:
        keys = []
        while isinstance(node, ast.Subscript):
            keys.append(node.slice)
            node = node.value
        if not keys or not isinstance(node, ast.Name) or node.id not in tables:
            return None
        nodes: Optional[list] = [tables[node.id]]
        for key in reversed(keys):
            nodes = _select(nodes, key) if nodes is not None else None
        if not nodes:
            return None
        strings = [literal(n) for n in nodes]
        return [s for s in strings if s] if all(strings) else None

    # Loop variables over literal sequences: `for m in ("a", "b")`. A name
    # also bound any other way (`m = cfg`) is not bounded by its loops.
    loop_values: dict[str, list[str]] = {}
    loop_bindings: dict[str, int] = {}
    for node in all_nodes:
        gens = []
        if isinstance(node, (ast.For, ast.AsyncFor)):
            gens = [(node.target, node.iter)]
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            gens = [(g.target, g.iter) for g in node.generators]
        for target, it in gens:
            if isinstance(target, ast.Name) and isinstance(it, (ast.List, ast.Tuple, ast.Set)):
                vals = [literal(e) for e in it.elts]
                if vals and all(vals):
                    loop_values.setdefault(target.id, []).extend(v for v in vals if v)
                    loop_bindings[target.id] = loop_bindings.get(target.id, 0) + 1
    loop_values = {k: v for k, v in loop_values.items() if stores(tree, k) == loop_bindings[k]}
    # A comprehension's target is local to it, so an import call in its body
    # reading that target is bounded exactly, however else the name is used
    # outside it -- unless the comprehension itself binds the name again.
    comp_values: dict[int, list[str]] = {}
    for node in all_nodes:
        if not isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            continue
        for g in node.generators:
            if not (isinstance(g.target, ast.Name) and isinstance(g.iter, (ast.List, ast.Tuple, ast.Set))):
                continue
            vals = [literal(e) for e in g.iter.elts]
            if not (vals and all(vals)):
                continue
            if stores(node, g.target.id) != 1:
                continue  # shadowed by an inner comprehension or a later generator
            body = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            for part in [*body, *g.ifs]:
                for call in ast.walk(part):
                    if (
                        isinstance(call, ast.Call) and _is_dynamic_import_call(call) and call.args
                        and isinstance(call.args[0], ast.Name) and call.args[0].id == g.target.id
                    ):
                        comp_values[id(call)] = [v for v in vals if v]

    # Names bound to a package or module name.
    own_pkg = {"__name__", "__package__"}
    module_alias: dict[str, str] = {}  # alias -> absolute dotted module
    for node in all_nodes:
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    module_alias[a.asname] = a.name
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name in ("__name__", "__package__") and a.asname and node.level > 0 and not node.module:
                    own_pkg.add(a.asname)
                elif node.level == 0 and node.module:
                    module_alias[a.asname or a.name] = f"{node.module}.{a.name}"
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) and node.value.id in ("__name__", "__package__"):
            own_pkg |= {t.id for t in node.targets if isinstance(t, ast.Name)}

    def _leading(node):
        if isinstance(node, ast.Constant):
            return node
        if isinstance(node, ast.JoinedStr) and node.values:
            return node.values[0]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                node = node.left
            return node
        return None

    def _anchor(call) -> Optional[ast.AST]:
        """The ``package=`` argument of ``import_module(name, package)``."""
        if call is None:
            return None
        if len(call.args) > 1:
            return call.args[1]
        return next((k.value for k in call.keywords if k.arg == "package"), None)

    def scope_of(node, call=None) -> str:
        """What an unresolved target can reach."""
        head = _leading(node)
        if head is None:
            return "opaque"
        if isinstance(head, ast.Constant) and isinstance(head.value, str):
            if head.value.startswith("."):
                # `import_module(f".{m}", __package__)`: this package's own
                # modules, the relative spelling of the #569 shape. Only one
                # dot: `..` climbs out of the package.
                anchor = _anchor(call)
                if (
                    not head.value.startswith("..")
                    and isinstance(anchor, ast.Name) and anchor.id in own_pkg
                ):
                    return "package"
                return "opaque"
            prefix = head.value.rstrip(".")
            return f"prefix:{prefix}" if prefix else "opaque"
        inner = head.value if isinstance(head, ast.FormattedValue) else head
        if isinstance(inner, ast.Name) and inner.id in own_pkg:
            return "package"
        if (
            isinstance(inner, ast.Attribute) and inner.attr == "__name__"
            and isinstance(inner.value, ast.Name) and inner.value.id in module_alias
        ):
            return f"prefix:{module_alias[inner.value.id]}"
        return "opaque"

    def resolve_target(node) -> bool:
        target = literal(node)
        if target is not None:
            add(target)
            return True
        candidates = table_candidates(node)
        if candidates is not None:
            for c in candidates:
                add(c)
            return True
        if isinstance(node, ast.Name) and node.id in loop_values:
            for c in loop_values[node.id]:
                add(c)
            return True
        return False

    # Functions whose parameter feeds a dynamic import, unrebound. A name
    # defined twice is not propagated through: its call sites stay sites.
    feeders: dict[str, tuple[int, str, bool]] = {}  # name -> (arg position, param, public)
    feeder_node: dict[str, int] = {}
    feeder_calls: dict[str, set[int]] = {}
    duplicate: set[str] = set()
    # Only a function that holds a dynamic import can feed one. Each such
    # call is filed under every function enclosing it, in `all_nodes` order,
    # which is the order a walk of that function meets them: no function is
    # walked to find its calls.
    calls_under: dict[int, list] = {}
    for node in all_nodes:
        if isinstance(node, ast.Call) and _is_dynamic_import_call(node):
            up = parent_of.get(id(node))
            while up is not None:
                if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    calls_under.setdefault(id(up), []).append(node)
                up = parent_of.get(id(up))
    for fn in all_nodes:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or id(fn) not in calls_under:
            continue
        params = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
        if params and params[0] in ("self", "cls"):
            params = params[1:]  # a bound call passes them implicitly (review of #876)
        for call in calls_under[id(fn)]:
            if call.args:
                arg = call.args[0]
                if not (isinstance(arg, ast.Name) and arg.id in params):
                    continue
                if stores(fn, arg.id) != 1:
                    continue  # rebound: `name = "plugins." + name` is not the caller's literal
                if fn.name in feeder_node and feeder_node[fn.name] != id(fn):
                    duplicate.add(fn.name)
                if fn.name in feeders and feeders[fn.name][1] != arg.id:
                    duplicate.add(fn.name)
                feeder_node[fn.name] = id(fn)
                feeders[fn.name] = (params.index(arg.id), arg.id, not fn.name.startswith("_"))
                feeder_calls.setdefault(fn.name, set()).add(id(call))
    for name in duplicate:
        feeders.pop(name, None)

    def _direct_callee(call) -> Optional[str]:
        func = call.func
        if isinstance(func, ast.Name):
            return func.id
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name) and func.value.id in ("self", "cls")
        ):
            return func.attr
        return None

    # A feeder is resolved by its callers only when every use of its name in
    # this file is a direct call; `map(_load, cfg)`, `registry.add(_load)` or
    # `obj._load(x)` can hand it anything (review of #876).
    direct_uses: dict[str, int] = {}
    for node in all_nodes:
        if isinstance(node, ast.Call):
            callee = _direct_callee(node)
            if callee in feeders:
                direct_uses[callee] = direct_uses.get(callee, 0) + 1
    all_uses: dict[str, int] = {}
    for node in all_nodes:
        if isinstance(node, ast.Name) and node.id in feeders and isinstance(node.ctx, ast.Load):
            all_uses[node.id] = all_uses.get(node.id, 0) + 1
        elif isinstance(node, ast.Attribute) and node.attr in feeders:
            all_uses[node.attr] = all_uses.get(node.attr, 0) + 1
    for name in list(feeders):
        used = direct_uses.get(name, 0)
        if used == 0 or all_uses.get(name, 0) != used:
            feeders.pop(name)
    fed_calls: set[int] = set().union(*(feeder_calls[n] for n in feeders)) if feeders else set()

    for call in all_nodes:
        if not isinstance(call, ast.Call):
            continue
        if _is_dynamic_import_call(call):
            if id(call) in fed_calls:
                continue
            if id(call) in comp_values:
                for c in comp_values[id(call)]:
                    add(c)
                continue
            if not (call.args and resolve_target(call.args[0])):
                scopes.add(scope_of(call.args[0], call) if call.args else "opaque")
            continue
        callee = _direct_callee(call)
        if callee in feeders:
            pos, pname, _public = feeders[callee]
            value = call.args[pos] if pos < len(call.args) else next(
                (k.value for k in call.keywords if k.arg == pname), None
            )
            if value is None or not resolve_target(value):
                scopes.add(scope_of(value) if value is not None else "opaque")

    # A PUBLIC feeder can be called from another file with any argument: its
    # own in-file calls cannot bound it (review of #876). A `_private` one is
    # taken as module-private.
    if any(public for _pos, _p, public in feeders.values()):
        scopes.add("opaque")

    for scope in sorted(scopes):
        out.append({
            "specifier": DYNAMIC_IMPORT_UNRESOLVED, "names": [],
            "dynamic_unresolved": True, "dynamic_scope": scope,
        })
    return out


def _extract_go_imports(content: str) -> list[dict]:
    edges = []
    seen: set[str] = set()

    # Block imports
    for block_m in _GO_IMPORT_BLOCK.finditer(content):
        for entry_m in _GO_IMPORT_ENTRY.finditer(block_m.group(1)):
            spec = entry_m.group(1)
            if spec not in seen:
                seen.add(spec)
                edges.append({"specifier": spec, "names": []})

    # Single-line imports
    for m in _GO_IMPORT_LINE.finditer(content):
        spec = m.group(1)
        if spec not in seen:
            seen.add(spec)
            edges.append({"specifier": spec, "names": []})

    return edges


_JAVA_STATIC_PREFIX = re.compile(r"""import\s+static\s""")


def java_static_imports(content: str) -> tuple[frozenset[str], frozenset[str]]:
    """(L-379) The specifiers a Java file imports with `import static`.

    Returns ``(named, wildcard)``: ``named`` holds `a.b.C.m` for each
    `import static a.b.C.m;`, ``wildcard`` holds `a.b.C` for each
    `import static a.b.C.*;`. Both are read with the extractor's own regexes,
    so a line counts here exactly when it is an edge there. The stored import
    record carries no `static` flag; resolution does not need one (a member
    after the class resolves to the class's file), and a writer that does can
    read it from the file without a re-parse of every index.
    """
    named = frozenset(
        m.group(1) for m in _JAVA_IMPORT.finditer(content) if _JAVA_STATIC_PREFIX.match(m.group(0))
    )
    wildcard = frozenset(m.group(2) for m in _JAVA_WILDCARD_IMPORT.finditer(content) if m.group(1))
    return named, wildcard


def _extract_java_imports(content: str, language: str) -> list[dict]:
    edges = []
    for m in _JAVA_IMPORT.finditer(content):
        qualified = m.group(1)
        # Last component is the type name
        parts = qualified.rsplit(".", 1)
        names = [parts[-1]] if len(parts) > 1 else []
        edge = {"specifier": qualified, "names": names}
        if m.group(2) and m.group(2) not in (parts[-1], "_"):
            edge["aliases"] = {m.group(2): parts[-1]}  # (L-360)
        edges.append(edge)
    own = _JVM_PACKAGE.search(_JVM_NOISE.sub(" ", content))
    own_package = own.group(1).replace("`", "") if own else None
    edges.extend(_jvm_wildcard_edges(content, edges, own_package))
    return edges


def _jvm_wildcard_edges(
    content: str,
    explicit: list[dict],
    own_package: Optional[str] = None,
    wildcard_packages: Optional[list[str]] = None,
) -> list[dict]:
    """(#1375) The edges a wildcard import stands for.

    ``import static a.b.C.*`` is an edge to ``a.b.C``, the class whose members
    it imports. ``import a.b.*`` names a package, and every resolver consumer
    maps ONE specifier to ONE file, so it becomes one ``a.b.Name`` edge per
    type name the file uses, each marked ``wildcard: "a.b.*"``. Resolution
    keeps the names the package declares and drops the rest (``String``,
    ``Override``) against the file set at query time, so a class added to the
    package later resolves without re-parsing this file.

    A name the file imports explicitly, or declares itself, is not a wildcard
    edge: both shadow the wildcard in Java and Kotlin.

    (#1377) The file's own package is an implicit `import <package>.*`:
    same-package classes use each other with no import line, so without
    these edges `find_dead_code` read a class used only by its package as
    dead. They are marked `same_package` as well as `wildcard`, so every
    consumer that drops a dead wildcard edge drops these the same way. Only
    capitalised type names are read; a Kotlin top-level function used from
    the same package is not an edge.

    (L-387) Scala reads its own import syntax (`a.b._`, `a.b.*`,
    `a.b.{_}`) and passes the packages as `wildcard_packages`; the names and
    the shadowing rule are this function's, so the three languages cannot
    disagree about which names a wildcard stands for.
    """
    if wildcard_packages is None:
        found = list(_JAVA_WILDCARD_IMPORT.finditer(content))
    else:
        found = []
    if not found and not own_package and not wildcard_packages:
        return []
    edges: list[dict] = []
    packages: list[str] = []
    for pkg in wildcard_packages or ():
        if pkg not in packages:
            packages.append(pkg)
    for m in found:
        if m.group(1):
            edges.append({"specifier": m.group(2), "names": []})
        elif m.group(2) not in packages:
            packages.append(m.group(2))
    if own_package and own_package not in packages:
        packages.append(own_package)
    if not packages:
        return edges
    body = _JVM_NOISE.sub(" ", content)
    shadowed = {n for e in explicit for n in e["names"]}
    shadowed.update(_JVM_DECLARED_TYPE.findall(body))
    names: list[str] = []
    seen: set[str] = set()
    for line in body.splitlines():
        if line.lstrip().startswith(("import ", "package ")):
            continue
        for n in _JVM_TYPE_NAME.findall(line):
            if n not in seen and n not in shadowed and not _JVM_CONSTANT.match(n):
                seen.add(n)
                names.append(n)
    for pkg in packages:
        for n in names:
            edge = {"specifier": f"{pkg}.{n}", "names": [n], "wildcard": f"{pkg}.*"}
            if pkg == own_package:
                edge["same_package"] = True
            edges.append(edge)
    return edges


def wildcard_edge_filter(index):
    """(#1375) A predicate ``(imp, importer_path) -> bool``: True for a dead wildcard edge.

    The file set is frozen once, on the first wildcard edge, so a caller that
    walks every import of a repository with no wildcard pays nothing for it.
    An index with no file set cannot say an edge is dead, so it keeps every one.
    """
    frozen: list = []

    def dead(imp: dict, importer_path: str) -> bool:
        if not imp.get("wildcard"):
            return False
        if not frozen:
            files = getattr(index, "source_files", None)
            frozen.append(None if files is None else frozenset(files))
        if frozen[0] is None:
            return False
        return is_unresolved_wildcard_edge(imp, importer_path, frozen[0])

    return dead


def is_unresolved_wildcard_edge(imp: dict, importer_path: str, source_files) -> bool:
    """(#1375) True for a wildcard edge whose class the package does not declare.

    `import a.b.*` is stored as one `a.b.Name` edge per type name the file
    uses; `a.b.String` resolves to nothing and is no import of `String`. A
    tool that matches edges by name without resolving them (find_references,
    check_references, plan_refactoring) skips these, or it would list every
    wildcard importer as importing `String`. `source_files` is the index's
    frozenset, built once per call by the caller.
    """
    if not imp.get("wildcard"):
        return False
    return resolve_specifier(imp.get("specifier", ""), importer_path, source_files) is None


def _rust_split_top(text: str) -> list[str]:
    """Split a brace group's contents at its top-level commas."""
    parts, depth, cur = [], 0, []
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def _rust_join(prefix: str, path: str) -> str:
    """`prefix::path`. A statement's own leading `::` (extern crates only,
    Rust 2018) is kept: only a group's trailing `::` is joining syntax."""
    path = path.strip().rstrip(":").strip()
    if not prefix:
        return path
    path = path.lstrip(":").strip()
    return f"{prefix}::{path}" if path else prefix


def _rust_has_path_attribute(scan: str, start: int) -> bool:
    """Is the item at `start` under a `#[path = ...]` attribute (L-472)?

    The attributes are read back over the lines above it that hold only
    attributes, and a `#[path` on the same line before the item counts too.
    """
    line_start = scan.rfind("\n", 0, start) + 1
    if "#[path" in scan[line_start:start].replace(" ", ""):
        return True
    end = line_start - 1
    while end > 0:
        begin = scan.rfind("\n", 0, end) + 1
        line = scan[begin:end].strip()
        if not line.startswith("#["):
            return False
        if line.replace(" ", "").startswith("#[path"):
            return True
        end = begin - 1
    return False


def _extract_rust_imports(content: str) -> list[dict]:
    # (L-362) One edge per distinct path. Keying on the first segment kept a
    # file's first `use crate::...` and dropped every later one, so a function
    # imported on the second line had no importer. The specifier is the path
    # without ` as c`, the braces or a trailing `::*`, i.e. what the resolver
    # reads.
    # The statement's ` as c` and `::*` leave the specifier, so the edge keeps
    # them as `rename` and `glob` for a consumer that writes the line back
    # (`plan_refactoring`).
    #
    # (L-366) A brace item that is itself a path (`use crate::{pricing::fee}`,
    # nested braces included) is its own edge, read as if written alone
    # (`use crate::pricing::fee;`). Before, the whole tree recorded the
    # specifier before the first brace, so `crate::{pricing::fee}` was an edge
    # to the crate root and `src/pricing.rs` gained no importer. Plain names
    # in a brace group stay on that group's path, as before.
    #
    # ⚠ An INDENTED `self::`/`super::` path is dropped: inside an inline
    # `mod tests { use super::*; }` it names this file's own module, and read
    # at file scope it resolves one module too high, a false edge. An
    # indented `crate::` path is absolute and kept.
    edges: list[dict] = []
    by_spec: dict[str, dict] = {}

    indented = False

    def emit(spec, names=(), aliases=None, rename=None, glob=False):
        spec = spec.strip()
        if not spec:
            return
        # Checked per emitted path, not per statement: an indented
        # `use {super::*, std::fmt};` starts with a brace, not `super`.
        if indented and spec.split("::", 1)[0] in ("self", "super"):
            return
        edge = by_spec.get(spec)
        if edge is None:
            edge = {"specifier": spec, "names": []}
            edges.append(edge)
            by_spec[spec] = edge
        known = edge["names"]
        known.extend(n for n in names if n not in known)
        if aliases:
            _merge_aliases(edge, aliases)
        if rename and "rename" not in edge:
            edge["rename"] = rename
        if glob:
            edge["glob"] = True

    def single(full):
        # A path written alone: `a::b`, `a::b as c`, `a::*`.
        m = re.match(r"^([\w:]+?)\s+as\s+(\w+)$", full)
        if m:
            path, local = m.group(1).rstrip(":"), m.group(2)
            last = path.rsplit("::", 1)[-1]
            aliases = {local: last} if last != local and local != "_" else None
            emit(path, aliases=aliases, rename=local)
            return
        path = full.strip()
        if path.endswith("*"):
            emit(path[:-1].rstrip(":").strip(), glob=True)
            return
        emit(path.rstrip(":").strip())

    def tree(prefix, text):
        text = text.strip()
        brace = text.find("{")
        if brace == -1:
            single(_rust_join(prefix, text))
            return
        close = text.rfind("}")
        if close < brace:
            return
        group = _rust_join(prefix, text[:brace])
        parts = _rust_split_top(text[brace + 1 : close])
        nested = [p for p in parts if "{" in p or "::" in p]
        plain = [p for p in parts if p not in nested and p != "*"]
        if plain:
            clause = ", ".join(plain)
            emit(group, names=_clean_names(clause), aliases=_clean_aliases(clause))
        if "*" in parts:
            emit(group, glob=True)
        for part in nested:
            tree(group, part)

    for m in _RUST_USE.finditer(content):
        indented = bool(m.group(1))
        tree("", re.sub(r"\s+", " ", _RUST_COMMENT.sub(" ", m.group(2))).strip())
    indented = False
    scan = _RUST_COMMENT.sub(lambda c: re.sub(r"[^\n]", " ", c.group(0)), content)
    for m in _RUST_MOD_DECL.finditer(scan):
        if _rust_has_path_attribute(scan, m.start()):
            continue
        spec = "self::" + m.group(1)
        if spec not in by_spec:
            emit(spec)
            by_spec[spec][RUST_MOD_DECL_KEY] = True
    return edges


def _extract_c_imports(content: str) -> list[dict]:
    return [{"specifier": m.group(1), "names": []} for m in _C_INCLUDE.finditer(content)]


def _extract_asm_imports(content: str) -> list[dict]:
    return [{"specifier": m.group(1), "names": []} for m in _ASM_INCLUDE.finditer(content)]


def _extract_vhdl_imports(content: str) -> list[dict]:
    edges = []
    seen: set[str] = set()
    for m in _VHDL_LIBRARY.finditer(content):
        lib = m.group(1).lower()
        if lib != "work" and lib not in seen:
            seen.add(lib)
            edges.append({"specifier": lib, "names": []})
    for m in _VHDL_USE.finditer(content):
        spec = m.group(1)
        if spec not in seen:
            seen.add(spec)
            edges.append({"specifier": spec, "names": []})
    return edges


def _extract_verilog_imports(content: str) -> list[dict]:
    return [{"specifier": m.group(1), "names": []} for m in _VERILOG_INCLUDE.finditer(content)]


def _extract_ruby_imports(content: str) -> list[dict]:
    return [{"specifier": m.group(1), "names": []} for m in _RUBY_REQUIRE.finditer(content)]


# The key of the one record a C# file's extraction adds beside its `using`
# edges: what `augment_csharp_type_edges` resolves type uses from. Its value is
# ``{"namespaces": [...], "declares": {ns: [Type, ...]}, "partial": {ns: [Type,
# ...]}, "nested": {Outer: [Type, ...]}, "bases": {Outer: [name, ...]}, "uses":
# {Outer: [...]}, "typed": {Outer: [...]}}``, where ``Outer`` is the enclosing
# type (``Outer.Inner`` when nested, ``""`` outside any type). The record has an empty specifier, which resolves to
# nothing, and is marked `wildcard`, so a consumer that matches edges by name
# without resolving them (`wildcard_edge_filter`) skips it as it skips every
# edge that resolves to nothing.
CSHARP_SCOPE_KEY = "csharp_scope"


def _csharp_scope(body: str, structure: Optional[str] = None) -> dict:
    """The namespaces a C# file declares, its types by namespace, and the type names it uses.

    ``body`` has comments, strings and preprocessor lines removed. A
    file-scoped ``namespace A.B;`` covers the whole file; a block namespace
    covers its braces and nests (``namespace A { namespace B {`` is ``A.B``).
    A type declared inside another type is ``nested``: its simple name is not
    a namespace member, and inside its enclosing type it shadows one of the
    same name. Uses are kept by enclosing type for that reason. A type
    parameter (``class Holder<T>``) is no use where it is in scope.

    ``structure`` is ``body`` with every branch of an ``#if`` chain but the
    first blanked, same length: braces and declarations are read from it, so
    the two ``{`` of a type declared once per branch open one scope. Uses are
    read from ``body``, every branch.

    Each open brace keeps the namespace, enclosing type and type parameters in
    effect inside it, so a brace costs the same at any depth. Past
    ``_CSHARP_MAX_NESTING`` named levels a namespace or type opens a plain
    brace: no real file nests that deep, and a name built per level would make
    a deep file cost the square of its depth.
    """
    if structure is None:
        structure = body
    file_ns = ""
    # (kind, namespace, enclosing type, type parameters, named depth) per open
    # brace, each value in effect inside it; dicts below are ordered sets.
    stack: list[tuple[str, str, str, frozenset, int]] = []
    pending: Optional[tuple[str, frozenset]] = None
    namespaces: dict[str, None] = {}
    declares: dict[str, dict[str, None]] = {}
    partial: dict[str, dict[str, None]] = {}
    nested: dict[str, dict[str, None]] = {}
    bases: dict[str, dict[str, None]] = {}
    # (position, enclosing type, type parameters in scope) from there on.
    spans: list[tuple[int, str, frozenset]] = [(0, "", frozenset())]

    def current_ns() -> str:
        return stack[-1][1] if stack else file_ns

    def enclosing() -> str:
        return stack[-1][2] if stack else ""

    def params() -> frozenset:
        return stack[-1][3] if stack else frozenset()

    def depth() -> int:
        return stack[-1][4] if stack else 0

    def push(kind: str, name: str = "", own: frozenset = frozenset()) -> None:
        ns, outer, in_scope, named = current_ns(), enclosing(), params(), depth()
        if kind != "other" and named < _CSHARP_MAX_NESTING:
            named += 1
            if kind == "ns":
                ns = f"{ns}.{name}" if ns else name
            else:
                outer = f"{outer}.{name}" if outer else name
                in_scope = in_scope | own if own else in_scope
        stack.append((kind, ns, outer, in_scope, named))

    def declare(name: str, is_partial: bool = False) -> None:
        outer = enclosing()
        if outer:
            nested.setdefault(outer, {})[name] = None
            return
        declares.setdefault(current_ns(), {})[name] = None
        if is_partial:
            partial.setdefault(current_ns(), {})[name] = None

    for m in _CSHARP_STRUCTURE.finditer(structure):
        ns, ns_end, type_name, delegate_name, punct = m.groups()
        if ns:
            pending = None
            if ns_end == ";":
                file_ns = ns
                full = ns
            else:
                push("ns", ns)
                full = current_ns()
            namespaces[full] = None
        elif type_name:
            if type_name in _CSHARP_NOT_A_TYPE:
                continue
            declare(type_name, structure[max(0, m.start() - 24):m.start()].rstrip().endswith("partial"))
            header = _CSHARP_HEADER.match(structure, m.end())
            own = frozenset(p.split()[-1] for p in (header.group(1) or "").split(",") if p.strip())
            pending = (type_name, own)
            spans.append((m.start(), enclosing(), params() | own))
            _, _, after = header.group(2).partition(":")
            names = re.findall(r"""(?:\A|,)\s*([A-Za-z_][\w.]*)""", re.split(r"""\bwhere\b""", after)[0])
            path = f"{enclosing()}.{type_name}".lstrip(".")
            bases.setdefault(path, {}).update(dict.fromkeys(names))
        elif delegate_name:
            declare(delegate_name)
        elif punct == "{":
            push("type", *pending) if pending else push("other")
            spans.append((m.end(), enclosing(), params()))
            pending = None
        elif punct == "}":
            if stack:
                stack.pop()
            spans.append((m.end(), enclosing(), params()))
            pending = None
        else:  # ";": a record with no body, or a statement
            if pending:
                spans.append((m.end(), enclosing(), params()))
            pending = None
    uses: dict[str, dict[str, None]] = {}
    typed: dict[str, dict[str, None]] = {}
    # A `using` directive and a namespace's own name are no type uses: the
    # first is an edge of its own, the second a declaration. Blanked to the
    # same length, so `spans` still holds.
    code = _CSHARP_USING.sub(lambda u: " " * len(u.group()), body)
    code = _CSHARP_NAMESPACE_NAME.sub(lambda u: " " * len(u.group()), code)
    at = 0
    for m in _CSHARP_TYPE_USE.finditer(code):
        while at + 1 < len(spans) and spans[at + 1][0] <= m.start():
            at += 1
        _, outer, type_params = spans[at]
        segs = m.group(1).split(".")
        if segs[0] in type_params or (len(segs) == 1 and _CSHARP_ASSIGNED.match(code, m.end())):
            continue
        if segs[0] not in typed.get(outer, ()) and (
            _CSHARP_TYPE_BEFORE.search(code, max(0, m.start() - 24), m.start())
            or (len(segs) == 1 and _CSHARP_TYPE_AFTER.match(code, m.end()))
        ):
            typed.setdefault(outer, {})[segs[0]] = None
        # Keep the leading run of upper-case segments: a lower-case one is
        # a member (`Foo.bar`), never a namespace or a type.
        keep = 1
        while keep < len(segs) and keep < _CSHARP_MAX_SEGMENTS and segs[keep][:1].isupper():
            keep += 1
        uses.setdefault(outer, {})[".".join(segs[:keep])] = None
    by_key = {
        "declares": declares, "partial": partial, "nested": nested, "bases": bases, "uses": uses, "typed": typed,
    }
    return {
        "namespaces": list(namespaces),
        **{key: {k: list(v) for k, v in held.items() if v} for key, held in by_key.items()},
    }


def _extract_csharp_imports(content: str) -> list[dict]:
    """A C# file's `using` edges, and the one scope record its type uses resolve from.

    Each `using` directive is an edge as before (`names` its last segment),
    with `global`, `static` and `aliases` kept when written. A C# namespace
    is no folder and a same-namespace use needs no `using`, so these edges
    alone resolve to nothing: `augment_csharp_type_edges` reads the scope
    record (`CSHARP_SCOPE_KEY`) and adds an edge to each file that declares a
    type the file uses.
    """
    body, structure = _csharp_without_directives(_CSHARP_NOISE.sub(" ", content).replace("global::", ""))
    edges = []
    for m in _CSHARP_USING.finditer(body):
        is_global, is_static, alias, qualified = m.groups()
        parts = qualified.rsplit(".", 1)
        names = [parts[-1]] if len(parts) > 1 else []
        edge: dict = {"specifier": qualified, "names": names}
        if is_global:
            edge["global"] = True
        if is_static:
            edge["static"] = True
        if alias:
            edge["aliases"] = {alias: parts[-1]}
        edges.append(edge)
    scope = _csharp_scope(body, structure)
    if scope["uses"] or scope["declares"]:
        edges.append({"specifier": "", "names": [], "wildcard": "*", CSHARP_SCOPE_KEY: scope})
    return edges


def _extract_php_imports(content: str) -> list[dict]:
    edges = []
    for m in _PHP_USE.finditer(content):
        qualified = m.group(1)
        parts = qualified.rsplit("\\", 1)
        names = [parts[-1]] if len(parts) > 1 else []
        edges.append({"specifier": qualified, "names": names})
    # (L-177) A group use matched neither pattern, so the file had no edge to
    # any class it named. Each member is one edge, as `use A\B\C;` is; a body
    # with an item this reader cannot read records nothing, as before.
    for m in _PHP_GROUP_USE.finditer(content):
        prefix = m.group(1)
        members = []
        for part in re.sub(r"//[^\n]*|/\*.*?\*/", " ", m.group(2), flags=re.DOTALL).split(","):
            part = " ".join(part.split())
            if not part:
                continue
            item = _PHP_GROUP_ITEM.match(part)
            if not item:
                members = []
                break
            members.append(item.group(1).strip("\\"))
        for member in members:
            edges.append({"specifier": f"{prefix}\\{member}", "names": [member.rsplit("\\", 1)[-1]]})
    for m in _PHP_REQUIRE.finditer(content):
        edges.append({"specifier": m.group(1), "names": []})
    return edges


def _extract_swift_imports(content: str) -> list[dict]:
    return [{"specifier": m.group(1), "names": []} for m in _SWIFT_IMPORT.finditer(content)]


def _scala_selector_names(body: str) -> tuple[list[str], dict[str, str]]:
    """The names a Scala selector `{...}` imports, or [] when it is not whole (LEDGER L-177).

    The old pattern stopped at the first space or comma, so `import a.b.{C, D}`
    never reached its closing brace and recorded `a.b` with no names, on one
    line or several. `C => _` hides `C`; `_`, `*` and `given ...` select
    everything, which [] already means for the names that are left.
    (L-377) `C => D` and `C as D` also return `{D: C}` as aliases, the
    `{local: imported}` shape every other extractor records (L-360).
    """
    body = re.sub(r"//[^\n]*", " ", body)
    names: list[str] = []
    aliases: dict[str, str] = {}
    for part in body.split(","):
        part = part.strip()
        if not part or part in ("_", "*", "given") or re.match(r"given\s", part):
            continue
        m = _SCALA_SELECTOR.match(part)
        if not m:
            return [], {}
        if m.group(2) != "_":
            names.append(m.group(1))
            if m.group(2) and m.group(2) != m.group(1):
                aliases[m.group(2)] = m.group(1)
    return names, aliases


_SCALA_COMMENT_MARK = re.compile(r"/\*|\*/")


def _scala_comment_end(content: str, start: int, ends: dict[int, int]) -> int:
    """(L-386) Where the nested block comment opened at `start` ends, or -1.

    -1 means it never closes. `ends` remembers every opener this scan settles,
    so a later scan jumps over a closed comment and stops at once on an
    unclosed one. A file of N unclosed `/*` costs one pass, not N: the
    character-by-character walk this replaced took 13 s on 103 KB of XML
    text holding one `/*` a line (review round 3).
    """
    known = ends.get(start)
    if known is not None:
        return known
    stack, j = [start], start + 2
    while True:
        m = _SCALA_COMMENT_MARK.search(content, j)
        if m is None:
            for p in stack:
                ends[p] = -1
            return -1
        p = m.start()
        if m.group() == "/*":
            hit = ends.get(p)
            if hit is None:
                stack.append(p)
                j = p + 2
            elif hit == -1:
                # An unclosed comment inside this one: this one never closes.
                for q in stack:
                    ends[q] = -1
                return -1
            else:
                j = hit
        else:
            ends[stack.pop()] = p + 2
            if not stack:
                return p + 2
            j = p + 2


def _scala_code_only(content: str) -> str:
    """(L-386) Scala source with each comment and string literal replaced by one space.

    A replacement keeps no newline, so a multi-line comment or string cannot
    leave an `import` at the start of a line it did not start. Block
    comments NEST in Scala (`/* a /* b */ still a comment */`), which a
    regex cannot follow: `_JVM_NOISE` stopped at the first `*/` and left the
    rest of the comment as code. A `"` string ends at its closing quote or
    the line's end, a triple-quoted one at the next triple quote; a char literal is `'x'` or a
    short escape (`'\\n'`, `'\\u0041'`); any other `'` (a Scala 2 symbol,
    `'foo`) and a backticked name pass through as code. An XML literal is not
    recognised (L-389).
    """
    out: list[str] = []
    i, n = 0, len(content)
    comment_ends: dict[int, int] = {}
    while i < n:
        nxt = _SCALA_SPECIAL.search(content, i)
        if nxt is None:
            out.append(content[i:])
            break
        if nxt.start() > i:
            out.append(content[i : nxt.start()])
            i = nxt.start()
        ch = content[i]
        two = content[i : i + 2]
        if two == "//":
            j = content.find("\n", i)
            i = n if j == -1 else j
            out.append(" ")
            continue
        if two == "/*":
            j = _scala_comment_end(content, i, comment_ends)
            if j == -1:
                # Never closed: not a comment this scanner can bound (a `/*`
                # inside a string it misread, or XML text). Read the `/` as
                # code and go on, so no import after it is lost (review 2).
                out.append(ch)
                i += 1
                continue
            i = j
            out.append(" ")
            continue
        if content.startswith('"""', i):
            # Unclosed only when no `"""` starts 3 or more characters later,
            # which holds for at most the last 3 quote positions of a file,
            # so this search cannot repeat per opener the way `/*` did.
            j = content.find('"""', i + 3)
            if j == -1:
                out.append(ch)  # never closed: read as code, as above
                i += 1
                continue
            j += 3
            while j < n and content[j] == '"':
                j += 1
            i = j
            out.append(" ")
            continue
        if ch == '"':
            # An interpolated string (`s"..."`, `f"..."`, `raw"..."`) may hold
            # `${...}` with strings of its own; its braces are followed so an
            # inner quote does not end the outer string.
            interpolated = i > 0 and (content[i - 1].isalnum() or content[i - 1] == "_")
            j, braces = i + 1, 0
            while j < n and content[j] != "\n":
                c = content[j]
                if braces:
                    if c == "{":
                        braces += 1
                    elif c == "}":
                        braces -= 1
                    elif c == '"':
                        k = content.find('"', j + 1)
                        if k == -1 or "\n" in content[j:k]:
                            break
                        j = k
                    j += 1
                    continue
                if c == '"':
                    break
                if c == "\\":
                    if content[j + 1 : j + 2] == "\n":
                        break
                    j += 2
                    continue
                if interpolated and content.startswith("${", j):
                    braces, j = 1, j + 2
                    continue
                j += 1
            i = j + 1 if j < n and content[j] == '"' else j
            out.append(" ")
            continue
        if ch == "'":
            if i + 2 < n and content[i + 1] != "\\" and content[i + 2] == "'":
                i += 3
                out.append(" ")
                continue
            if content[i + 1 : i + 2] == "\\":
                j = content.find("'", i + 2, i + 9)
                if j != -1 and "\n" not in content[i:j]:
                    i = j + 1
                    out.append(" ")
                    continue
        if ch == "`":
            j = content.find("`", i + 1)
            if j != -1 and "\n" not in content[i:j]:
                out.append(content[i : j + 1])
                i = j + 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _scala_clause(content: str, raw: str, selector: Optional[str], end: int) -> tuple[dict, int]:
    """One import clause (`a.b.C`, `a.b.{C, D}`, `a.b._`, `a.b.C as D`) and where it ends."""
    spec = raw.rstrip(".").strip()
    plain = False
    if selector is not None:
        names, aliases = _scala_selector_names(selector)
    else:
        names, aliases = [], {}
        if raw.endswith(".") and content.startswith("*", end):
            end += 1  # Scala 3's wildcard `a.b.*` selects no member name.
        bare = _SCALA_BARE_RENAME.match(content, end)
        last = spec.rsplit(".", 1)[1] if "." in spec else None
        if bare and last is not None and last != "given":
            # (L-377) `import a.b.C as D` means `import a.b.{C as D}`,
            # so it is recorded the same way: `as _` hides C and
            # binds nothing, as `{C => _}` does.
            end = bare.end()
            spec, member = spec.rsplit(".", 1)
            names = [] if bare.group(1) == "_" else [member]
            if bare.group(1) not in (member, "_"):
                aliases = {bare.group(1): member}
        elif last is not None and last not in ("_", "given") and not raw.endswith("."):
            # (L-383) `import a.b.C` imports the member C. The specifier
            # keeps C, as Java's and Kotlin's do, because the JVM resolver
            # reads the class path from it; C is its name, so a reader that
            # matches names (a `plan_refactoring` move) sees what it binds.
            names = [last]
            plain = True
    edge = {"specifier": spec, "names": names}
    if plain:
        # The specifier ends in the member; the brace form `a.b.{b}` records
        # the same specifier and names, so only this says which was written.
        edge["member"] = True
    if aliases:
        edge["aliases"] = aliases
    return edge, end


# (L-387) A Scala declaration that shadows a wildcard name: Java's set plus
# `trait` and `type`, which only Scala spells.
_SCALA_DECLARED_TYPE = re.compile(r"""(?<![\w.:$])(?:trait|type)[ \t]+([A-Z][A-Za-z0-9_]*)""")


def _scala_wildcard_package(edge: dict, star: bool, selector: Optional[str]) -> Optional[str]:
    """The package a Scala import clause brings in whole, or None (L-387).

    `a.b._` (Scala 2) is recorded with the specifier `a.b._`, `a.b.*`
    (Scala 3) is a path ending in `.` with a `*` after it (`star`; an
    unclosed `a.b.{C,` also ends in `.` and is no wildcard), and `a.b.{C, _}` has `_` or `*` among the selectors. A `given` selector
    imports instances, not types.
    """
    spec = edge["specifier"]
    if selector is not None:
        items = {s.strip() for s in selector.split(",")}
        return spec if items & {"_", "*"} else None
    if spec.endswith("._"):
        return spec[:-2]
    if star:
        return spec
    return None


def _extract_scala_imports(content: str) -> list[dict]:
    edges = []
    original = content
    content = _scala_code_only(content)
    packages: list[str] = []

    def take(edge, m):
        edges.append(edge)
        star = m.group(1).endswith(".") and m.group(2) is None and content.startswith("*", m.end())
        pkg = _scala_wildcard_package(edge, star, m.group(2))
        if pkg and pkg not in packages:
            packages.append(pkg)

    for m in _SCALA_IMPORT.finditer(content):
        edge, end = _scala_clause(content, m.group(1), m.group(2), m.end())
        take(edge, m)
        # (L-383) Every further clause on the line: `import a.b.C, c.d.E`.
        while (nxt := _SCALA_NEXT_CLAUSE.match(content, end)) is not None:
            edge, end = _scala_clause(content, nxt.group(1), nxt.group(2), nxt.end())
            take(edge, nxt)
    # (L-387) The wildcard and same-package edges Java and Kotlin already
    # had (#1375, #1377). Chained `package a` / `package b` clauses make one
    # package, `a.b`. The raw `a.b._` edge above is kept: it resolves to
    # nothing, as before, and a reader of written lines still sees it.
    body = _JVM_NOISE.sub(" ", original)
    own = [m.group(1).replace("`", "") for m in _JVM_PACKAGE.finditer(body)]
    own_package = ".".join(own) if own else None
    declared = [{"names": _SCALA_DECLARED_TYPE.findall(body)}]
    edges.extend(_jvm_wildcard_edges(original, edges + declared, own_package, packages))
    return edges


def _haskell_statement(content: str, pos: int) -> str:
    """The rest of a Haskell import from *pos*: its line and the indented lines under it.

    A line that starts in column 0 begins the next declaration (the layout
    rule), so the read stops there and never walks past the import block.
    """
    end = content.find("\n", pos)
    if end == -1:
        return content[pos:]
    lines = [content[pos:end]]
    size = len(content)
    while end < size:
        nxt = content.find("\n", end + 1)
        if nxt == -1:
            nxt = size
        line = content[end + 1:nxt].rstrip("\r")
        if line.strip() and not line[:1].isspace():
            break
        lines.append(line)
        end = nxt
    return "\n".join(lines)


def _haskell_list_names(rest: str) -> list[str]:
    """The names an import list `(c, T(..), (<>))` brings in, or [] (LEDGER L-177).

    The extractor read the module and nothing after it, so every Haskell edge
    had no names. `hiding (...)` imports everything but the list, which []
    already means. A list that never closes, or an item this reader cannot
    read, records [], as before.
    """
    rest = re.sub(r"--+(?![!#$%&*+./<=>?@\\^|~:])[^\n]*", " ", rest)
    head = _HASKELL_LIST_HEAD.match(rest)
    if not head or head.group(1):
        return []
    depth, start, items = 1, head.end(), []
    for i in range(head.end(), len(rest)):
        ch = rest[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                items.append(rest[start:i])
                break
        elif ch == "," and depth == 1:
            items.append(rest[start:i])
            start = i + 1
    else:
        return []
    names: list[str] = []
    for item in items:
        item = re.sub(r"^(?:type|pattern)\s+", "", item.strip())
        if not item:
            continue
        if item.startswith("("):
            op = item[1:].split(")", 1)[0].strip()
            if not _HASKELL_OPERATOR.match(op) or item.split(")", 1)[1].strip():
                return []
            names.append(op)
            continue
        m = re.match(r"([\w']+)\s*(\(.*\))?$", item, re.DOTALL)
        if not m:
            return []
        names.append(m.group(1))
    return names


def _extract_haskell_imports(content: str) -> list[dict]:
    return [
        {"specifier": m.group(1), "names": _haskell_list_names(_haskell_statement(content, m.end()))}
        for m in _HASKELL_IMPORT.finditer(content)
    ]


def _extract_gleam_imports(content: str) -> list[dict]:
    """Extract Gleam import statements.

    Handles:
        import gleam/io
        import gleam/option.{type Option, None, Some}
        import holmes_msg as msg
        import webse/config_types.{type Config, Config}

    ``names`` are the unqualified imports from the ``.{...}`` clause with the
    ``type `` prefix stripped and ``X as Y`` reduced to the original name
    (both handled by :func:`_clean_names`). Gleam forbids duplicate imports
    of the same module, so first-wins dedup is sufficient.
    """
    edges: list[dict] = []
    seen: set[str] = set()
    for m in _GLEAM_IMPORT.finditer(content):
        specifier, names_raw = m.group(1), m.group(2)
        if specifier in seen:
            continue
        seen.add(specifier)
        names = _clean_names(names_raw) if names_raw else []
        edge = {"specifier": specifier, "names": names}
        aliases = _clean_aliases(names_raw) if names_raw else {}
        if aliases:
            edge["aliases"] = aliases  # (L-360)
        edges.append(edge)
    return edges


# Dart: import 'package:flutter/material.dart' / import 'dart:async' / import './foo.dart'
_DART_IMPORT = re.compile(
    r"""^\s*(?:import|export)\s+['"]([^'"]+)['"]""", re.MULTILINE
)


# (L-177) What may follow a Dart URI up to its `;`: a prefix, `show`/`hide`
# combinators and configurable-import conditions, on any number of lines.
# ⚠⚠ Every keyword and every name ends on `\b`. Without it `\w+` could stop
# inside a word and let the next keyword start there (`0deferred` read as `0`
# then `deferred`), so a clause had exponentially many readings and a line of
# `as 0deferred as 0deferred ...` with no `;` backtracked through all of them
# (CodeQL on the L-177 PR; 18 repeats took 0.35 s and each 2 more took 4x).
_DART_CLAUSE = re.compile(
    r"""((?:\s*\b(?:deferred\s+)?as\s+\w+\b"""
    r"""|\s*\b(?:show|hide)\s+\w+\b(?:\s*,\s*\w+\b)*"""
    r"""|\s*\bif\s*\([^()]*\)\s*['"][^'"]*['"])*)\s*;"""
)
_DART_SHOW = re.compile(r"""\bshow\s+(\w+(?:\s*,\s*\w+)*)""")


def _dart_shown_names(content: str, pos: int) -> list[str]:
    """The names a Dart `show` combinator lists, or [] (LEDGER L-177).

    The extractor read the URI and nothing after it, so `import 'a.dart'
    show C, D;` recorded no names, on one line or several. Without `show` the
    import takes everything (`hide` included), which [] already means; a
    clause that does not reach its `;` in this shape records [], as before.
    """
    m = _DART_CLAUSE.match(content, pos)
    if not m:
        return []
    names: list[str] = []
    for shown in _DART_SHOW.findall(m.group(1)):
        names.extend(n.strip() for n in shown.split(",") if n.strip())
    return names


def _extract_dart_imports(content: str) -> list[dict]:
    return [
        {"specifier": m.group(1), "names": _dart_shown_names(content, m.end())}
        for m in _DART_IMPORT.finditer(content)
    ]


# SQL/dbt: {{ ref('model_name') }} and {{ source('source', 'table') }}
_DBT_REF = re.compile(
    r"""\{\{[\s-]*ref\s*\(\s*['"]([^'"]+)['"]\s*(?:,\s*v\s*=\s*\d+\s*)?\)\s*[\s-]*\}\}"""
)
_DBT_SOURCE = re.compile(
    r"""\{\{[\s-]*source\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*\)\s*[\s-]*\}\}"""
)


def _extract_sql_dbt_imports(content: str) -> list[dict]:
    """Extract dbt ref() and source() calls as import edges."""
    edges = []
    seen: set[str] = set()

    for m in _DBT_REF.finditer(content):
        model_name = m.group(1)
        if model_name not in seen:
            seen.add(model_name)
            edges.append({"specifier": model_name, "names": []})

    for m in _DBT_SOURCE.finditer(content):
        source_name = m.group(1)
        table_name = m.group(2)
        specifier = f"source:{source_name}.{table_name}"
        if specifier not in seen:
            seen.add(specifier)
            edges.append({"specifier": specifier, "names": []})

    return edges


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Vue <template> component extraction
# ---------------------------------------------------------------------------

_VUE_TEMPLATE_BLOCK = re.compile(r"<template\b[^>]*>(.*)</template>", re.DOTALL)

_VUE_TEMPLATE_COMPONENT = re.compile(
    r"""<(?P<tag>[A-Z][\w]*|[a-z]+-[\w-]+)[\s/>]""",
    re.MULTILINE,
)

# Svelte has no <template> wrapper, so component-usage scanning runs over the
# whole file — but the <script> block is TypeScript, where generics like
# `identity<T>()`, `Array<Item>`, `Writable<AppState>` would be misread as
# `<T>` / `<Item>` / `<AppState>` component tags.  Strip <script>/<style> block
# *contents* before the tag scan (their tag names are HTML-standard and filtered
# anyway; only the inner text produces false positives).
_SVELTE_SCRIPT_STYLE_BLOCK = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1\s*>",
    re.DOTALL | re.IGNORECASE,
)

_HTML_STANDARD_ELEMENTS = frozenset({
    # HTML5 elements
    "a", "abbr", "address", "area", "article", "aside", "audio",
    "b", "base", "bdi", "bdo", "blockquote", "body", "br", "button",
    "canvas", "caption", "cite", "code", "col", "colgroup",
    "data", "datalist", "dd", "del", "details", "dfn", "dialog", "div", "dl", "dt",
    "em", "embed",
    "fieldset", "figcaption", "figure", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "hgroup", "hr", "html",
    "i", "iframe", "img", "input", "ins",
    "kbd",
    "label", "legend", "li", "link",
    "main", "map", "mark", "menu", "meta", "meter",
    "nav", "noscript",
    "object", "ol", "optgroup", "option", "output",
    "p", "param", "picture", "pre", "progress",
    "q",
    "rp", "rt", "ruby",
    "s", "samp", "script", "search", "section", "select", "slot", "small", "source", "span",
    "strong", "style", "sub", "summary", "sup",
    "table", "tbody", "td", "template", "textarea", "tfoot", "th", "thead", "time", "title", "tr", "track",
    "u", "ul",
    "var", "video",
    "wbr",
    # SVG elements
    "svg", "path", "circle", "rect", "line", "g", "defs", "use", "text",
    "polygon", "polyline", "ellipse", "image", "mask", "pattern",
    # Vue built-in elements
    "transition", "transition-group", "keep-alive", "teleport", "suspense", "component",
})


def _kebab_to_pascal(name: str) -> str:
    """Convert kebab-case to PascalCase: 'user-table' → 'UserTable'."""
    return "".join(part.capitalize() for part in name.split("-"))


def _extract_vue_template_components(content: str) -> list[str]:
    """Extract component names used in Vue <template> blocks."""
    m = _VUE_TEMPLATE_BLOCK.search(content)
    if not m:
        return []
    template = m.group(1)

    components: set[str] = set()
    for cm in _VUE_TEMPLATE_COMPONENT.finditer(template):
        tag = cm.group("tag")
        # Normalize to lowercase for HTML check
        if tag.lower() not in _HTML_STANDARD_ELEMENTS:
            components.add(tag)
    return sorted(components)


def _extract_astro_template_components(content: str) -> list[str]:
    """Extract component tags from Astro template content."""
    template = mask_html_comments_keep_offsets(content)

    components: set[str] = set()
    for cm in _VUE_TEMPLATE_COMPONENT.finditer(template):
        tag = cm.group("tag")
        if tag.lower() in _HTML_STANDARD_ELEMENTS:
            continue
        components.add(_kebab_to_pascal(tag) if "-" in tag else tag)
    return sorted(components)


def _extract_vue_imports(content: str) -> list[dict]:
    """Extract imports from Vue SFC: script imports + template component usage."""
    edges = _extract_js_imports(content)

    template_components = _extract_vue_template_components(content)
    if not template_components:
        return edges

    # Collect already-imported names from <script> for dedup
    imported_names: set[str] = set()
    for edge in edges:
        imported_names.update(edge["names"])

    for component in template_components:
        # Check if already imported (PascalCase or kebab→PascalCase)
        pascal = _kebab_to_pascal(component) if "-" in component else component
        if component in imported_names or pascal in imported_names:
            continue
        # Synthetic import edge for template-only component usage
        edges.append({"specifier": pascal, "names": [pascal]})

    return edges


# ASP.NET Web Forms directives: codebehind, master page, registered controls.
# A `%` may appear in a value (`Title="50% off"`); stopping at the next `<%`
# keeps an unclosed directive from scanning to the end of the file.
#
# Both patterns are anchored so a long run of name characters is read ONCE
# (review of #1012). Without the `\b`, the directive name and the body both
# match word characters, so an unclosed `<%@aaaa...` was split at every
# position; without the lookbehind, the attribute name was retried from every
# character of the run. Each is one C call that no parse budget interrupts:
# 100 KB of `a` took minutes.
_ASPX_DIRECTIVE = re.compile(r"<%@\s*(\w+)\b((?:[^%<]|%(?!>)|<(?!%))*)%>", re.DOTALL)
# ASP.NET's parser takes a double-quoted, single-quoted or unquoted value. An
# unquoted one must end at a delimiter, so `Title= CodeFile="x"` does not read
# `CodeFile` as Title's value; in a tag it also stops at the `/` of `/>`, while
# a directive value may be a path.
_ASPX_VALUE = r"""(?:"([^"]*)"|'([^']*)'|([^\s"'<>%=]+)(?=\s|$))"""
_ASPX_TAG_VALUE = r"""(?:"([^"]*)"|'([^']*)'|([^\s"'<>%=/]+)(?=[\s/>]|$))"""
_ASPX_ATTR = re.compile(r"(?<![\w:.\-])(\w[\w:.\-]*)\s*=\s*" + _ASPX_VALUE)


def _aspx_attr_pairs(pattern: re.Pattern, text: str):
    """(name, value) for each match of an attribute pattern ending in `_ASPX_VALUE`."""
    for name, dq, sq, bare in pattern.findall(text):
        yield name, dq or sq or bare

_ASPX_MARKUP_SUFFIXES = (".aspx", ".ascx", ".master", ".asax", ".ashx", ".asmx")

# The generated `X.aspx.designer.cs` half of the partial codebehind class; the
# directive names only `X.aspx.cs`, so the designer file needs its own edge.
_ASPX_DESIGNER_SUFFIX = ".designer.cs"


@functools.lru_cache(maxsize=2)
def _lowercase_paths_cached(source_files: frozenset) -> dict:
    return {f.lower(): f for f in sorted(source_files)}


def _lowercase_paths(source_files) -> dict:
    if isinstance(source_files, frozenset):
        return _lowercase_paths_cached(source_files)
    return {f.lower(): f for f in sorted(source_files)}

def _aspx_tags(content: str):
    """Yield each `<...>` tag, which may span lines.

    An inline `<%...%>` inside an attribute is skipped whole so its `%>` does not
    end the tag. A scanner, not a regex: every regex form backtracks
    super-linearly on unclosed or chained `<%` blocks.
    """
    i = 0
    while (start := content.find("<", i)) >= 0:
        j = start + 1
        while True:
            gt = content.find(">", j)
            if gt < 0:
                return
            block = content.find("<%", j, gt)
            if block < 0:
                yield content[start:gt + 1]
                i = gt + 1
                break
            close = content.find("%>", block + 2)
            if close < 0:
                return
            j = close + 2


_ASPX_TAG_ATTR = re.compile(r"(?<![\w:.\-])(\w[\w:.\-]*)\s*=\s*" + _ASPX_TAG_VALUE)
# The whole attribute name: `data-onclick="Foo"` names no server handler.
_ASPX_EVENT_NAME = re.compile(r"on[a-z]+", re.IGNORECASE)


def _without_inline_blocks(text: str) -> str:
    """`text` with each closed `<%...%>` replaced by a space; a scan, so linear."""
    parts: list[str] = []
    i = 0
    while (start := text.find("<%", i)) >= 0:
        close = text.find("%>", start + 2)
        if close < 0:
            break
        parts.append(text[i:start])
        parts.append(" ")
        i = close + 2
    parts.append(text[i:])
    return "".join(parts)


def _aspx_tag_attrs(raw: str) -> list[tuple[str, str]]:
    """(name, value) for each attribute of one tag, left to right.

    One pass consumes each quoted value whole, so `ToolTip="use OnClick=X"`
    names no handler and opens no `runat` gate. Inline blocks are blanked first:
    their quotes (`Text="<%# Eval("Id") %>"`) would otherwise shift the pass.
    """
    return list(_aspx_attr_pairs(_ASPX_TAG_ATTR, _without_inline_blocks(raw)))


def _aspx_runat_server(attrs: list[tuple[str, str]]) -> bool:
    return any(n.lower() == "runat" and v.lower() == "server" for n, v in attrs)


# OnClient* handlers are JavaScript, not codebehind methods.
_ASPX_CLIENT_EVENT_PREFIX = "onclient"
# Bare method names only; databound expressions are not handler references.
_ASPX_HANDLER_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# AutoEventWireup lifecycle methods, deliberately NOT emitted as edges: without
# checking the codebehind defines them, they add phantom references (matched by
# name repo-wide) that make dead code look alive.
_ASPX_LIFECYCLE_METHODS = (
    "Page_PreInit", "Page_Init", "Page_InitComplete", "Page_PreLoad",
    "Page_Load", "Page_LoadComplete", "Page_DataBind", "Page_PreRender",
    "Page_PreRenderComplete", "Page_SaveStateComplete", "Page_Unload",
    "Page_Error", "Page_AbortTransaction", "Page_CommitTransaction",
)


def _aspx_handler_names(content: str) -> list[str]:
    """Codebehind method names from `On*=` attributes on `runat="server"` tags."""
    found: list[str] = []
    seen: set[str] = set()
    for raw in _aspx_tags(content):
        attrs = _aspx_tag_attrs(raw)
        if not _aspx_runat_server(attrs):
            continue
        for attr_name, value in attrs:
            if not _ASPX_EVENT_NAME.fullmatch(attr_name):
                continue
            if attr_name.lower().startswith(_ASPX_CLIENT_EVENT_PREFIX):
                continue
            value = value.strip()
            if not _ASPX_HANDLER_NAME.match(value) or value in seen:
                continue
            seen.add(value)
            found.append(value)
    return found


def _extract_aspx_imports(content: str) -> list[dict]:
    """Extract dependency edges from Web Forms directives and server-control handlers.

    `Inherits=` is a class name, so it rides in `names` on the codebehind edge.
    """
    edges: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def _add(spec: str, names: list[str], **extra) -> None:
        spec = (spec or "").strip()
        if not spec:
            return
        # `~/` is the ASP.NET application root.
        if spec.startswith("~/"):
            spec = spec[2:]
        key = (spec, ",".join(names))
        if key in seen:
            return
        seen.add(key)
        edge = {"specifier": spec, "names": [n for n in names if n]}
        edge.update(extra)
        edges.append(edge)

    handlers = None  # sorted handler names, found once
    for m in _ASPX_DIRECTIVE.finditer(content):
        name = m.group(1).lower()
        attrs = {k.lower(): v for k, v in _aspx_attr_pairs(_ASPX_ATTR, m.group(2))}

        if name in ("page", "control", "master", "application", "webservice", "webhandler"):
            code = attrs.get("codebehind") or attrs.get("codefile") or attrs.get("src")
            if code:
                _add(code, [attrs.get("inherits", "")])
                # Emitted unconditionally; a missing designer file just won't resolve.
                if code.lower().endswith(".cs"):
                    _add(
                        code[: -len(".cs")] + _ASPX_DESIGNER_SUFFIX,
                        [attrs.get("inherits", "")],
                        aspx_binding="designer_partial",
                    )
                # Handler names on a separate edge to the codebehind file, so
                # check_references sees them without mixing into the Inherits edge.
                # ONE such edge per file, on its first code directive: a page has
                # one codebehind, and an edge per directive made the output
                # directives x handlers (a 462 KB page produced 80 million names
                # and 681 MB of edges; review of #1012).
                if handlers is None:
                    handlers = sorted(_aspx_handler_names(content))
                    if handlers:
                        _add(code, handlers, aspx_binding="markup_event")
            master = attrs.get("masterpagefile")
            if master:
                _add(master, [])
        elif name == "register":
            src = attrs.get("src")
            if src:
                _add(src, [attrs.get("tagname", "")])
        elif name == "import":
            ns = attrs.get("namespace")
            if ns:
                edges.append({"specifier": ns, "names": [ns]})

    return edges


_XAML_SUFFIX = ".xaml"
# A C# code-behind sits beside its view as `<view>.xaml.cs`. A VB code-behind
# (`.xaml.vb`) is not linked: an edge per language doubles every name match in
# the reference tools, and the extractor cannot see which file exists.
_XAML_CODE_BEHIND_SUFFIX = ".cs"
_XAML_CLASS = re.compile(r"""\bx:Class\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_XML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
# An event attribute, by its last dotted segment (`Click`, `TextChanged`,
# `Mouse.MouseDown`, `PreviewKeyDown`, MAUI's `Clicked`). XAML has no marker for
# an event, so the name's ending is the evidence; `Handler` is an EventSetter's.
_XAML_EVENT_ATTR = re.compile(
    r"(?:[A-Z]\w*)?(?:Click|Clicked|Changed|Changing|Loaded|Unloaded|Loading|"
    r"Opened|Opening|Closed|Closing|Checked|Unchecked|Indeterminate|Pressed|"
    r"Released|Tapped|Holding|Entered|Exited|Enter|Leave|Down|Up|Move|Moved|"
    r"Wheel|Drop|Over|Executed|Activated|Deactivated|Focus|Focused|Unfocused|"
    r"Completed|Started|Requested|Initialized|Invoked|Toggled|Selected|"
    r"Unselected|Scroll|Scrolled|Expanded|Collapsed|Appearing|Disappearing|"
    r"Input|Navigated|Navigating|Rendered|Updated|Error|Failed)|Handler"
)
# Boolean and capability properties that end like an event (`IsChecked`,
# `IsSelected`, `CanContentScroll`, `AllowDrop`).
_XAML_PROPERTY_PREFIXES = ("Is", "Can", "Has", "Allow")
# A value no method can carry; a Binding's `NotifyOnSourceUpdated="True"` ends
# like an event.
_XAML_LITERALS = frozenset({"true", "false"})


def _xaml_handler_names(content: str) -> list[str]:
    """Method names wired to event attributes in XAML markup.

    Only an event-shaped attribute names a handler, the Web Forms rule
    (`_aspx_handler_names` reads `On*=` only): a layout value
    (`HorizontalAlignment="Center"`) or button text (`Content="OK"`) would
    otherwise ride on the edge as an imported name, and `find_references`,
    `check_references` and `get_tectonic_map` match edge names repo-wide.
    Namespaced attributes, markup extensions (`{Binding X}`) and commented-out
    elements name nothing.
    """
    found: list[str] = []
    seen: set[str] = set()
    for raw in _aspx_tags(_XML_COMMENT.sub(" ", content)):
        if raw.startswith(("</", "<?", "<!")):
            continue
        for attr_name, value in _aspx_attr_pairs(_ASPX_TAG_ATTR, raw):
            if ":" in attr_name:
                continue
            event = attr_name.rsplit(".", 1)[-1]
            if event.startswith(_XAML_PROPERTY_PREFIXES) or not _XAML_EVENT_ATTR.fullmatch(event):
                continue
            value = value.strip()
            if (not _ASPX_HANDLER_NAME.match(value) or value.lower() in _XAML_LITERALS
                    or value in seen):
                continue
            seen.add(value)
            found.append(value)
    return found


def _extract_xaml_imports(content: str, file_path: str) -> list[dict]:
    """An edge from a XAML view to its code-behind, carrying the class and handler names (L-202).

    Only a view with `x:Class` has a code-behind; a resource dictionary or an
    `App.xaml` without one gets no edge. The names are what keep markup-wired
    handlers off the dead-code lists, the Web Forms `markup_event` edge's twin.
    """
    m = _XAML_CLASS.search(content)
    if not m:
        return []
    cls = (m.group(1) or m.group(2) or "").strip().rsplit(".", 1)[-1]
    names = sorted({cls, *_xaml_handler_names(content)} - {""})
    base = posixpath.basename(file_path.replace("\\", "/"))
    return [{"specifier": base + _XAML_CODE_BEHIND_SUFFIX, "names": names,
             "xaml_binding": "code_behind"}]


def _extract_astro_imports(content: str) -> list[dict]:
    """Extract imports from Astro frontmatter + synthetic template usage edges."""
    frontmatter, template_body, _, _ = split_astro_frontmatter(content)
    edges = _extract_js_imports(frontmatter) if frontmatter is not None else []

    template_components = _extract_astro_template_components(template_body)
    if not template_components:
        return edges

    imported_names: set[str] = set()
    for edge in edges:
        imported_names.update(edge.get("names", []))

    for component in template_components:
        if component in imported_names:
            continue
        edges.append({"specifier": component, "names": [component]})

    deduped: list[dict] = []
    seen_keys: set[tuple[Optional[str], tuple[str, ...]]] = set()
    for edge in edges:
        key = (
            edge.get("specifier"),
            tuple(edge.get("names", [])),
        )
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(edge)
    return deduped


def _extract_svelte_imports(content: str) -> list[dict]:
    """Extract imports from a Svelte SFC: <script> ESM imports + template usage.

    Svelte has no frontmatter fence or <template> wrapper — imports live in the
    <script> block and components are used directly in markup. The ESM import scan
    runs over the whole file (the JS import regexes only match import statements).
    The component-tag scan runs over the markup with <script>/<style> block bodies
    stripped, so TypeScript generics (`identity<T>`, `Array<Item>`) aren't misread
    as component tags. Mirrors _extract_astro_imports (mask HTML comments,
    PascalCase component tags, dedupe).
    """
    edges = _extract_js_imports(content)

    markup = _SVELTE_SCRIPT_STYLE_BLOCK.sub("", content)
    template_components = _extract_astro_template_components(markup)
    if not template_components:
        return edges

    imported_names: set[str] = set()
    for edge in edges:
        imported_names.update(edge.get("names", []))

    for component in template_components:
        if component in imported_names:
            continue
        edges.append({"specifier": component, "names": [component]})

    deduped: list[dict] = []
    seen_keys: set[tuple[Optional[str], tuple[str, ...]]] = set()
    for edge in edges:
        key = (
            edge.get("specifier"),
            tuple(edge.get("names", [])),
        )
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(edge)
    return deduped


# ---------------------------------------------------------------------------
# Racket
# ---------------------------------------------------------------------------
# `(require ...)` nests arbitrarily -- (only-in ...), (prefix-in ...),
# (rename-in ...), (for-syntax ...) -- so a flat regex cannot read it. This is a
# minimal balanced reader over the require form only; it never parses the whole
# file, so it stays as cheap as the regex extractors around it.

#: `\b` after `require` also matched `(require-syntax ...)` (`-` is a word
#: boundary), which is a different form; the lookahead demands a delimiter.
#: Wrappers that carry the real module path deeper inside.
_RACKET_REQUIRE_UNWRAP = frozenset({
    "for-syntax", "for-template", "for-label", "for-meta", "combine-in",
})


def _racket_atom_specifier(node: str) -> Optional[str]:
    """A bare module path or a `"string"` path; None for anything else.

    `"."` and `".."` are the submod spellings for THIS module and its
    enclosing module, never a file.
    """
    if node.startswith('"'):
        node = node[1:-1]
    if node.startswith("#") or node in ("", ".", ".."):
        return None
    return node


def _racket_edges(node) -> list[tuple[str, list[str]]]:
    """Every (module path, imported names) pair a require sub-form carries.

    ⚠ Plural on purpose. The wrappers -- `for-syntax`, `for-template`,
    `for-label`, `for-meta`, `combine-in` -- take ANY number of module paths,
    and a reducer that returned one string kept the first and dropped the
    rest: `(for-syntax racket/base "private/helpers.rkt")` recorded
    `racket/base` and lost the local file, and `(for-meta 1 "m.rkt")` recorded
    the phase level `1` as a module path. 166 multi-path wrappers in the
    distribution's pkgs; a phase-1 helper's only importer is usually one of
    them, so it read as dead.

    Names are reduced to their SOURCE-side spelling: `(rename-in m [f g])`
    yields `f`, the name at the definition site, which is what makes the edge
    point at a real symbol -- the reduction :func:`_clean_names` applies to
    `import {a as b}` and Gleam's `X as Y` for every other language here.
    """
    if isinstance(node, str):
        spec = _racket_atom_specifier(node)
        return [(spec, [])] if spec else []
    if not node:
        return []
    head = node[0] if isinstance(node[0], str) else ""
    if head == "submod":
        # `(submod "." test)` / `(submod ".." x)` name a submodule of THIS
        # file; `(submod "other.rkt" sub)` names a submodule of ANOTHER file,
        # which is a dependency on that file.
        if len(node) >= 2 and isinstance(node[1], str):
            spec = _racket_atom_specifier(node[1])
            return [(spec, [])] if spec else []
        return []
    if head in ("file", "lib", "planet", "quote"):
        return _racket_edges(node[1]) if len(node) >= 2 else []
    if head in _RACKET_REQUIRE_UNWRAP:
        # `(for-meta 1 a b)`: the first argument is a phase level, not a path.
        rest = node[2:] if head == "for-meta" else node[1:]
        out: list[tuple[str, list[str]]] = []
        for sub in rest:
            out.extend(_racket_edges(sub))
        return out
    if head in ("only-in", "rename-in", "prefix-in", "except-in", "relative-in"):
        idx = 2 if head == "prefix-in" else 1
        if len(node) <= idx:
            return []
        inner = _racket_edges(node[idx])
        if not inner:
            return []
        spec, names = inner[0]
        if head == "only-in":
            names = list(names)
            for item in node[2:]:
                if isinstance(item, str):
                    names.append(item)
                elif item and isinstance(item[0], str):
                    names.append(item[0])
        elif head == "rename-in":
            names = list(names) + [
                p[0] for p in node[2:] if isinstance(p, list) and p and isinstance(p[0], str)
            ]
        return [(spec, names)] + inner[1:]
    return []


#: Node types under which a `(require ...)` is DATA, not a require of this
#: file: quoted and syntax-quoted forms (macro templates, `eval` payloads),
#: comments (`#;` above all), and a span the reader could not read.
_RACKET_NOT_CODE = frozenset({
    "quote", "quasiquote", "syntax", "quasisyntax",
    "comment", "block_comment", "sexp_comment", "ERROR",
})


def _racket_datum(node):
    """The nested-list-of-strings view `_racket_edges` consumes: atoms are
    their source text (a string path keeps its quotes), lists are lists."""
    if node.type == "list":
        return [_racket_datum(c) for c in node.children
                if c.type not in ("comment", "block_comment", "sexp_comment", "dot")]
    return node.text.decode("utf-8", "replace")


def _extract_racket_imports(content: str, repo: Optional[str] = None) -> list[dict]:
    """Extract Racket `(require ...)` edges, read by ``racket_reader.py``.

    Handles bare collection paths, string paths, `(submod "file" sub)`, and
    the `only-in` / `rename-in` / `prefix-in` / `except-in` / `for-syntax` /
    `for-meta` / `combine-in` wrappers, each of which may carry several
    module paths. `(submod "." test)` is deliberately skipped -- it names a
    submodule of the same file, not another file.

    ⚠ One reader. This used to carry its own comment-stripper and form reader
    and find `(require` by regex, which matched inside `#;` comments, `#'`
    syntax templates, quasiquoted `eval` payloads and here-strings: measured
    over 2,489 files, 131 "requires" the files do not make and none missed.
    Now the `#lang` tier decides the reader mode (so a project's own at-exp
    lang needs `repo`, the same way the walker does), a `require` is a list
    whose head is that symbol at any depth of CODE, and a document-tier
    file contributes no edges -- a reader it does not have cannot say where
    the Racket in it is.
    """
    from .extractor import _racket_command_char, _racket_tier   # lazy: the cycle runs the other way
    from .racket_reader import read_racket

    source = content.encode("utf-8", "surrogatepass")
    tier, written = _racket_tier(source, repo)
    if tier == "text":
        return []
    tree = read_racket(source, at_exp=(tier == "at-exp"),
                       command_char=_racket_command_char(written, repo))
    edges: list[dict] = []
    seen: set[tuple] = set()
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in _RACKET_NOT_CODE:
            continue
        if node.type == "list":
            kids = [c for c in node.children if c.type not in ("comment", "block_comment", "sexp_comment")]
            if kids and kids[0].type == "symbol" and kids[0].text == b"require":
                for item in kids[1:]:
                    for spec, names in _racket_edges(_racket_datum(item)):
                        key = (spec, tuple(names))
                        if key in seen:
                            continue
                        seen.add(key)
                        edges.append({"specifier": spec, "names": names})
        stack.extend(reversed(node.children))
    return edges


# `(define collection "name")` or `(define collection 'multi)` in an info.rkt.
_RACKET_INFO_COLLECTION_RE = re.compile(
    r"\(define\s+collection\s+(?:\"([^\"]+)\"|'multi\b|\(quote\s+multi\))"
)
_racket_collection_cache: dict[tuple, dict[str, list[str]]] = {}


def build_racket_collection_map(source_root: str, source_files) -> dict[str, list[str]]:
    """Collection name -> root-relative directories, from every `info.rkt`.

    ⚠ A Racket collection path names a DIRECTORY that `info.rkt` declares,
    not a path in the repo. In the layout the packaging docs prescribe --
    `foo-lib/info.rkt` holding `(define collection "foo")` -- `(require
    foo/bar)` means `foo-lib/bar.rkt`, and there is no way to know that
    without reading the file. Measured before this existed: **splitflap, 0 of
    70 require edges resolved**; congame, 147 own-collection specifiers
    unresolved. Every library file read as dead. This is the PSR-4 shape
    (:func:`build_psr4_map`), where `composer.json` maps a namespace prefix
    to a directory.

    A `'multi` package makes every subdirectory a collection named after
    itself. ⚠ Several directories may declare the SAME collection -- Racket
    splices them (`congame-cli`, `congame-core` and `congame-doc` all declare
    `"congame"`) -- so the value is a LIST, in discovery order.

    Cached per (source_root, info.rkt set); the set is part of the key so an
    added package is seen without a restart.
    """
    infos = tuple(sorted(
        p for p in source_files if p == "info.rkt" or p.endswith("/info.rkt")
    ))
    key = (source_root, infos)
    cached = _racket_collection_cache.get(key)
    if cached is not None:
        return cached
    mapping: dict[str, list[str]] = {}
    for info in infos:
        if (on_disk := join_local(source_root, info)) is None:
            continue
        try:
            with open(on_disk, encoding="utf-8", errors="replace") as fh:
                text = fh.read(65536)
        except OSError:
            logger.debug("info.rkt unreadable: %s", info, exc_info=True)
            continue
        m = _RACKET_INFO_COLLECTION_RE.search(text)
        if not m:
            continue
        d = posixpath.dirname(info)
        if m.group(1):
            dirs = mapping.setdefault(m.group(1), [])
            if d not in dirs:
                dirs.append(d)
        else:
            prefix = d + "/" if d else ""
            for f in source_files:
                if not (f.startswith(prefix) and f.endswith(_RACKET_EXTENSIONS)):
                    continue
                rest = f[len(prefix):]
                if "/" not in rest:
                    continue
                sub = rest.split("/", 1)[0]
                sub_dir = posixpath.join(d, sub) if d else sub
                dirs = mapping.setdefault(sub, [])
                if sub_dir not in dirs:
                    dirs.append(sub_dir)
    _racket_collection_cache[key] = mapping
    return mapping


def augment_racket_collection_edges(imports: dict, source_root: str, source_files) -> int:
    """Add a root-relative file edge beside each collection-path require.

    `(require splitflap/constructs)` from `splitflap-lib/main.rkt` keeps its
    edge to the specifier `splitflap/constructs` -- which resolves to nothing,
    and every consumer already skips an unresolved edge -- and gains one to
    `splitflap-lib/constructs.rkt`, which `resolve_specifier` matches
    directly. A bare collection name (`(require splitflap)`) names the
    collection's `main.rkt`. Same shape as #550: the edge is ADDED at the
    index, so the 26 `resolve_specifier` call sites keep their single-target
    contract and nothing threads a map through them.

    Idempotent: an edge already present is not added twice, so running at
    every `CodeIndex` construction (index time AND load time) is safe.
    Returns the number of edges added.
    """
    if not imports:
        return 0
    cmap = build_racket_collection_map(source_root, source_files)
    if not cmap:
        return 0
    added = 0
    for importer, edges in imports.items():
        if not importer.endswith(_RACKET_EXTENSIONS) or not edges:
            continue
        present = {e.get("specifier") for e in edges}
        new: list[dict] = []
        for e in edges:
            spec = e.get("specifier") or ""
            if not spec or spec.startswith((".", "/")) or spec.endswith(_RACKET_EXTENSIONS):
                continue
            head, _, rest = spec.partition("/")
            for d in cmap.get(head, ()):
                leaf = rest + ".rkt" if rest else "main.rkt"
                target = posixpath.normpath(posixpath.join(d, leaf) if d else leaf)
                if target in source_files and target not in present:
                    new.append({"specifier": target, "names": list(e.get("names") or [])})
                    present.add(target)
                    added += 1
        if new:
            edges.extend(new)
    return added


_LANGUAGE_EXTRACTORS = {
    "javascript": _extract_js_imports,
    "typescript": _extract_js_imports,
    "tsx": _extract_js_imports,
    "jsx": _extract_js_imports,
    "astro": _extract_astro_imports,
    "vue": _extract_vue_imports,
    "svelte": _extract_svelte_imports,
    "python": _extract_python_imports,
    "go": _extract_go_imports,
    "java": lambda c: _extract_java_imports(c, "java"),
    "kotlin": lambda c: _extract_java_imports(c, "kotlin"),
    "rust": _extract_rust_imports,
    "c": _extract_c_imports,
    "cpp": _extract_c_imports,
    "objc": _extract_c_imports,
    "arduino": _extract_c_imports,
    "ruby": _extract_ruby_imports,
    "csharp": _extract_csharp_imports,
    "aspx": _extract_aspx_imports,
    "php": _extract_php_imports,
    "swift": _extract_swift_imports,
    "scala": _extract_scala_imports,
    "haskell": _extract_haskell_imports,
    "gleam": _extract_gleam_imports,
    "racket": _extract_racket_imports,
    "dart": _extract_dart_imports,
    "sql": _extract_sql_dbt_imports,
    "asm": _extract_asm_imports,
    "vhdl": _extract_vhdl_imports,
    "verilog": _extract_verilog_imports,
}


def extract_imports(content: str, file_path: str, language: str,
                    repo: Optional[str] = None) -> list[dict]:
    """Extract import edges from source file content.

    Args:
        content: Raw source file text.
        file_path: Path of the file (used for context; not used in extraction).
        language: Language name (must match LANGUAGE_REGISTRY keys).
        repo: Index source root, for extractors whose reading depends on
            project config (Racket's `racket_langs`); None where unknown.

    Returns:
        List of dicts: [{"specifier": str, "names": list[str]}, ...]
        where ``specifier`` is the raw module/path string and ``names`` are
        the specific identifiers imported from that module.
    """
    # Template files (foo.ts.j2, widget.ts.twig, …): mask the engine constructs
    # offset-preserving, then run the underlying language's import extractor on
    # the result. The underlying language is re-derived from the path, so this is
    # handled before the generic _LANGUAGE_EXTRACTORS lookup (whose callbacks
    # receive only `content`).
    if language in TEMPLATE_ENGINE_LANGUAGES:
        underlying = template_underlying_language(file_path)
        underlying_extractor = _LANGUAGE_EXTRACTORS.get(underlying) if underlying else None
        if underlying_extractor is None:
            return []
        try:
            return underlying_extractor(mask_template_keep_offsets(content, language))
        except Exception:
            return []

    extractor = _LANGUAGE_EXTRACTORS.get(language)
    # XAML is indexed as `xml`, which has no extractor of its own: only a
    # `.xaml` view has a code-behind to point at (L-202).
    if extractor is None and language == "xml" and file_path.lower().endswith(_XAML_SUFFIX):
        extractor = lambda c: _extract_xaml_imports(c, file_path)  # noqa: E731
    if extractor is None:
        return []
    try:
        if language == "racket":
            return _extract_racket_imports(content, repo=repo)
        return extractor(content)
    except Exception:
        # Practice 2: an extractor that raises loses EVERY edge for this file,
        # and the caller cannot tell that from a file with no imports. Say so.
        logger.warning(
            "import extraction failed for %s (%s); the file will have no import edges",
            file_path, language, exc_info=True,
        )
        return []


_JS_EXTENSIONS = (
    ".js", ".ts", ".jsx", ".tsx", ".vue", ".astro",
    ".mjs", ".cjs", ".mts", ".cts", ".svelte",
)
_PY_EXTENSIONS = (".py",)
_RUBY_EXTENSIONS = (".rb",)
_ALL_EXTENSIONS = _JS_EXTENSIONS + _PY_EXTENSIONS + _RUBY_EXTENSIONS + (".go",)
# (#1316) The file forms `_candidates` tries, by the importer's own extension:
# a suffix, or (for Python) a package folder's `__init__.py`. JavaScript is
# first in `_candidates`' order already, so only the others need trying ahead
# of it. ⚠ Go is deliberately absent: a Go import names a package DIRECTORY, so
# preferring a `util.go` file over `util.js` would rank one wrong file over
# another.
# Every extension `languages.py` maps to Ruby: a `.rake` file requires `.rb`
# files the same way (L-294 review). A test binds this to that table.
_RUBY_IMPORTERS = (".rb", ".rake")
_OWN_FIRST_GROUPS = {
    **{e: (".py", "/__init__.py") for e in (".py", ".pyi")},
    **{e: _RUBY_EXTENSIONS for e in _RUBY_IMPORTERS},
}


# (L-294) Importers whose language loads only its own forms: a Ruby `require`
# of an extensionless name reads `.rb` (or a compiled extension, which is not
# indexed), never a `.py` or `.js` file. For these `_candidates` stops after
# the own forms, so a missing `.rb` file is no edge rather than an edge to a
# file Ruby cannot load. Keyed by the forms tuple `_own_forms` returns.
_OWN_FORMS_ONLY = frozenset({_RUBY_EXTENSIONS})


def _own_forms(importer_path: str) -> tuple[str, ...]:
    """The file forms an importer's own language reads, to try first (#1316).

    `_candidates` adds every known extension in one fixed order, JavaScript
    then `.py` then `.rb`, so `require_relative '../measure'` from a Ruby file
    took `measure.py` over the `measure.rb` beside it, and a Python `import
    utils` (or `from .utils import x`, or `import app.utils`) took `utils.js`.
    Empty for every other importer, whose order is unchanged.
    """
    return _OWN_FIRST_GROUPS.get(posixpath.splitext(importer_path or "")[1], ())


_RACKET_EXTENSIONS = (".rkt", ".rktl", ".rktd")

# TypeScript's ESM rules require the specifier to name the EMITTED file, so a
# `.mts` source is imported as `./foo.mjs` and a `.cts` source as `./foo.cjs`.
# The specifier therefore names an extension that is never on disk; without the
# rewrite the edge resolves to nothing and the target reports as never imported.
_JS_SPECIFIER_REWRITES = {
    ".js": (".ts", ".tsx"),
    ".mjs": (".mts",),
    ".cjs": (".cts",),
}

# (#1638) Svelte rune modules are `.svelte.js` / `.svelte.ts` files, and Vite's
# default extension lookup loads one for a specifier that names `./x.svelte`
# when no `x.svelte` component exists. These are tried AFTER the exact path, in
# the order Vite picks them, so a component still wins and a missing module is
# no edge. Unlike `_JS_SPECIFIER_REWRITES` the specifier's own file is a real
# candidate (a component), so the suffix is appended, never swapped. Skipped
# for an importer with its own forms (Python, Ruby), whose language never
# loads a Svelte module.
_SPECIFIER_SUFFIX_FALLBACKS = {
    ".svelte": (".js", ".ts"),
}

# ---------------------------------------------------------------------------
# PSR-4 namespace resolution (PHP / Composer)
# ---------------------------------------------------------------------------

# Module-level cache: source_root -> {namespace_prefix: relative_dir}
_psr4_map_cache: dict[str, dict[str, str]] = {}


def build_psr4_map(source_root: str) -> dict[str, str]:
    """Parse composer.json PSR-4 autoload mappings for a project root.

    Returns a dict mapping namespace prefix strings (e.g. ``"App\\\\"`` ) to
    repo-root-relative directory strings (e.g. ``"app/"``).  Includes both
    ``autoload`` and ``autoload-dev`` sections.  Results are module-level
    cached by ``source_root``; a re-index is needed if composer.json changes.

    Returns an empty dict when composer.json is absent or cannot be parsed.
    """
    if not source_root:
        return {}
    if source_root in _psr4_map_cache:
        return _psr4_map_cache[source_root]

    composer_path = Path(source_root) / "composer.json"
    if not composer_path.exists():
        _psr4_map_cache[source_root] = {}
        return {}

    try:
        data = json.loads(composer_path.read_text("utf-8", errors="replace"))
        mapping: dict[str, str] = {}
        for section in ("autoload", "autoload-dev"):
            for prefix, paths in data.get(section, {}).get("psr-4", {}).items():
                if prefix in mapping:
                    continue  # first definition wins
                if isinstance(paths, str):
                    paths = [paths]
                if paths:
                    rel_dir = paths[0].replace("\\", "/").rstrip("/") + "/"
                    mapping[prefix] = rel_dir
        _psr4_map_cache[source_root] = mapping
        return mapping
    except Exception:
        _psr4_map_cache[source_root] = {}
        return {}


def resolve_php_namespace(
    fqn: str,
    psr4_map: dict[str, str],
    source_files: set[str],
) -> Optional[str]:
    """Resolve a PHP fully-qualified class name to a repo-relative file path.

    Example: ``"App\\\\Models\\\\User"`` with ``{"App\\\\": "app/"}``
    resolves to ``"app/Models/User.php"``.

    Prefixes are matched longest-first so more specific mappings win.
    Returns ``None`` if no prefix matches or the resolved path is not in
    ``source_files``.
    """
    for prefix, base_dir in sorted(psr4_map.items(), key=lambda x: -len(x[0])):
        if fqn.startswith(prefix):
            relative = fqn[len(prefix):].replace("\\", "/") + ".php"
            candidate = base_dir + relative
            if candidate in source_files:
                return candidate
    return None


# Cache for SQL stem lookups — avoids O(n) scans when resolve_specifier is
# called repeatedly with the same source_files set (common in tight loops).
# Keyed by frozenset of .sql paths (content identity, not object identity) to
# prevent id() aliasing after GC (C7-A).
_sql_stem_cache: dict[frozenset, dict[str, str]] = {}
_SQL_STEM_CACHE_MAX = 4
_SQL_STEM_LOCK = threading.Lock()
# The same stems keyed by the caller's whole frozenset. Building the .sql key
# above reads every path, so it cost O(files) on every call: resolve_specifier
# reaches this for every unresolved bare name, once per import of every file
# when the import graph is built. A frozenset caches its own hash, so looking
# the caller's set up here is O(1) after the first call.
_sql_stem_by_files: dict[frozenset, dict[str, str]] = {}


def _get_sql_stems(source_files: set[str]) -> dict[str, str]:
    """Return a lowered-stem -> file_path dict for .sql files, cached by content."""
    whole = source_files if isinstance(source_files, frozenset) else None
    if whole is not None:
        with _SQL_STEM_LOCK:
            cached = _sql_stem_by_files.get(whole)
        if cached is not None:
            return cached
    stems = _sql_stems_for(frozenset(f for f in source_files if f.endswith(".sql")))
    if whole is not None:
        with _SQL_STEM_LOCK:
            if len(_sql_stem_by_files) >= _SQL_STEM_CACHE_MAX:
                _sql_stem_by_files.pop(next(iter(_sql_stem_by_files)))
            _sql_stem_by_files[whole] = stems
    return stems


def _sql_stems_for(key: frozenset) -> dict[str, str]:
    """The stems of one set of .sql paths, cached by that set."""
    with _SQL_STEM_LOCK:
        cached = _sql_stem_cache.get(key)
        if cached is not None:
            return cached

    # Miss: build without holding the lock
    stems: dict[str, str] = {}
    for sf in key:
        stem = posixpath.splitext(posixpath.basename(sf))[0].lower()
        if stem not in stems:  # first match wins
            stems[stem] = sf

    with _SQL_STEM_LOCK:
        if len(_sql_stem_cache) >= _SQL_STEM_CACHE_MAX:
            _sql_stem_cache.pop(next(iter(_sql_stem_cache)))
        _sql_stem_cache[key] = stems
    return stems


def _candidates(base: str, own: tuple[str, ...] = ()) -> list[str]:
    """Generate path candidates with and without extension.

    ``own`` is `_own_forms(importer)`: for an extensionless or dotted-stem
    *base* those forms come right after *base* itself, ahead of the fixed
    JavaScript-first order (#1316). Every caller that knows its importer
    passes it, so a new call site inherits the rule. For a language in
    `_OWN_FORMS_ONLY` (Ruby) nothing else is tried (L-294).

    Cases:
    - No extension (`./foo`): try every known source extension and the
      barrel-index forms.
    - JS extension (`./foo.js`, `./foo.mjs`, `./foo.cjs`): plus the TS
      equivalents the specifier stands in for (TS-ESM convention).
    - Recognized file extension other than .js: keep as-is.
    - Unrecognized "extension" (`./injectable.decorator`, `./foo.service`,
      `./order.spec` if treated as code): the dotted suffix is part of
      the basename, not a file extension. Try the same candidates as
      the no-extension case so TS/JS naming conventions like
      `*.service.ts`, `*.decorator.ts`, `*.controller.ts` resolve.
    """
    cands = [base]
    _, ext = posixpath.splitext(base)
    if own and (not ext or (ext not in _ALL_EXTENSIONS and ext not in _JS_SPECIFIER_REWRITES)):
        cands.extend(base + e for e in own)
        if own in _OWN_FORMS_ONLY:
            return cands
    if not ext:
        for e in _ALL_EXTENSIONS:
            cands.append(base + e)
        for e in _JS_EXTENSIONS:
            cands.append(posixpath.join(base, "index" + e))
        cands.append(posixpath.join(base, "__init__.py"))
    elif ext in _JS_SPECIFIER_REWRITES:
        stem = base[: -len(ext)]
        for e in _JS_SPECIFIER_REWRITES[ext]:
            cands.append(stem + e)
    elif ext in _SPECIFIER_SUFFIX_FALLBACKS:
        if not own:
            cands.extend(base + e for e in _SPECIFIER_SUFFIX_FALLBACKS[ext])
    elif ext not in _ALL_EXTENSIONS:
        # Dotted basename: TS/JS convention (`*.service`, `*.decorator`,
        # `*.module`, `*.spec`, etc.). Treat the whole `base` as a stem.
        for e in _ALL_EXTENSIONS:
            cands.append(base + e)
        for e in _JS_EXTENSIONS:
            cands.append(posixpath.join(base, "index" + e))
    return cands


# Cache: frozenset(source_files) -> tuple of source root prefixes ("" = repo root).
# Keyed by the frozenset itself (not id) so the cache stays correct across
# unrelated call sites that happen to reuse memory addresses. Frozenset hashing
# is cached by Python after the first call, so repeat lookups are O(1).
_python_roots_cache: dict[frozenset, tuple[str, ...]] = {}

# Cache: frozenset(source_files) -> dict mapping package basename to the list
# of parent directories where a same-named package dir (containing __init__.py)
# exists. Enables resolving specifiers whose effective source root is injected
# at runtime by conftest.py / PYTHONPATH / setuptools package_dir — the
# specifier's first segment names the package, and its parent must be acting
# as a source root, even if our structural detector can't see that.
_python_package_parents_cache: dict[frozenset, dict[str, tuple[str, ...]]] = {}


def _python_source_roots(source_files) -> tuple[str, ...]:
    """Detect Python package source roots from the indexed file set.

    A Python source root is the parent directory of a top-level package, where
    a top-level package is a directory containing ``__init__.py`` whose parent
    directory does NOT contain ``__init__.py``. For modern PEP 420 namespace
    packages (no __init__.py at all), falls back to top-level directories
    that contain at least one .py file. Repo root is included as ``""``.
    """
    # Normalize to frozenset for hashable cache key. set inputs become frozenset;
    # frozenset inputs pass through unchanged.
    cache_key = source_files if isinstance(source_files, frozenset) else frozenset(source_files)
    cached = _python_roots_cache.get(cache_key)
    if cached is not None:
        return cached

    # Collect every directory that has an __init__.py
    package_dirs: set[str] = set()
    for f in source_files:
        if f.endswith("/__init__.py"):
            package_dirs.add(f[: -len("/__init__.py")])
        elif f == "__init__.py":
            package_dirs.add("")

    roots: set[str] = set()
    if package_dirs:
        # A "top-level" package is one whose parent is NOT itself a package.
        for d in package_dirs:
            parent = posixpath.dirname(d)
            if parent not in package_dirs:
                roots.add(parent)
    else:
        # PEP 420 namespace packages: fall back to top-level directories
        # containing .py files.
        for f in source_files:
            if f.endswith(".py"):
                top = f.split("/", 1)[0] if "/" in f else ""
                roots.add(top)

    # Always include repo root as a fallback
    roots.add("")
    result = tuple(sorted(roots))
    _python_roots_cache[cache_key] = result
    return result


# Cache: frozenset(source_files) -> tuple of Gleam source root prefixes.
# Same keying rationale as _python_roots_cache above.
_gleam_roots_cache: dict[frozenset, tuple[str, ...]] = {}


def _gleam_source_roots(source_files) -> tuple[str, ...]:
    """Detect Gleam source roots from the indexed file set.

    A Gleam module path like ``webse/config_types`` is relative to a
    package's ``src/``, ``test/`` or ``dev/`` directory, so those
    directories are the source roots. They are derived structurally: every
    path prefix of an indexed ``.gleam`` file that ends in a ``src``,
    ``test`` or ``dev`` segment (``cells/webse/src/webse/config.gleam`` ->
    ``cells/webse/src``), plus ``<dir>/src``, ``<dir>/test`` and
    ``<dir>/dev`` for every indexed ``gleam.toml``. The two signals overlap
    for normal packages; the gleam.toml one also covers packages whose
    files did not make it into the index, and the structural one covers
    indexes that exclude toml files.
    """
    cache_key = source_files if isinstance(source_files, frozenset) else frozenset(source_files)
    cached = _gleam_roots_cache.get(cache_key)
    if cached is not None:
        return cached

    roots: set[str] = set()
    for f in source_files:
        if f.endswith(".gleam"):
            parts = f.split("/")
            for i, seg in enumerate(parts[:-1]):
                if seg in ("src", "test", "dev"):
                    roots.add("/".join(parts[: i + 1]))
        elif f == "gleam.toml" or f.endswith("/gleam.toml"):
            pkg_dir = f[: -len("/gleam.toml")] if "/" in f else ""
            for sub in ("src", "test", "dev"):
                roots.add(f"{pkg_dir}/{sub}" if pkg_dir else sub)

    result = tuple(sorted(roots))
    _gleam_roots_cache[cache_key] = result
    return result


# (#1374) JVM imports. A `.kts` file (a Gradle script) imports classes but is
# not one, so it is an importer and never a target. Java and Kotlin import each
# other freely, so both target extensions are tried for every JVM importer.
# (L-382) Scala too: `.scala` is importer and target, a `.sc` script only an
# importer, and sbt's source root is `src/<sourceSet>/scala`. Before this a
# Scala import took no JVM step and resolved to nothing.
_JVM_IMPORTER_EXTENSIONS = (".java", ".kt", ".kts", ".scala", ".sc")
_JVM_TARGET_EXTENSIONS = (".java", ".kt", ".scala")
_JVM_SOURCE_DIRS = ("java", "kotlin", "scala")
_SCALA_IMPORTER_EXTENSIONS = (".scala", ".sc")

# Cache: frozenset(source_files) -> {class path: ((file, module), ...)}.
# Same keying rationale as _python_roots_cache, bounded like the specifier memo
# because the class map holds an entry per JVM file, and read and written
# under _TAIL_MEMO_LOCK as the memos are: graph tools run on worker threads,
# and an unlocked evict beside a clear raises inside the tool.
_jvm_layout_cache: dict[frozenset, dict] = {}
# (#1377) frozenset(source_files) -> the class-path directories that hold a
# JVM file, i.e. the packages. Same keying, bound and lock as the class map.
_jvm_package_cache: dict[frozenset, frozenset] = {}


def _jvm_split(path: str) -> tuple[Optional[str], Optional[str], str]:
    """``(source root, module dir, path below the root)`` for a JVM file path.

    A Maven or Gradle source root is ``<module>/src/<sourceSet>/java`` or
    ``.../kotlin`` (``<module>`` may be empty, or several directories deep).
    The first such run from the left is the root. A file under none has root
    and module None and its whole path is the class path (the repo-root layout).
    """
    parts = path.split("/")
    for i in range(len(parts) - 3):
        if parts[i] == "src" and parts[i + 2] in _JVM_SOURCE_DIRS:
            return "/".join(parts[: i + 3]), "/".join(parts[:i]), "/".join(parts[i + 3 :])
    return None, None, path


def _jvm_classes(source_files) -> dict:
    """Map each class path (``a/b/C``) to the JVM files that declare it, once per file set.

    The class path is the file's path below its Maven or Gradle source root
    (``_jvm_split``), or its whole path for a file under none.
    """
    cache_key = source_files if isinstance(source_files, frozenset) else frozenset(source_files)
    with _TAIL_MEMO_LOCK:
        cached = _jvm_layout_cache.get(cache_key)
    if cached is not None:
        return cached

    classes: dict[str, list[tuple[str, Optional[str]]]] = {}
    for f in source_files:
        if not f.endswith(_JVM_TARGET_EXTENSIONS):
            continue
        _, module, below = _jvm_split(f)
        stem = below.rsplit(".", 1)[0]
        classes.setdefault(stem, []).append((f, module))

    result = {k: tuple(v) for k, v in classes.items()}
    with _TAIL_MEMO_LOCK:
        if cache_key not in _jvm_layout_cache and len(_jvm_layout_cache) >= _TAIL_MEMO_MAX:
            _jvm_layout_cache.pop(next(iter(_jvm_layout_cache)), None)
        _jvm_layout_cache[cache_key] = result
    return result


def _jvm_packages(source_files) -> frozenset:
    """(#1377) The class-path directories that hold a JVM file, once per file set."""
    cache_key = source_files if isinstance(source_files, frozenset) else frozenset(source_files)
    with _TAIL_MEMO_LOCK:
        cached = _jvm_package_cache.get(cache_key)
    if cached is not None:
        return cached
    result = frozenset(posixpath.dirname(k) for k in _jvm_classes(cache_key))
    with _TAIL_MEMO_LOCK:
        if cache_key not in _jvm_package_cache and len(_jvm_package_cache) >= _TAIL_MEMO_MAX:
            _jvm_package_cache.pop(next(iter(_jvm_package_cache)), None)
        _jvm_package_cache[cache_key] = result
    return result


_RUST_CRATE_ROOTS = ("lib.rs", "main.rs")
_RUST_MODULE_FILES = ("mod.rs", "lib.rs", "main.rs")


_RUST_TARGET_DIRS = ("tests", "benches", "examples")


def _rust_target_dir(d: str, source_files) -> bool:
    """Is `d` a Cargo target directory, where each file is a crate root?

    `tests/`, `benches/` and `examples/` outside any `src` tree, and
    `src/bin/`. A `src/tests/` module is an ordinary module of its crate.
    (L-366) A target directory beside a crate's own `src/lib.rs` or
    `src/main.rs` is one too, even when that crate sits under a top-level
    `src/` (`src/crates/x/tests/`), where the `src` rule alone climbed past
    the crate to an outer `src/lib.rs`.
    """
    parts = d.split("/") if d else []
    if not parts:
        return False
    if parts[-1] in _RUST_TARGET_DIRS:
        if "src" not in parts[:-1]:
            return True
        crate_dir = posixpath.dirname(d)
        if any(posixpath.join(crate_dir, "src", n) in source_files for n in _RUST_CRATE_ROOTS):
            return True
    return parts[-1] == "bin" and len(parts) >= 2 and parts[-2] == "src"


def _rust_crate_root(importer_path: str, source_files) -> Optional[str]:
    """The directory of the importer's crate root.

    The nearest `lib.rs`/`main.rs` at or above the importer, or a Cargo
    target directory (`tests/`, `src/bin/`, ...), whichever comes first: a
    test or binary file is its own crate root, so `crate::` there names its
    siblings, not the library beside it.
    """
    d = posixpath.dirname(importer_path)
    while True:
        if _rust_target_dir(d, source_files):
            return d
        for name in _RUST_CRATE_ROOTS:
            if posixpath.join(d, name) in source_files:
                return d
        if not d:
            return None
        d = posixpath.dirname(d)


def _rust_module_file(
    module_dir: str, crate_root: str, source_files, importer_path: str
) -> Optional[str]:
    """The file that defines the module whose children live in `module_dir`.

    (L-366) A crate with both `lib.rs` and `main.rs` has two roots, and a
    module file cannot tell from its path which one declares it: the crate
    root is then the importer itself when it is one of them, and otherwise
    unknown (None), never `lib.rs` by default.
    """
    if module_dir == crate_root:
        roots = [
            posixpath.join(crate_root, n)
            for n in _RUST_CRATE_ROOTS
            if posixpath.join(crate_root, n) in source_files
        ]
        if len(roots) == 1:
            return roots[0]
        if importer_path in roots:
            return importer_path
        return None
    for cand in (module_dir + ".rs", module_dir + "/mod.rs"):
        if cand in source_files:
            return cand
    return None


def _rust_resolve_from(
    base: str, rest: list, crate_root: str, importer_path: str, source_files
) -> Optional[str]:
    """The longest prefix of `rest` below `base` that is a module file, else `base`'s own file."""
    for k in range(len(rest), 0, -1):
        prefix = posixpath.join(base, *rest[:k]) if base else posixpath.join(*rest[:k])
        for cand in (prefix + ".rs", prefix + "/mod.rs"):
            if cand in source_files:
                # A path naming the importer's own module is no edge, and is
                # not an item of the module above it either.
                return None if cand == importer_path else cand
    found = _rust_module_file(base, crate_root, source_files, importer_path)
    if found == importer_path:
        return None
    return found


def _resolve_rust_use(specifier: str, importer_path: str, source_files) -> Optional[str]:
    """(L-362) Resolve a `crate::`, `self::` or `super::` path to a file.

    (L-366) Any other head names another crate: no edge here. A sibling
    workspace crate's name is its `Cargo.toml` package name, which this
    path-only resolver cannot read, and a directory name is not one (ripgrep
    keeps the package `grep-regex` in `crates/regex/`, beside imports of the
    registry crate `regex`). (L-367) Its edge is ADDED at index construction
    by `augment_rust_workspace_edges`, which reads the manifests.

    The longest prefix of the path that names a module file wins; the
    segments after it are items of that module. A path that names no module
    below its base is an item of the base module itself. Errs toward no
    edge: a path that climbs above the crate root, an importer with no
    `lib.rs`/`main.rs` above it, and `self::` naming an item of the importer
    itself all return None.
    """
    segs = [s.strip() for s in specifier.split("::") if s.strip()]
    if not segs:
        return None
    crate_root = _rust_crate_root(importer_path, source_files)
    if crate_root is None:
        return None
    name = posixpath.basename(importer_path)
    own_dir = posixpath.dirname(importer_path)
    if name in _RUST_MODULE_FILES or (
        own_dir == crate_root and _rust_target_dir(crate_root, source_files)
    ):
        module_dir = own_dir
    else:
        module_dir = importer_path[: -len(".rs")]
    head = segs[0]
    if head == "crate":
        return _rust_resolve_from(crate_root, segs[1:], crate_root, importer_path, source_files)
    if head in ("self", "super"):
        base = module_dir
        rest = segs
        while rest and rest[0] == "self":
            rest = rest[1:]
        while rest and rest[0] == "super":
            if base == crate_root:
                return None
            base = posixpath.dirname(base)
            rest = rest[1:]
        return _rust_resolve_from(base, rest, crate_root, importer_path, source_files)
    return None


def _resolve_jvm_import(specifier: str, importer_path: str, source_files) -> Optional[str]:
    """Resolve a Java or Kotlin import to the file that declares the class.

    ``a.b.C`` names ``a/b/C.java`` or ``a/b/C.kt`` under any source root, or at
    the repo root. When the full name matches no file, trailing segments are
    dropped, down to two: that is ``import static a.b.C.member`` and a nested
    class ``a.b.Outer.Inner``, both of which live in the outer class's file.
    Among several matches the importer's own module wins, then its own
    language, then the path. A JDK or library name matches nothing, so None.

    (#1377) A shorter name reached by dropping segments is skipped when it is
    also a package: ``a.b.util.String`` names something IN the ``a/b/util/``
    package, never in a sibling file ``a/b/util.kt``. Without this a wildcard
    or same-package edge to a JDK name resolved to that file.

    (L-382) A Scala import is relative to the enclosing package first:
    inside ``package shop``, ``import util.Helper`` names ``shop.util.Helper``
    when that exists, and only otherwise the root ``util.Helper``. The
    enclosing package is read from the importer's class path, the same
    path rule every JVM name here uses. ``_root_.a.b`` is always absolute.
    ⚠ The relative attempt drops trailing segments only while one segment
    of the import itself remains: dropping into the enclosing package's own
    prefix bound every unresolvable import (``scala.util.Try``) to a sibling
    ``models.scala`` beside the ``models/`` package (L-382 review round 2).
    """
    if not specifier or "/" in specifier or "\\" in specifier:
        return None
    if importer_path.endswith(_SCALA_IMPORTER_EXTENSIONS):
        if specifier.startswith("_root_."):
            specifier = specifier[len("_root_."):]
        else:
            own_package = posixpath.dirname(_jvm_split(importer_path)[2]).replace("/", ".")
            if own_package and not specifier.startswith(own_package + "."):
                found = _resolve_jvm_name(
                    own_package + "." + specifier,
                    importer_path,
                    source_files,
                    min_segments=own_package.count(".") + 2,
                )
                if found is not None:
                    return found
    return _resolve_jvm_name(specifier, importer_path, source_files)


def _resolve_jvm_name(
    specifier: str, importer_path: str, source_files, min_segments: int = 2
) -> Optional[str]:
    """`_resolve_jvm_import` for a name read as absolute.

    Trailing segments are dropped down to ``min_segments`` and no further.
    """
    segments = specifier.split(".")
    if not all(segments):
        return None
    classes = _jvm_classes(source_files)
    _, own_module, _ = _jvm_split(importer_path)
    if own_module is None:
        own_module = posixpath.dirname(importer_path)
    own_ext = next(
        (x for x in _JVM_TARGET_EXTENSIONS if importer_path.endswith(x)),
        ".scala" if importer_path.endswith(".sc") else ".kt",
    )
    packages: Optional[frozenset] = None
    for n in range(len(segments), max(min_segments, 2) - 1, -1):
        path = "/".join(segments[:n])
        hits = classes.get(path)
        if hits and n < len(segments):
            if packages is None:
                packages = _jvm_packages(source_files)
            if path in packages:
                continue
        if hits:
            best = min(
                hits,
                key=lambda h: (h[1] != own_module, not h[0].endswith(own_ext), h[0]),
            )
            return best[0]
    return None


# (#1376) The key that marks an edge `augment_jvm_declaration_edges` added. Its
# value is the specifier the import wrote, so the edge can be traced back.
JVM_DECLARED_EDGE_KEY = "declared_by"


def augment_jvm_declaration_edges(imports: dict, symbols, source_files) -> int:
    """(#1376) Add an edge to the file that declares a top-level name a JVM import names.

    `import com.acme.app.mapper.buildSnapshot` imports a top-level Kotlin
    function from `SnapshotMapper.kt`, and one Kotlin file can declare several
    classes, so the name is often not a file name and `_resolve_jvm_import`
    finds nothing. When it finds nothing, the specifier minus its last segment
    names a package directory below a source root, and the last segment names
    a top-level declaration (no parent) in a `.kt` or `.java` file there. A
    nested name (`pkg.Extra.Inner`) drops trailing segments as the resolver does.

    The edge the import wrote is kept, and one is ADDED whose specifier is the
    declaring file's class path, which `resolve_specifier` matches directly:
    the Racket collection-path shape, so the resolver stays path-only and its
    call sites keep their single-target contract. Added edges carry
    `JVM_DECLARED_EDGE_KEY` and are removed and derived again on every call,
    so a declaration that moved to another file moves its edge on the next
    load. Runs at every `CodeIndex` construction. Returns the number added.
    """
    if not imports:
        return 0
    fs = source_files if isinstance(source_files, frozenset) else frozenset(source_files)
    # (class-path dir, name) -> files that declare it. Each file's module,
    # class path and language are worked out once here, not per import.
    declared: dict[tuple[str, str], list[str]] = {}
    file_info: dict[str, tuple[Optional[str], str, bool]] = {}

    def _info(f: str) -> tuple[Optional[str], str, bool]:
        got = file_info.get(f)
        if got is None:
            _, module, below = _jvm_split(f)
            got = (module, below, f.endswith(".java"))
            file_info[f] = got
        return got

    # Java reaches a Kotlin file's top-level declarations through the class the
    # compiler generates for the file, `<Stem>Kt` (`import a.b.SnapshotMapperKt;`
    # or `import static a.b.SnapshotMapperKt.buildSnapshot;`). A file renamed
    # with `@file:JvmName` is not seen.
    for f in fs:
        if f.endswith(".kt"):
            below = _info(f)[1]
            stem = posixpath.basename(below)[: -len(".kt")]
            declared.setdefault((posixpath.dirname(below), stem + "Kt"), []).append(f)
    for s in symbols or ():
        f = s.get("file") or ""
        if s.get("parent") or not f.endswith(_JVM_TARGET_EXTENSIONS) or f not in fs:
            continue
        name = s.get("name") or ""
        if not name:
            continue
        declared.setdefault((posixpath.dirname(_info(f)[1]), name), []).append(f)
    # (target, importer module, importer is Java) -> the file the resolver binds
    # it to: the same few targets come back for many importers.
    bound: dict[tuple[str, Optional[str], bool], Optional[str]] = {}
    added = 0
    for importer, edges in imports.items():
        if not edges or not importer.endswith(_JVM_IMPORTER_EXTENSIONS):
            continue
        kept = written_imports(edges)
        if len(kept) != len(edges):
            edges[:] = kept
        if not declared:
            continue
        present = {e.get("specifier") for e in edges}
        _, own_module, _ = _jvm_split(importer)
        if own_module is None:
            own_module = posixpath.dirname(importer)
        own_java = importer.endswith(".java")
        new: dict[str, dict] = {}
        for e in edges:
            spec = e.get("specifier") or ""
            if not spec or spec.startswith(".") or "/" in spec or "\\" in spec:
                continue
            segments = spec.split(".")
            if len(segments) < 2 or not all(segments):
                continue
            # A name the resolver already binds needs no derived edge. Ask the
            # resolver itself: a copy of its rule drifted from it once (#1377,
            # a dropped-segment name that is also a package resolves to nothing).
            if _resolve_jvm_import(spec, importer, fs) is not None:
                continue
            for n in range(len(segments), 1, -1):
                hits = declared.get(("/".join(segments[: n - 1]), segments[n - 1]))
                if not hits:
                    continue
                ranked = sorted(
                    set(hits),
                    key=lambda h: (_info(h)[0] != own_module, _info(h)[2] != own_java, h),
                )
                for best in ranked:
                    if best == importer:
                        continue
                    target = _info(best)[1].rsplit(".", 1)[0].replace("/", ".")
                    # ⚠ The added specifier must resolve back to the file that
                    # declares the name. The resolver picks among the files
                    # sharing the class path, which can be another module's
                    # file of the same name, or a `.java` file beside a Kotlin
                    # facade's `.kt`. Such a target is skipped, not bound.
                    key = (target, own_module, own_java)
                    if key not in bound:
                        bound[key] = _resolve_jvm_import(target, importer, fs)
                    if bound[key] != best:
                        continue
                    if target in new:
                        names = new[target]["names"]
                        names.extend(x for x in (e.get("names") or []) if x not in names)
                    elif target not in present:
                        edge = {k: v for k, v in e.items() if k != "specifier"}
                        edge["specifier"] = target
                        edge["names"] = list(e.get("names") or [])
                        edge[JVM_DECLARED_EDGE_KEY] = spec
                        new[target] = edge
                        added += 1
                    break
                break
        if new:
            edges.extend(new.values())
    return added


# The key that marks an edge `augment_csharp_type_edges` added. Its value is
# the qualified name of the first type the edge stands for.
CSHARP_TYPE_EDGE_KEY = "csharp_type"
# Set beside it on an edge that exists only because two files hold parts of one
# partial type. The parts are one type, so cycle and coupling counts leave the
# edge out (`_build_adjacency`).
CSHARP_PART_EDGE_KEY = "csharp_part"
_CSHARP_MEMBER_KINDS = frozenset({"method", "property", "field", "constant"})


def _csharp_namespace_chain(namespaces: list) -> list[str]:
    """Every namespace whose members a file sees unqualified, innermost first, ending in ``""``.

    A type in an enclosing namespace is visible in a nested one, so
    ``A.B.C`` sees ``A.B.C``, ``A.B``, ``A`` and the global namespace.
    Several namespace blocks merge, deepest level first.
    """
    levels: set[str] = set()
    for ns in namespaces or ():
        parts = ns.split(".")
        for n in range(len(parts), 0, -1):
            levels.add(".".join(parts[:n]))
    chain = sorted(levels, key=lambda s: (-s.count("."), s))
    chain.append("")
    return chain


def augment_csharp_type_edges(imports: dict, source_files, symbols=None) -> int:
    """Add an edge from a C# file to each file that declares a type it uses.

    A C# namespace does not map to a folder, one file may declare many types,
    and code in a namespace uses that namespace's types with no `using`, so a
    `using` specifier resolves to no file and the import graph held no C#
    edge at all. The extractor records each file's namespaces, its declared
    types and the type names it uses (`CSHARP_SCOPE_KEY`); this reads every
    file's record into a map ``(namespace, Type) -> declaring files`` and
    looks each used name up in the namespaces the file sees:

    1. its own namespaces, innermost first, then the global namespace (the
       first level that declares the name wins, as in C#);
    2. otherwise every `using` namespace of the file and every
       `global using` of its project (the nearest folder above it that holds
       a `.csproj`), all at once (a name two of them declare is ambiguous to
       the compiler, so both edges are kept).

    A dotted use (`Models.Order`, `Shop.Models.Order`) is first read from its
    head as above; otherwise as a qualified name, absolute or relative to an
    enclosing namespace. A `using` alias stands for its target. A
    `using static A.B.C` and an alias of a type are uses of that type. A
    nested type shadows a namespace member inside its enclosing type, and so
    does a member (a method, property, field or constant in ``symbols``) of
    the type, of one around it or of a base type in the index, except where the file writes the name in a type position
    (`Color Color { get; }`, `new Shot(...)`): there C# looks up types only.
    An unresolved name ending a `[Attribute]` is tried with `Attribute` added.
    A partial type is declared by all its files, so a use reaches each of them;
    the edge between two parts is marked `CSHARP_PART_EDGE_KEY` unless the file
    also uses something else there.

    The added edge's specifier is the declaring file's path, which
    `resolve_specifier` returns as written for a C# importer, so its call
    sites keep their one-target contract (the JVM `declared_by` shape). Added
    edges carry `CSHARP_TYPE_EDGE_KEY`, are never stored (`written_imports`)
    and are derived again on every `CodeIndex` construction. Returns the
    number added.
    """
    if not imports:
        return 0
    fs = source_files if isinstance(source_files, frozenset) else frozenset(source_files)
    scopes: dict[str, dict] = {}
    types: dict[tuple[str, str], list[str]] = {}
    known_ns: set[str] = set()
    global_usings: dict[str, list[dict]] = {}  # by project folder
    projects = {posixpath.dirname(f) for f in fs if f.endswith(".csproj")}

    def project(f: str) -> str:
        folder = posixpath.dirname(f)
        while folder and folder not in projects:
            folder = posixpath.dirname(folder)
        return folder

    for f, edges in imports.items():
        if not edges or not f.endswith(".cs"):
            continue
        kept = written_imports(edges)
        if len(kept) != len(edges):
            edges[:] = kept
        if f not in fs:
            continue
        for e in edges:
            scope = e.get(CSHARP_SCOPE_KEY)
            if scope:
                scopes[f] = scope
                for ns, names in (scope.get("declares") or {}).items():
                    for n in range(1, ns.count(".") + 2 if ns else 0):
                        known_ns.add(".".join(ns.split(".")[:n]))
                    for name in names:
                        types.setdefault((ns, name), []).append(f)
            elif e.get("global"):
                global_usings.setdefault(project(f), []).append(e)
    if not types:
        return 0
    # The member names each type declares in each file, constructors excepted
    # (a constructor is named after its type and shadows nothing), and whether
    # a derived type sees each.
    members: dict[tuple[str, str], dict[str, bool]] = {}
    for sym in symbols or ():
        f = sym.get("file") or ""
        parent = sym.get("parent") or ""
        if f not in scopes or not parent or sym.get("kind") not in _CSHARP_MEMBER_KINDS:
            continue
        name = sym.get("name") or ""
        owner = parent.split("::", 1)[-1].rsplit("#", 1)[0]
        if name and name != owner.rsplit(".", 1)[-1]:
            signature = f" {sym.get('signature') or ''}"
            # `Color Color`: the member's name still reaches its type.
            if f" {name} {name}" in signature or f" {name}? {name}" in signature:
                continue
            visible = re.search(r"""\b(?:public|protected|internal)\b""", signature)
            members.setdefault((f, owner), {})[name] = bool(visible)

    def lookup(ns: str, name: str) -> list[str]:
        return types.get((ns, name)) or []

    # What each file sees: its namespaces, its `using` ones, its aliases, and the
    # types its static usings and aliases name.
    views: dict[str, tuple[list[str], dict[str, None], dict[str, str], list[str]]] = {}
    for f, scope in scopes.items():
        using_ns: dict[str, None] = {}
        aliases: dict[str, str] = {}
        typed: list[str] = []
        for e in imports[f] + global_usings.get(project(f), []):
            spec = e.get("specifier") or ""
            if not spec:
                continue
            if e.get("aliases"):
                for local in e["aliases"]:
                    aliases[local] = spec
                typed.append(spec)
            elif e.get("static"):
                typed.append(spec)
            else:
                using_ns[spec] = None
        views[f] = (_csharp_namespace_chain(scope.get("namespaces") or []), using_ns, aliases, typed)

    def inherited(f: str, path: str, seen: set) -> set[str]:
        """The members of the type ``path`` in ``f`` and of the base types the index holds."""
        if (f, path) in seen:
            return set()
        seen.add((f, path))
        derived = len(seen) > 1
        found = {n for n, visible in members.get((f, path), {}).items() if visible or not derived}
        own, using_ns, aliases, _ = views[f]
        for base in (scopes[f].get("bases") or {}).get(path, ()):
            base = aliases.get(base, base).rsplit(".", 1)[-1]
            for ns in [*own, *using_ns]:
                hits = lookup(ns, base)
                for hit in hits:
                    found |= inherited(hit, base, seen)
                if hits:
                    break
        return found

    added = 0
    for importer, scope in scopes.items():
        edges = imports[importer]
        own, using_ns, aliases, typed = views[importer]

        def simple(name: str) -> tuple[list[str], str]:
            for ns in own:
                hits = lookup(ns, name)
                if hits:
                    return hits, ns
            found: list[str] = []
            first = ""
            for ns in using_ns:
                hits = lookup(ns, name)
                if hits and not found:
                    first = ns
                found.extend(hits)
            return found, first

        def qualified(segs: list[str]) -> tuple[list[str], str]:
            # `A.B.C.Member`: the longest namespace prefix that declares the
            # next segment, absolute first, then relative to each enclosing
            # namespace (`Models.Order` inside `Shop`).
            for k in range(len(segs) - 1, 0, -1):
                ns = ".".join(segs[:k])
                for base in [""] + own[:-1]:
                    full = f"{base}.{ns}" if base else ns
                    if full not in known_ns:
                        continue
                    hits = lookup(full, segs[k])
                    if hits:
                        return hits, f"{full}.{segs[k]}"
            return [], ""

        targets: dict[str, dict] = {}

        parts = {
            f"{ns}.{name}" if ns else name for ns, names in (scope.get("partial") or {}).items() for name in names
        }

        def bind(hits: list[str], name: str, qname: str) -> None:
            for target in hits:
                if target == importer:
                    continue
                edge = targets.get(target)
                if edge is None:
                    edge = targets[target] = {
                        "specifier": target,
                        "names": [name],
                        CSHARP_TYPE_EDGE_KEY: qname,
                        CSHARP_PART_EDGE_KEY: True,
                    }
                elif name not in edge["names"]:
                    edge["names"].append(name)
                if qname not in parts:
                    edge.pop(CSHARP_PART_EDGE_KEY, None)

        def resolve(use: str, nested: set[str]) -> None:
            segs = use.split(".")
            if segs[0] in aliases:
                segs = aliases[segs[0]].split(".") + segs[1:]
                if len(segs) == 1:
                    bind(lookup("", segs[0]), segs[0], segs[0])
                    return
            elif segs[0] not in nested:
                hits, ns = simple(segs[0])
                if not hits and len(segs) == 1 and not segs[0].endswith("Attribute"):
                    hits, ns = simple(segs[0] + "Attribute")
                    if hits:
                        segs = [segs[0] + "Attribute"]
                if hits:
                    bind(hits, segs[0], f"{ns}.{segs[0]}" if ns else segs[0])
                    return
            if len(segs) > 1:
                hits, qname = qualified(segs)
                if hits:
                    bind(hits, qname.rsplit(".", 1)[1], qname)

        for spec in typed:
            hits, qname = qualified(spec.split("."))
            if hits:
                bind(hits, qname.rsplit(".", 1)[1], qname)
        for path, used in (scope.get("uses") or {}).items():
            # What hides a namespace's type here: the nested types of each type
            # around the use, and their members outside a type position.
            around = [path.rsplit(".", n)[0] for n in range(path.count(".") + 1)] if path else []
            nested = {n for p in around for n in (scope.get("nested") or {}).get(p, ())}
            held = {n for p in around for n in inherited(importer, p, set())}
            nested |= held - set((scope.get("typed") or {}).get(path, ()))
            for use in used:
                resolve(use, nested)
        if targets:
            edges.extend(targets.values())
            added += len(targets)
    return added


def written_imports(edges: list) -> list:
    """(#1376) The import edges a file wrote, without the ones derived at the index.

    A derived edge is computed from the whole index's symbols each time a
    `CodeIndex` is built, so storing one would freeze it: an incremental save
    rewrites only the changed files' rows, and a stored edge to a declaration
    that has since moved would be served by any reader that skips the
    re-derivation. Every write of `files.imports` goes through this.
    """
    if not edges:
        return edges
    if not any(k in e for e in edges for k in _DERIVED_EDGE_KEYS):
        return edges
    return [e for e in edges if not any(k in e for k in _DERIVED_EDGE_KEYS)]


# (L-264) The key that marks an edge `augment_go_module_edges` added. Its value
# is the module path the import wrote, so the edge can be traced back.
GO_MODULE_EDGE_KEY = "go_module_of"

# A `module` directive: `module github.com/x/y`, optionally quoted, optionally
# followed by a `//` comment.
_GO_MODULE_LINE = re.compile(r'^\s*module\s+"?([^\s"]+)"?\s*(?://.*)?$', re.M)


def go_modules(source_root: str, source_files) -> dict[str, str]:
    """Map each Go module path to its directory, read from the `go.mod` files.

    `go.mod` is not an indexed file, so it is read from disk. Only the
    directories that hold `.go` files, and their ancestors, are looked at: a
    module with no Go file is reached by no import. The directory is
    root-relative POSIX, `""` for the root. A `go.mod` that cannot be read, or
    has no `module` line, adds nothing.
    """
    if not source_root:
        return {}
    dirs: set[str] = set()
    for f in source_files:
        if f.endswith(".go"):
            d = posixpath.dirname(f)
            while d not in dirs:
                dirs.add(d)
                if not d:
                    break
                d = posixpath.dirname(d)
    root = Path(source_root)
    modules: dict[str, str] = {}
    for d in sorted(dirs):
        gomod = root / d / "go.mod" if d else root / "go.mod"
        try:
            text = gomod.read_text("utf-8", errors="replace")
        except OSError:
            continue
        m = _GO_MODULE_LINE.search(text)
        if m and m.group(1) not in modules:
            modules[m.group(1)] = d
    return modules


def augment_go_module_edges(
    imports: dict, source_root: str, source_files, modules: Optional[dict[str, str]] = None
) -> int:
    """(L-264) Add an edge from a Go import by module path to the package it names.

    `import "github.com/gin-gonic/gin/binding"` in gin's `context.go` names
    the `binding/` directory of the module `go.mod` declares as
    `github.com/gin-gonic/gin`. The resolver reads no `go.mod`, so the import
    reached no file, and every file of an in-module package showed zero
    importers.

    The edge the import wrote is kept, and one is ADDED to one `.go` file of
    the package's directory: the Kotlin declaration shape, so the resolver
    stays path-only and its call sites keep their single-target contract. A
    package is a directory, and one file stands for it: the non-test file
    named after the directory if there is one, else the first non-test file
    by name. Reaching the rest of the package is the readers' job
    (`find_dead_code` treats the package as the unit; `with_same_package_peers`
    adds the peers for the callers and blast-radius walks).

    ⚠ Only a path under a module declared in this tree is read: the standard
    library (`errors`) and a dependency (`github.com/gin-contrib/sse`) name
    no directory here, and matching them by their last segment would give a
    same-named directory importers it does not have. A path that merely
    starts with the module's text (`.../ginx`) is not under it. The longest
    module path wins, so a nested module's own `go.mod` decides for its tree.

    Added edges carry `GO_MODULE_EDGE_KEY` and are removed and derived again
    on every call, and `written_imports` keeps them out of storage, so a
    package that moved moves its edge on the next load. Runs at every
    `CodeIndex` construction. Returns the number added.
    """
    if not imports:
        return 0
    go_files = [f for f in source_files if f.endswith(".go")]
    if not go_files:
        return 0
    if modules is None:
        modules = go_modules(source_root, go_files)
    by_dir: dict[str, list[str]] = {}
    for f in sorted(go_files):
        by_dir.setdefault(posixpath.dirname(f), []).append(f)
    # Longest module path first, so a nested module is asked before its parent.
    ordered = sorted(modules.items(), key=lambda kv: -len(kv[0]))

    def _package_file(d: str) -> Optional[str]:
        files = by_dir.get(d)
        if not files:
            return None
        # A directory of `_test.go` files alone is no importable package.
        plain = [f for f in files if not f.endswith("_test.go")]
        if not plain:
            return None
        named = f"{d}/{posixpath.basename(d)}.go" if d else None
        if named in plain:
            return named
        return plain[0]

    added = 0
    for importer, edges in imports.items():
        if not edges or not importer.endswith(".go"):
            continue
        kept = [e for e in edges if GO_MODULE_EDGE_KEY not in e]
        if len(kept) != len(edges):
            edges[:] = kept
        if not ordered:
            continue
        present = {e.get("specifier") for e in edges}
        importer_dir = posixpath.dirname(importer)
        new: dict[str, dict] = {}
        for e in edges:
            spec = e.get("specifier") or ""
            if not spec or spec.startswith("."):
                continue
            for module, mod_dir in ordered:
                if spec == module:
                    rest = ""
                elif spec.startswith(module + "/"):
                    rest = spec[len(module) + 1:]
                else:
                    continue
                pkg_dir = posixpath.join(mod_dir, rest) if mod_dir and rest else (mod_dir or rest)
                target = _package_file(pkg_dir)
                if target and posixpath.dirname(target) != importer_dir:
                    rel = posixpath.relpath(target, importer_dir or ".")
                    rel = rel if rel.startswith("../") else "./" + rel
                    if rel not in new and rel not in present:
                        new[rel] = {"specifier": rel, "names": [], GO_MODULE_EDGE_KEY: spec}
                        added += 1
                break
        if new:
            edges.extend(new.values())
    return added


# (L-367) The key that marks an edge `augment_rust_workspace_edges` added. Its
# value is the `use` path the file wrote, so the edge can be traced back.
RUST_CRATE_EDGE_KEY = "rust_crate_of"

_CARGO_DEP_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")
_TOML_HEADER = re.compile(r"^\[\[?\s*(.+?)\s*\]\]?$")
_TOML_KEYVAL = re.compile(
    r"^((?:[A-Za-z0-9_\-]+|\"[^\"]*\"|'[^']*')(?:\s*\.\s*(?:[A-Za-z0-9_\-]+|\"[^\"]*\"|'[^']*'))*)\s*=\s*(.*)$"
)
_TOML_STRING = re.compile(r"^(?:\"((?:[^\"\\]|\\.)*)\"|'([^']*)')")
_TOML_INLINE_FIELD = {
    name: re.compile(r"(?:^|[{,\s])" + name + r"\s*=\s*(?:\"((?:[^\"\\]|\\.)*)\"|'([^']*)')")
    for name in ("package", "path")
}
_TOML_INLINE_WORKSPACE = re.compile(r"(?:^|[{,\s])workspace\s*=\s*true\b")


def _toml_key_parts(key: str) -> list[str]:
    """A dotted TOML key as its parts, quotes removed: `target.'cfg(x)'.dependencies`."""
    parts: list[str] = []
    i, n = 0, len(key)
    while i < n:
        ch = key[i]
        if ch in " \t.":
            i += 1
            continue
        if ch in "\"'":
            end = key.find(ch, i + 1)
            if end == -1:
                return []
            parts.append(key[i + 1 : end])
            i = end + 1
            continue
        j = i
        while j < n and key[j] not in " \t.\"'":
            j += 1
        parts.append(key[i:j])
        i = j
    return parts


def _toml_string(value: str) -> Optional[str]:
    m = _TOML_STRING.match(value.strip())
    if not m:
        return None
    return m.group(1) if m.group(1) is not None else m.group(2)


def _toml_strip_comment(text: str) -> str:
    """`text` without a `#` comment that sits outside every string."""
    quote: Optional[str] = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote is None:
            if ch == "#":
                return text[:i].rstrip()
            if ch in "\"'":
                quote = ch
        elif ch == "\\" and quote == '"':
            i += 2
            continue
        elif ch == quote:
            quote = None
        i += 1
    return text


def _toml_close_at(text: str, quote: str) -> int:
    """The index just past a closing `quote` (`\"\"\"` or `'''`) no backslash escapes, else -1."""
    start = 0
    while True:
        k = text.find(quote, start)
        if k == -1:
            return -1
        if quote == "'''":
            return k + 3
        slashes = 0
        j = k - 1
        while j >= 0 and text[j] == "\\":
            slashes += 1
            j -= 1
        if slashes % 2 == 0:
            return k + 3
        start = k + 1


def _toml_closes(text: str, quote: str) -> bool:
    """Does `text` hold a closing `quote` (`\"\"\"` or `'''`) that no backslash escapes?"""
    return _toml_close_at(text, quote) != -1


def _toml_depths(text: str) -> tuple[int, int, Optional[str]]:
    """`text`'s net `{` and `[` depth outside strings and comments, and the
    multi-line string quote it leaves open (None when it opens none)."""
    brace = bracket = 0
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "#":
            break
        if text.startswith('"""', i) or text.startswith("'''", i):
            q = text[i : i + 3]
            end = _toml_close_at(text[i + 3 :], q)
            if end == -1:
                return brace, bracket, q
            i += 3 + end
            continue
        if ch in "\"'":
            j = i + 1
            while j < n and text[j] != ch:
                j += 2 if (ch == '"' and text[j] == "\\") else 1
            i = j + 1
            continue
        if ch == "{":
            brace += 1
        elif ch == "}":
            brace -= 1
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket -= 1
        i += 1
    return brace, bracket, None


def _toml_inline(value: str, name: str) -> Optional[str]:
    m = _TOML_INLINE_FIELD[name].search(value)
    if not m:
        return None
    return m.group(1) if m.group(1) is not None else m.group(2)


def _read_cargo_toml(text: str) -> dict:
    """(L-367) The parts of a `Cargo.toml` that name a crate, read line by line.

    Returns `{"package": str|None, "lib_name": str|None, "lib_path": str|None,
    "workspace": bool, "deps": {table: {key: {"package", "path", "workspace"}}},
    "workspace_deps": {key: {"package", "path"}}}`, where `table` is
    `dependencies`, `dev-dependencies` or `build-dependencies`: one record per
    table, so a `path` given in one table never binds a key of another.
    A dependency's key is
    what a `use` names (with `-` read as `_`) only when it renames with
    `package =`; otherwise the key is the package name.

    A hand reader, not `tomllib`, so Python 3.10 and 3.11+ read the same
    edges. It reads only the forms Cargo writes for these keys: a `[table]`
    header (dotted and quoted keys included, `[target.'cfg(...)'.dependencies]`
    too), `key = "string"`, `key = { inline table }` (one line or several),
    a dotted key (`grep.workspace = true`) and a `[dependencies.x]` table. A
    comment is dropped before a value is read, and a multi-line string or
    array is skipped whole, so a `[`, `name =` or `package =` inside one is
    not read. Anything it cannot read adds nothing.
    """
    out: dict = {
        "package": None,
        "lib_name": None,
        "lib_path": None,
        "workspace": False,
        "deps": {},
        "workspace_deps": {},
    }
    section: list[str] = []
    skip_until: Optional[str] = None
    depth = 0
    pending: Optional[tuple[list[str], str]] = None

    def dep_table(parts: list[str]) -> tuple[Optional[str], list[str], str]:
        # ("deps"|"workspace_deps", rest, table) when `parts` starts a dependency table.
        if parts and parts[0] in _CARGO_DEP_TABLES:
            return "deps", parts[1:], parts[0]
        if len(parts) >= 3 and parts[0] == "target" and parts[2] in _CARGO_DEP_TABLES:
            return "deps", parts[3:], parts[2]
        if len(parts) >= 2 and parts[0] == "workspace" and parts[1] == "dependencies":
            return "workspace_deps", parts[2:], "workspace"
        return None, [], ""

    def dep(kind: str, key: str, table_name: str) -> dict:
        # One record per (table, key): Cargo reads each dependency table on its own.
        table = out[kind] if kind == "workspace_deps" else out[kind].setdefault(table_name, {})
        if key not in table:
            table[key] = {"package": None, "path": None, "workspace": False}
        return table[key]

    def take(key_parts: list[str], value: str) -> None:
        if section == ["package"] and key_parts == ["name"]:
            out["package"] = _toml_string(value)
        elif section == ["lib"] and key_parts == ["name"]:
            out["lib_name"] = _toml_string(value)
        elif section == ["lib"] and key_parts == ["path"]:
            out["lib_path"] = _toml_string(value)
        kind, rest, table_name = dep_table(section)
        if kind is None:
            return
        full = rest + key_parts
        if not full:
            return
        d, attr = dep(kind, full[0], table_name), full[1:]
        if not attr:
            if value.startswith("{"):
                d["package"] = _toml_inline(value, "package") or d["package"]
                d["path"] = _toml_inline(value, "path") or d["path"]
                d["workspace"] = d["workspace"] or bool(_TOML_INLINE_WORKSPACE.search(value))
        elif attr == ["package"]:
            d["package"] = _toml_string(value) or d["package"]
        elif attr == ["path"]:
            d["path"] = _toml_string(value) or d["path"]
        elif attr == ["workspace"]:
            d["workspace"] = d["workspace"] or value.startswith("true")

    for raw in text.splitlines():
        line = raw.strip()
        if skip_until is not None:
            end = _toml_close_at(line, skip_until)
            if end != -1:
                skip_until = None
                if depth > 0:
                    # The string sat inside an array: the rest of the line still counts.
                    _, delta, reopened = _toml_depths(line[end:])
                    depth += delta
                    skip_until = reopened
            continue
        if pending is not None:
            joined = pending[1] + " " + _toml_strip_comment(line)
            if _toml_depths(joined)[0] > 0:
                pending = (pending[0], joined)
                continue
            take(pending[0], joined)
            pending = None
            continue
        if depth > 0:
            _, delta, opened_in_array = _toml_depths(line)
            depth += delta
            if opened_in_array is not None:
                skip_until = opened_in_array  # back to the array once it closes
            continue
        if not line or line.startswith("#"):
            continue
        header = _TOML_HEADER.match(_toml_strip_comment(line))
        if header:
            section = _toml_key_parts(header.group(1))
            if section == ["workspace"]:
                out["workspace"] = True
            kind, rest, table_name = dep_table(section)
            if kind and len(rest) == 1:
                dep(kind, rest[0], table_name)
            continue
        kv = _TOML_KEYVAL.match(line)
        if not kv:
            continue
        key_parts = _toml_key_parts(kv.group(1))
        value = kv.group(2).strip()
        opened = next((q for q in ('"""', "'''") if value.startswith(q)), None)
        if opened is not None:
            if not _toml_closes(value[3:], opened):
                skip_until = opened
            continue
        value = _toml_strip_comment(value)
        braces, brackets, opened_inside = _toml_depths(value)
        if value.startswith("[") and (brackets > 0 or opened_inside is not None):
            depth = max(brackets, 1)
            if opened_inside is not None:
                skip_until = opened_inside
            continue
        if not key_parts:
            continue
        if value.startswith("{") and braces > 0:
            pending = (key_parts, value)
            continue
        take(key_parts, value)
    return out


def rust_workspace_crates(source_root: str, source_files) -> dict[str, dict]:
    """(L-367) Map each directory holding a `Cargo.toml` to what names its crate.

    `Cargo.toml` is not an indexed file, so it is read from disk. Only the
    directories that hold `.rs` files, and their ancestors, are read: a
    package with no Rust file here is reached by no `use`. A directory is
    root-relative POSIX, `""` for the root. Each value is `_read_cargo_toml`'s
    record plus `dir` and, for a `[package]`, `lib_file`, the library root
    (`src/lib.rs` unless `[lib] path` says otherwise; None when that file is
    not indexed) and `crate`, the name a `use` writes for it (`[lib] name`,
    else the package name with `-` read as `_`). A manifest with no
    `[package]` (a virtual workspace root) holds only `workspace_deps`.
    """
    if not source_root:
        return {}
    dirs: set[str] = set()
    for f in source_files:
        if f.endswith(".rs"):
            d = posixpath.dirname(f)
            while d not in dirs:
                dirs.add(d)
                if not d:
                    break
                d = posixpath.dirname(d)
    root = Path(source_root)
    crates: dict[str, dict] = {}
    for d in sorted(dirs):
        manifest = root / d / "Cargo.toml" if d else root / "Cargo.toml"
        try:
            text = manifest.read_text("utf-8", errors="replace")
        except OSError:
            continue
        rec = _read_cargo_toml(text)
        rec["dir"] = d
        if rec["package"]:
            lib_rel = (rec["lib_path"] or "src/lib.rs").replace("\\", "/")
            lib_file = posixpath.normpath(posixpath.join(d, lib_rel) if d else lib_rel)
            rec["lib_file"] = lib_file if lib_file in source_files else None
            rec["crate"] = (rec["lib_name"] or rec["package"]).replace("-", "_")
        crates[d] = rec
    return crates


def _rust_rel_dir(base: str, rel: Optional[str]) -> Optional[str]:
    """`rel` (a manifest's `path =`) joined to `base`, root-relative; None above the root."""
    if not rel:
        return None
    joined = posixpath.normpath(posixpath.join(base, rel.replace("\\", "/")) if base else rel.replace("\\", "/"))
    if joined == ".":
        return ""
    if joined.startswith("../") or joined == ".." or posixpath.isabs(joined):
        return None
    return joined


def augment_rust_workspace_edges(
    imports: dict, source_root: str, source_files, crates: Optional[dict[str, dict]] = None
) -> int:
    """(L-367) Add an edge from a Rust `use` of a sibling workspace crate to its file.

    The `grep_searcher::{Searcher, Sink, ...}` group of the `use { ... }` in
    ripgrep's `crates/printer/src/json.rs` names the package `grep-searcher` in
    `crates/searcher/`, and the resolver reads
    paths only, so the import reached no file and a function called only
    from another member had no importer. The edge the file wrote is kept,
    and one is ADDED to the file the path names, the Go `go.mod` shape: the
    resolver stays path-only.

    ⚠ A `use` head binds only through a PATH dependency the importer's own
    package declares (`[dependencies]`, `[dev-dependencies]`,
    `[build-dependencies]`, and their `[target.'cfg(..)'.*]` forms), or one
    taken with `workspace = true` from the nearest `[workspace.dependencies]`
    that gives it a `path`. The path names the member's directory, so no
    package name is matched to a directory: a registry dependency (ripgrep's
    `crates/matcher` takes the registry crate `regex`, while the member in
    `crates/regex/` is `grep-regex`) binds nothing even when a member of the
    same name exists, which Cargo would replace only through a `[patch]` this
    does not read. The name a `use` writes is the dependency's key when it
    renames with `package =`, else the member's crate name; a `package =`
    that disagrees with the member at that path binds nothing, and one equal
    to its own key is no rename. `[build-dependencies]` reach the package's
    `build.rs` alone, and `[dependencies]`/`[dev-dependencies]` every other
    file of it. A file in the package's own `tests/`, `benches/`,
    `examples/` (a multi-file example too) or `src/bin/`, or its
    `src/main.rs`, reaches the package's library by its crate name with no
    dependency; a library module naming its own crate does not.

    The importer's package is the nearest directory at or above it with a
    `[package]`, so the root package owns a `[[bin]]` that lives outside any
    member (`crates/core/main.rs`). The longest prefix of the rest of the
    path that names a module file of the library wins, never a target file
    of that package (`build.rs`, `src/main.rs`, `src/bin/`, `tests/`,
    `benches/`, `examples/`), which a library at the package root would
    otherwise reach; a path that names none is an item of the library root.

    Added edges carry `RUST_CRATE_EDGE_KEY` and are removed and derived again
    on every call, and `written_imports` keeps them out of storage. Runs at
    every `CodeIndex` construction. Returns the number added.
    """
    if not imports:
        return 0
    if not any(f.endswith(".rs") for f in source_files):
        return 0
    if crates is None:
        crates = rust_workspace_crates(source_root, source_files)
    packages = {d: c for d, c in crates.items() if c.get("package")}

    def _nearest_workspace(d: str) -> Optional[dict]:
        while True:
            rec = crates.get(d)
            if rec is not None and rec.get("workspace"):
                return rec
            if not d:
                return None
            d = posixpath.dirname(d)

    def _owner(path: str) -> Optional[dict]:
        d = posixpath.dirname(path)
        while True:
            if d in packages:
                return packages[d]
            if not d:
                return None
            d = posixpath.dirname(d)

    def _rel_in(path: str, pkg: dict) -> Optional[str]:
        # `path` relative to `pkg`'s directory, or None when it lies outside it.
        base = pkg["dir"]
        if not base:
            return path
        return path[len(base) + 1 :] if path.startswith(base + "/") else None

    def _is_target_file(path: str, pkg: dict) -> bool:
        # A file Cargo builds as a crate of its own in `pkg`, never a library module.
        rel = _rel_in(path, pkg)
        if rel is None:
            return False
        head = rel.split("/", 1)[0]
        return (
            head in _RUST_TARGET_DIRS
            or rel.startswith("src/bin/")
            or rel in ("src/main.rs", "build.rs")
        )

    def _names_for(pkg: dict, for_build: bool) -> dict[str, dict]:
        # The crate names a file of `pkg` may write for a sibling member.
        # `[build-dependencies]` reach `build.rs` alone, and only they do.
        wanted = ("build-dependencies",) if for_build else ("dependencies", "dev-dependencies")
        names: dict[str, dict] = {}
        ws = None
        deps = pkg.get("deps") or {}
        for key, d in ((k, d) for t in wanted for k, d in (deps.get(t) or {}).items()):
            package, member_dir = d.get("package"), _rust_rel_dir(pkg["dir"], d.get("path"))
            if member_dir is None and d.get("workspace"):
                if ws is None:
                    ws = _nearest_workspace(pkg["dir"]) or {}
                wd = (ws.get("workspace_deps") or {}).get(key) or {}
                package = package or wd.get("package")
                member_dir = _rust_rel_dir(ws.get("dir", ""), wd.get("path"))
            if member_dir is None:
                continue  # a registry or git dependency: no member here
            target = packages.get(member_dir)
            if target is None or not target.get("lib_file"):
                continue
            if (package or key) != target["package"]:
                continue  # the manifest names another package at that path
            # `x = { package = "x" }` is no rename: the key is the package name.
            renamed = package is not None and package != key
            use_name = key.replace("-", "_") if renamed else target["crate"]
            names.setdefault(use_name, target)
        return names

    def _own_target(path: str, pkg: dict) -> bool:
        # Only a target of the package itself (its own `tests/`, `benches/`,
        # `examples/`, `src/bin/`, `src/main.rs`) reaches its library by
        # crate name; a library module naming its own crate does not.
        lib = pkg.get("lib_file")
        if not lib or path == lib or not _is_target_file(path, pkg):
            return False
        return _rel_in(path, pkg) != "build.rs"

    def _target(pkg: dict, rest: list, importer: str) -> Optional[str]:
        lib = pkg["lib_file"]
        base = posixpath.dirname(lib)
        for k in range(len(rest), 0, -1):
            prefix = posixpath.join(base, *rest[:k]) if base else posixpath.join(*rest[:k])
            for cand in (prefix + ".rs", prefix + "/mod.rs"):
                if cand in source_files and not _is_target_file(cand, pkg):
                    return None if cand == importer else cand
        return None if lib == importer else lib

    names_cache: dict[tuple[str, bool], dict[str, dict]] = {}
    added = 0
    for importer, edges in imports.items():
        if not edges or not importer.endswith(".rs"):
            continue
        kept = [e for e in edges if RUST_CRATE_EDGE_KEY not in e]
        if len(kept) != len(edges):
            edges[:] = kept
        pkg = _owner(importer)
        if pkg is None:
            continue
        for_build = _rel_in(importer, pkg) == "build.rs"
        cache_key = (pkg["dir"], for_build)
        if cache_key not in names_cache:
            names_cache[cache_key] = _names_for(pkg, for_build)
        names = dict(names_cache[cache_key])
        if _own_target(importer, pkg):
            names.setdefault(pkg["crate"], pkg)
        if not names:
            continue
        present = {e.get("specifier") for e in edges}
        importer_dir = posixpath.dirname(importer)
        new: dict[str, dict] = {}
        for e in edges:
            spec = (e.get("specifier") or "").lstrip(":")
            segs = [s.strip() for s in spec.split("::") if s.strip()]
            if not segs or segs[0] in ("crate", "self", "super"):
                continue
            target_pkg = names.get(segs[0])
            if target_pkg is None:
                continue
            target = _target(target_pkg, segs[1:], importer)
            if not target:
                continue
            rel = posixpath.relpath(target, importer_dir or ".")
            rel = rel if rel.startswith("../") else "./" + rel
            if rel in present:
                continue
            edge = new.get(rel)
            if edge is None:
                new[rel] = {
                    "specifier": rel,
                    "names": list(e.get("names") or []),
                    RUST_CRATE_EDGE_KEY: e.get("specifier"),
                }
                added += 1
            else:
                edge["names"].extend(n for n in (e.get("names") or []) if n not in edge["names"])
        if new:
            edges.extend(new.values())
    return added

# Every key an index-time augmentation marks its added edges with.
_DERIVED_EDGE_KEYS = (
    JVM_DECLARED_EDGE_KEY, GO_MODULE_EDGE_KEY, RUST_CRATE_EDGE_KEY, CSHARP_TYPE_EDGE_KEY,
)


def _python_package_parents(source_files) -> dict[str, tuple[str, ...]]:
    """Map every package basename to the parent dirs where it appears.

    Used as a resolver fallback for Python layouts where the effective source
    root is injected at runtime (conftest.py sys.path shim, PYTHONPATH,
    setuptools ``package_dir``). The import specifier's first segment is the
    package name; its parent dir must be acting as a source root regardless
    of whether our structural ``_python_source_roots`` could deduce that.
    """
    cache_key = source_files if isinstance(source_files, frozenset) else frozenset(source_files)
    cached = _python_package_parents_cache.get(cache_key)
    if cached is not None:
        return cached

    parents: dict[str, set[str]] = {}
    for f in source_files:
        if f.endswith("/__init__.py"):
            pkg_dir = f[: -len("/__init__.py")]
            basename = posixpath.basename(pkg_dir)
            parent = posixpath.dirname(pkg_dir)
            parents.setdefault(basename, set()).add(parent)

    result = {name: tuple(sorted(dirs)) for name, dirs in parents.items()}
    _python_package_parents_cache[cache_key] = result
    return result


def _clear_python_roots_cache() -> None:
    """Test helper: drop the Python source roots cache between tests."""
    _python_roots_cache.clear()
    _python_package_parents_cache.clear()


# ---------------------------------------------------------------------------
# Path alias resolution (tsconfig.json / jsconfig.json compilerOptions.paths)
# ---------------------------------------------------------------------------

# Module-level cache: source_root -> alias_map (no mtime invalidation — tsconfig rarely
# changes during a session; a re-index is needed anyway if paths change).
_alias_map_cache: dict[str, dict[str, list[str]]] = {}
_ALIAS_MAP_LOCK = threading.Lock()

# Directories to skip when walking for tsconfig files.
# ⚠⚠ **The FOURTH copy of a skip list in this tree, and the only one that
# derived from nothing** (#557, @Ticki84). `security._SKIP_DIRECTORY_NAMES` is
# the authority -- CLAUDE.md says so, and `SKIP_DIRECTORIES` and `SKIP_PATTERNS`
# already derive from it -- but this set was hand-maintained beside it and had
# never heard of Rust's `target`. So `_walk_tsconfigs` descended into a Tauri
# project's build directory on EVERY watcher event: **13.58s of a 13.75s
# reindex, measured by the reporter in his own `watch-all` process, against
# 0.27s once `target` was excluded.**
#
# ⚠⚠ Adding `"target"` here was the reported fix and would have been the wrong
# one -- that is "fix the call site, leave the mechanism", our own standing
# lesson. Ask the authority instead: every build-tree spelling it already knows
# (`target`, `_build`, `.gradle`, `DerivedData`, the eight dotted framework
# trees) arrives at once, and the next one arrives without touching this file.
#
# ⚠ **UNION, never replacement.** The extras below are tsconfig-specific and
# some are deliberately absent from the authority: `out` names a real source
# directory for the INDEXING walk (CLAUDE.md: "DOTTED ONLY"), but it has been
# skipped for tsconfig discovery for this function's whole life and removing a
# skip is the one direction this change must not take. Union can only make the
# walk cheaper.
_TSCONFIG_EXTRA_SKIP_DIRS = frozenset({
    "out", ".cache", ".next", ".nuxt", ".svelte-kit", ".turbo", ".vercel",
    # Left the authority when the index rule became content-aware; no
    # migrations directory holds a tsconfig, so the walk keeps skipping it.
    "migrations",
})


def _tsconfig_skip_dirs() -> frozenset[str]:
    """Directory names `_walk_tsconfigs` must not descend into.

    Imported lazily: `security` imports `config`, and resolving it at module
    scope here would put a parser module in that chain for no benefit.
    """
    from ..security import _SKIP_DIRECTORY_NAMES  # noqa: PLC0415
    return frozenset(_SKIP_DIRECTORY_NAMES) | _TSCONFIG_EXTRA_SKIP_DIRS


def _norm_alias_replacement(rep: str, tsconfig_dir_rel: str = "") -> str:
    """Normalize one tsconfig paths replacement to a repo-root-relative prefix.

    The returned string has any wildcard suffix (``/*`` or ``*``) preserved so
    the caller can distinguish directory-prefix patterns from exact replacements.
    """
    is_wildcard = rep.endswith("/*") or rep == "*"
    if rep.endswith("/*"):
        base = rep[:-2]  # strip /*
    elif rep == "*":
        base = ""
    else:
        base = rep  # exact replacement — no wildcard

    if tsconfig_dir_rel:
        # Replacement is relative to tsconfig_dir_rel (e.g. ".svelte-kit").
        # posixpath.normpath resolves ".." segments.
        combined = posixpath.normpath(posixpath.join(tsconfig_dir_rel, base)) if base else tsconfig_dir_rel
        if combined == ".":
            combined = ""
        return (combined + "/*") if is_wildcard else combined
    else:
        # Root tsconfig: strip leading "./"
        if base.startswith("./"):
            base = base[2:]
        if base == ".":
            base = ""
        return (base + "/*") if is_wildcard else base


def _load_tsconfig_aliases(
    source_root: str, known_files: "Optional[Iterable[str]]" = None
) -> dict[str, list[str]]:
    """Read tsconfig.json / jsconfig.json path aliases for a project root.

    Returns a dict mapping tsconfig pattern strings (e.g. ``"@/*"``) to lists
    of normalized replacement strings (e.g. ``["src/*"]``).  All replacements
    are repo-root-relative.  Results are module-level cached by source_root.

    ``known_files`` is a complete list of the repo's files (an index's own
    ``source_files``) when the caller has one. If it names no tsconfig or
    jsconfig file, the tree walk is skipped: on a repo with none it read
    every directory to depth 5 and found nothing, and every cold load paid
    for it. ⚠ Pass it only when the list is whole; ``None``
    keeps the walk. ⚠⚠ A skipped walk is never cached: the cache is keyed by
    ``source_root`` alone, so a result read off an old file list would answer
    a later load whose list now names a tsconfig.
    """
    if not source_root:
        return {}
    with _ALIAS_MAP_LOCK:
        if source_root in _alias_map_cache:
            return _alias_map_cache[source_root]

    # Miss: load tsconfig files without holding the lock (filesystem I/O)
    alias_map: dict[str, list[str]] = {}
    root = Path(source_root)

    def _ingest(paths: dict, tsconfig_dir_rel: str = "") -> None:
        for pattern, reps in paths.items():
            if pattern in alias_map:
                continue  # earlier config wins
            normalized = [_norm_alias_replacement(r, tsconfig_dir_rel) for r in (reps or []) if r]
            if normalized:
                alias_map[pattern] = normalized

    def _load_json(path: Path) -> dict:
        """Read a tsconfig/jsconfig file as plain JSON or JSONC (comments + trailing commas)."""
        try:
            from ..config import _strip_jsonc
            return json.loads(_strip_jsonc(path.read_text("utf-8", errors="replace")))
        except Exception:
            return {}

    # Root tsconfig.json / jsconfig.json (tsconfig.json takes priority)
    for cfg_name in ("tsconfig.json", "jsconfig.json"):
        cfg_path = root / cfg_name
        if cfg_path.is_file():
            data = _load_json(cfg_path)
            _ingest(data.get("compilerOptions", {}).get("paths", {}))
            break

    # SvelteKit: .svelte-kit/tsconfig.json (auto-generated; paths are relative to .svelte-kit/)
    svelte_cfg = root / ".svelte-kit" / "tsconfig.json"
    if svelte_cfg.is_file():
        data = _load_json(svelte_cfg)
        _ingest(data.get("compilerOptions", {}).get("paths", {}), tsconfig_dir_rel=".svelte-kit")

    # Generic discovery: walk all tsconfig*.json / jsconfig*.json files in the
    # repo tree (depth ≤ 4, skipping build/dependency dirs), following each
    # file's `extends` chain.  This covers any workspace layout — apps/, libs/,
    # services/, Nx/Turborepo — and repos that centralise aliases in a shared
    # tsconfig.base.json or tsconfig.paths.json at any level.
    seen_cfg: set[Path] = {
        root / "tsconfig.json",
        root / "jsconfig.json",
        root / ".svelte-kit" / "tsconfig.json",
    }

    def _ingest_tsconfig_file(cfg_path: Path) -> None:
        if cfg_path in seen_cfg:
            return
        seen_cfg.add(cfg_path)
        if not cfg_path.is_file():
            return
        data = _load_json(cfg_path)
        try:
            cfg_dir_rel = cfg_path.parent.relative_to(root).as_posix()
            if cfg_dir_rel == ".":
                cfg_dir_rel = ""
        except ValueError:
            return  # outside repo root
        paths = data.get("compilerOptions", {}).get("paths", {})
        if paths:
            _ingest(paths, tsconfig_dir_rel=cfg_dir_rel)
        # Follow extends chain — handles tsconfig.base.json / tsconfig.paths.json pattern.
        # TypeScript 5+ allows extends to be an array; normalise to list.
        extends_val = data.get("extends")
        if not extends_val:
            return
        if isinstance(extends_val, str):
            extends_val = [extends_val]
        for ref in extends_val:
            if not isinstance(ref, str):
                continue
            ref_path = ref if ref.endswith(".json") else ref + ".json"
            extended = join_local(cfg_path.parent, ref_path)
            if extended is None:
                continue
            extended = extended.resolve()
            try:
                extended.relative_to(root)  # must stay inside the repo
            except ValueError:
                continue  # skip package references like "@tsconfig/recommended"
            _ingest_tsconfig_file(extended)

    skip_dirs = _tsconfig_skip_dirs()

    def _walk_tsconfigs(directory: Path, depth: int) -> None:
        # Depth 5 covers layouts up to apps/x/frontend/packages/bar/tsconfig.json.
        if depth > 5:
            return
        try:
            for entry in sorted(directory.iterdir()):
                if entry.is_dir():
                    if entry.name not in skip_dirs and not entry.name.startswith("."):
                        _walk_tsconfigs(entry, depth + 1)
                elif (
                    entry.is_file()
                    and entry.suffix == ".json"
                    and (entry.name.startswith("tsconfig") or entry.name.startswith("jsconfig"))
                ):
                    _ingest_tsconfig_file(entry)
        except PermissionError:
            pass

    if known_files is not None and not any(_is_tsconfig_name(f) for f in known_files):
        return alias_map  # walk skipped: not cached, see above
    _walk_tsconfigs(root, 0)

    with _ALIAS_MAP_LOCK:
        _alias_map_cache[source_root] = alias_map
    return alias_map


def _is_tsconfig_name(rel_path: str) -> bool:
    """True for a file the tsconfig walk would read: ``tsconfig*.json`` or ``jsconfig*.json``."""
    base = rel_path.replace("\\", "/").rsplit("/", 1)[-1]
    return base.endswith(".json") and (base.startswith("tsconfig") or base.startswith("jsconfig"))


def _expand_aliases(specifier: str, alias_map: dict[str, list[str]]) -> list[str]:
    """Return candidate repo-root-relative paths by applying tsconfig path aliases.

    Each replacement in *alias_map* is already normalized (no leading ``./``) by
    :func:`_load_tsconfig_aliases`.
    """
    results: list[str] = []
    for pattern, replacements in alias_map.items():
        if pattern.endswith("/*"):
            prefix = pattern[:-1]  # e.g. "@/"
            if not specifier.startswith(prefix):
                continue
            rest = specifier[len(prefix):]  # e.g. "lib/utils"
            for rep in replacements:
                if rep.endswith("/*"):
                    rep_dir = rep[:-2]  # e.g. "src/lib" or "" (repo root)
                    results.append((rep_dir + "/" + rest) if rep_dir else rest)
                # Non-wildcard replacement for wildcard pattern: unusual, skip
        elif pattern == specifier:
            for rep in replacements:
                results.append(rep[2:] if rep.startswith("./") else rep)
    return results


def build_re_export_maps(
    imports: dict,
    source_files: frozenset,
    alias_map: Optional[dict] = None,
    psr4_map: Optional[dict] = None,
) -> tuple[dict[str, list[str]], dict[str, dict[str, tuple[str, str]]]]:
    """Build wildcard + name-keyed re-export maps from raw import data.

    Returns ``(wildcard_map, named_map)``:

    * ``wildcard_map: {barrel_file -> [leaf_file]}`` for ``export * from <spec>``.
    * ``named_map: {barrel_file -> {exposed_name -> (leaf_file, original_name)}}``
      for ``export { Foo as Bar } from <spec>``. The ``original_name`` lets the
      walker chase chains across renames (consumer imports ``Bar``, barrel
      forwards ``Foo``, leaf may itself re-export ``Foo``).

    Old indexes lacking ``re_export_kind`` default to wildcard semantics —
    matches the v1.93 behavior so a fresh re-index is not strictly required.
    """
    wildcard: dict[str, list[str]] = {}
    named: dict[str, dict[str, tuple[str, str]]] = {}
    for src_file, file_imports in imports.items():
        wild_leaves: list[str] = []
        named_leaves: dict[str, tuple[str, str]] = {}
        for imp in file_imports:
            if not imp.get("is_re_export"):
                continue
            target = resolve_specifier(imp["specifier"], src_file, source_files, alias_map, psr4_map)
            if not target or target == src_file:
                continue
            kind = imp.get("re_export_kind", "wildcard")
            if kind == "selective":
                for o in imp.get("re_export_origins", ()):
                    exposed = o.get("exposed")
                    original = o.get("original", exposed)
                    if exposed and exposed not in named_leaves:
                        named_leaves[exposed] = (target, original)
            else:
                wild_leaves.append(target)
        if wild_leaves:
            wildcard[src_file] = list(dict.fromkeys(wild_leaves))
        if named_leaves:
            named[src_file] = named_leaves
    return wildcard, named


def expand_barrel_leaves(
    direct: str,
    consumer_names: list[str],
    wildcard_map: dict[str, list[str]],
    named_map: dict[str, dict[str, tuple[str, str]]],
) -> set[str]:
    """Walk barrel chains to enumerate every leaf an importer transitively credits.

    Args:
        direct: The directly resolved import target (the barrel itself).
        consumer_names: Names imported from ``direct`` by the consumer. An
            empty list means namespace import / side-effect / require — no name
            context, so we wildcard-expand AND walk every named leaf (the safe
            over-credit fallback).
        wildcard_map: Output of :func:`build_re_export_maps`.
        named_map: Output of :func:`build_re_export_maps`.

    Returns the set of leaf files (including ``direct``) the consumer should
    credit. Cycle-safe via a visited set.
    """
    leaves: set[str] = {direct}
    # Each queue entry is (barrel, names) — names=[] means "expand everything"
    queue: deque = deque([(direct, list(consumer_names))])
    visited: set[tuple[str, str]] = set()  # (barrel, name) — re-walk barrel under different name contexts

    while queue:
        barrel, names = queue.popleft()
        wildcard_leaves = wildcard_map.get(barrel, ())
        named_table = named_map.get(barrel, {})

        if not names:
            # No name context — wildcard fallback. Expand every wildcard leaf
            # AND every named leaf (we don't know which name was used, so
            # over-credit; matches the spec for namespace imports).
            for leaf in wildcard_leaves:
                if (leaf, "") not in visited:
                    visited.add((leaf, ""))
                    leaves.add(leaf)
                    queue.append((leaf, []))
            for exposed, (leaf, original) in named_table.items():
                if (leaf, original) not in visited:
                    visited.add((leaf, original))
                    leaves.add(leaf)
                    # Walk the leaf with the original name so chained selective
                    # re-exports (`export { Foo } from './leaf'` where ./leaf is
                    # itself a barrel) resolve correctly.
                    queue.append((leaf, [original]))
            continue

        # Per-name routing
        unrouted: list[str] = []
        for n in names:
            entry = named_table.get(n)
            if entry is not None:
                leaf, original = entry
                if (leaf, original) not in visited:
                    visited.add((leaf, original))
                    leaves.add(leaf)
                    queue.append((leaf, [original]))
            else:
                unrouted.append(n)

        # Names not found in the named table might come from a wildcard
        # re-export inside the same barrel (mixed barrel pattern).
        if unrouted and wildcard_leaves:
            for leaf in wildcard_leaves:
                if (leaf, "") not in visited:
                    visited.add((leaf, ""))
                    leaves.add(leaf)
                    queue.append((leaf, list(unrouted)))

    return leaves


def _resolve_python_relative(
    specifier: str, importer_path: str, source_files: "set[str]"
) -> Optional[str]:
    """Resolve a Python package-relative specifier (jcm#423).

    ``from ..parser.fqn import x`` in ``src/pkg/tools/_utils.py`` resolves to
    ``src/pkg/parser/fqn.py``: N leading dots walk N-1 packages up from the
    importer's own package, and the remaining dotted path names a module.

    Returns None rather than guessing when the walk climbs past the repo root or
    nothing on disk matches, so a caller can fall through to the path reading.
    """
    match = re.match(r"^(\.+)(.*)$", specifier)
    if not match:
        return None
    dots, remainder = match.group(1), match.group(2)

    base_dir = posixpath.dirname(importer_path)
    for _ in range(len(dots) - 1):  # one dot means the importer's own package
        parent = posixpath.dirname(base_dir)
        if parent == base_dir:  # climbed past the root; refuse to guess
            return None
        base_dir = parent

    if remainder:
        base = posixpath.join(base_dir, remainder.replace(".", "/"))
    else:
        base = base_dir  # `from . import x` -> the package's own __init__
    if not base:
        return None

    for candidate in _candidates(base, _own_forms(importer_path)):
        if candidate in source_files:
            return candidate
    return None


# Folders tried as include roots after the importer's folder and the repo root,
# when the header is there. The real roots live in the build files
# (`include_directories`, `-I`), which are not read; these two cover the
# common layouts (#1315: OpenStudio puts its root at `src/`).
_C_INCLUDE_ROOTS = ("include", "src")


@functools.lru_cache(maxsize=8192)
def _is_c_family_importer(importer_path: str) -> bool:
    """True when the importer's language reads its imports as `#include`.

    ⚠ Asks the two authorities instead of listing extensions: the path's
    language (which settles `.m` between Objective-C and MATLAB) and whether
    that language's extractor is `_extract_c_imports`. A language added to the
    C family later inherits the rule. ⚠ Cached by path (the language lookup is
    most of a resolve's cost without it); `clear_resolution_caches` clears it,
    so a change to the extension table is seen after `invalidate_cache`.
    """
    from .languages import get_language_for_path

    try:
        lang = get_language_for_path(importer_path)
    except Exception:
        logger.debug("language not found for %s", importer_path, exc_info=True)
        return False
    return lang is not None and _LANGUAGE_EXTRACTORS.get(lang) is _extract_c_imports


def _resolve_c_include(specifier: str, importer_path: str, source_files: set[str]) -> Optional[str]:
    """Where a compiler finds `#include "spec"` or `#include <spec>` (#1315).

    Order: the importer's folder, the repo root, then `include/` and `src/`.
    ⚠ The stored edge keeps the path text only, not the quotes or brackets, so
    an angle include is tried in the importer's folder too, which a compiler
    does only for a quoted one. That can link `<config.h>` to a `config.h`
    beside the importer when the one meant is elsewhere.
    ⚠ The name is matched EXACTLY: an include always names the whole file, and
    adding other languages' extensions would link `#include <vector>` to a
    `vector.py` in the same folder.
    """
    importer_dir = posixpath.dirname(importer_path)
    bases = [importer_dir, ""] + [r for r in _C_INCLUDE_ROOTS if r != importer_dir]
    for base in bases:
        candidate = posixpath.normpath(posixpath.join(base, specifier)) if base else posixpath.normpath(specifier)
        if candidate in source_files:
            return candidate
    return None


def specifier_stem(specifier: str) -> str:
    """(L-368) The name an import specifier ends in, which is what a lookup by name matches.

    The last path segment without its extension (`./utils/helpers.js` ->
    `helpers`, `os.path` -> `os`), or, for a `::` path (only the Rust
    extractor writes one), its last `::` segment: `use crate::pricing::compute_fee;`
    is recorded with that whole path as its specifier and no names, so the
    item it brings in is the last segment. THE one stem rule;
    `find_references`, `check_references`, `plan_refactoring` and
    `get_tectonic_map` all read it.
    """
    base = posixpath.basename(specifier)
    if "::" in base:
        return base.rsplit("::", 1)[1]
    return posixpath.splitext(base)[0]


def resolve_specifier(
    specifier: str,
    importer_path: str,
    source_files: set[str],
    alias_map: Optional[dict[str, list[str]]] = None,
    psr4_map: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """Attempt to resolve an import specifier to a concrete file in the index.

    Resolves relative imports (starting with '.') and tries common extension
    permutations.  For TypeScript/JS projects with path aliases (e.g. ``@/*``
    or ``$lib/*``), pass the project's ``alias_map`` (from
    :func:`_load_tsconfig_aliases`) to enable alias expansion.  For PHP
    projects using Composer, pass ``psr4_map`` (from :func:`build_psr4_map`)
    to resolve ``use App\\Models\\User`` → ``app/Models/User.php``.

    Args:
        specifier: Raw import specifier (e.g. '../intake/IntakeService' or '@/lib/utils').
        importer_path: POSIX path of the importing file (e.g. 'src/a/b.js').
        source_files: Set of all file paths present in the index.
        alias_map: Optional tsconfig path alias map for this project.
        psr4_map: Optional PSR-4 namespace map from composer.json.

    Returns:
        The matching source file path, or None if unresolvable.
    """
    # (#1317) The whole answer is memoized per file set, alias map and PSR-4
    # map, keyed by importer and specifier: every graph tool resolves every
    # import of the repository on every call, and the answer is a pure function
    # of these five arguments. A builder that passes the index's own frozenset
    # inherits it; a plain set is resolved as before.
    memo = _answer_memo(source_files, alias_map, psr4_map)
    if memo is None:
        return _resolve_specifier_uncached(specifier, importer_path, source_files, alias_map, psr4_map)
    key = (importer_path, specifier)
    hit = memo.get(key, _TAIL_MISS)
    if hit is _TAIL_MISS:
        hit = _resolve_specifier_uncached(specifier, importer_path, source_files, alias_map, psr4_map)
        memo[key] = hit
    return hit


def _resolve_specifier_uncached(
    specifier: str,
    importer_path: str,
    source_files: set[str],
    alias_map: Optional[dict[str, list[str]]] = None,
    psr4_map: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """`resolve_specifier` without the memo; see its docstring."""
    # C, C++, Objective-C and Arduino `#include` (#1315). ⚠ A miss returns None
    # and does NOT fall through: the later steps read the name as another
    # language would (added extensions, SQL stems, Python module paths), and an
    # include names a whole file, so they could only invent an edge
    # (`<vector>` to `vector.py`, `"config.h"` to `config/h.py`). The one thing
    # they found correctly, the file at the repo root, is a base tried here.
    # An edge can MOVE: a header beside the importer now wins over one of the
    # same name at the root, which is the one the compiler picks.
    if not specifier.startswith(".") and _is_c_family_importer(importer_path):
        return _resolve_c_include(specifier, importer_path, source_files)

    # Java and Kotlin `import a.b.C` (#1374). ⚠ Gated on the IMPORTER's
    # extension, and a miss returns None without falling through, the C-family
    # rule: the later steps read a dotted name as a Python module path and try
    # every JavaScript, Python and Ruby extension, so `java.util.List` bound a
    # `java/util/List.ts` while a real `Hosts.java` resolved to nothing.
    if importer_path.endswith(_JVM_IMPORTER_EXTENSIONS) and not specifier.startswith("."):
        return _resolve_jvm_import(specifier, importer_path, source_files)

    # A C# importer: a `using` names a namespace, which is no folder, so it
    # resolves to nothing, and the edges `augment_csharp_type_edges` adds name
    # the declaring file itself. ⚠ A miss returns None without falling through,
    # the JVM rule: the later steps read `using Foo.Bar` as a module path and
    # bound it to a `Foo/Bar.py` or `Foo/Bar.ts`.
    if importer_path.endswith(".cs") and not specifier.startswith("."):
        return specifier if specifier.endswith(".cs") and specifier in source_files else None

    # (L-362) A Rust `use crate::`/`self::`/`super::` path. ⚠ Only those
    # three heads, and a miss returns None without falling through: before
    # this they resolved to nothing, and any other head names another crate.
    # A bare `crate` is a path too: `use crate::{A, B}` records `crate`.
    if importer_path.endswith(".rs") and specifier.split("::", 1)[0] in ("crate", "self", "super"):
        return _resolve_rust_use(specifier, importer_path, source_files)

    # Relative import
    if specifier.startswith("."):
        # Python's relative form is NOT a path. `..parser.fqn` means "up one
        # package, then parser/fqn" -- the leading dots count package levels and
        # the remaining dots are module separators. Joining it as a path (the
        # JS/TS reading below) yields the single segment `tools/..parser.fqn`,
        # which matches nothing, so package-relative Python imports never built
        # an edge (jcm#423: 71 of 818 resolved on this repo, 8.7%).
        #
        # Everything gated on the import graph inherited that: find_importers,
        # get_blast_radius, get_dependency_graph, get_call_hierarchy's callers
        # direction, and check_delete_safe. A symbol whose only production
        # importer used a relative import presented as imported by tests only,
        # which is the bucket a delete-safety check calls removable.
        #
        # ⚠ Gated on the IMPORTER's extension, not on the specifier's shape, so
        # no JS/TS specifier can take this branch. `./foo` and `../foo/bar` keep
        # the path reading exactly. Python semantics are TRIED FIRST and fall
        # through on miss, so the forms that already resolved still do.
        if importer_path.endswith((".py", ".pyi")):
            resolved = _resolve_python_relative(specifier, importer_path, source_files)
            if resolved:
                return resolved

        importer_dir = posixpath.dirname(importer_path)
        joined = posixpath.normpath(posixpath.join(importer_dir, specifier))
        for c in _candidates(joined, _own_forms(importer_path)):
            if c in source_files:
                return c
        return None

    # PHP PSR-4 namespace resolution (specifiers containing backslashes)
    if psr4_map and "\\" in specifier:
        resolved = resolve_php_namespace(specifier, psr4_map, source_files)
        if resolved:
            return resolved

    # Racket: neither real `require` shape reaches a file through the generic
    # candidates, so both are resolved here.
    #
    # ⚠ A STRING require is relative to the IMPORTING FILE and carries no `./`
    # convention -- `(require "helper.rkt")` from `app/main.rkt` means
    # `app/helper.rkt`. The generic relative branch only fires on a leading
    # dot, so this, the commonest intra-project form in Racket, resolved to
    # nothing. A COLLECTION path (`racket/list`) names `<path>.rkt`, and `.rkt`
    # is not in `_ALL_EXTENSIONS`, so that resolved to nothing either.
    #
    # ⚠⚠ Measured before this existed: 2 of the 4 real require shapes resolved,
    # so almost every Racket file showed zero importers and `find_dead_code`
    # reported 78% of the Racket collects tree as dead (against 13% for a Python
    # stdlib corpus indexed the same isolated way). Extracting an import edge
    # that nothing downstream can resolve is indistinguishable from not
    # extracting it.
    #
    # The two shapes are told apart by the extension: a Racket string require
    # must name a file, a collection path never carries one.
    if importer_path.endswith(_RACKET_EXTENSIONS):
        importer_dir = posixpath.dirname(importer_path)
        if specifier.endswith(_RACKET_EXTENSIONS):
            joined = posixpath.normpath(posixpath.join(importer_dir, specifier))
            if joined in source_files:
                return joined
        else:
            for e in _RACKET_EXTENSIONS:
                for cand in (specifier + e,
                             posixpath.normpath(posixpath.join(importer_dir, specifier + e))):
                    if cand in source_files:
                        return cand
    # Web Forms paths are relative to the markup file or to the app root (an
    # ancestor), not the repo root: try the sibling, then each ancestor directory.
    #
    # A markup specifier names a FILE, extension included (`CodeBehind=`,
    # `Src=`, `MasterPageFile=`), so it is matched as written and never
    # through `_candidates`. With extension expansion, `<%@ Import
    # Namespace="Utils" %>` bound an unrelated `utils.js` in any ancestor
    # directory, and `check_delete_safe` blocked that file's deletion as final
    # (review of #1012). A namespace resolves to nothing, here or below.
    # A XAML code-behind is the view's sibling and nothing else: climbing like
    # Web Forms would bind a same-named file in an ancestor (L-202).
    if importer_path.lower().endswith(_XAML_SUFFIX):
        joined = posixpath.normpath(
            posixpath.join(posixpath.dirname(importer_path), specifier)
        )
        if joined in source_files:
            return joined
        return _lowercase_paths(source_files).get(joined.lower())
    if not specifier.startswith((".", "/")) and importer_path.lower().endswith(
        _ASPX_MARKUP_SUFFIXES
    ):
        # ASP.NET paths are case-insensitive; an exact match still wins per directory.
        lowered = None
        probe_dir = posixpath.dirname(importer_path)
        while True:
            joined = posixpath.normpath(posixpath.join(probe_dir, specifier))
            if joined in source_files:
                return joined
            if lowered is None:
                lowered = _lowercase_paths(source_files)
            hit = lowered.get(joined.lower())
            if hit:
                return hit
            if not probe_dir:
                break
            probe_dir = posixpath.dirname(probe_dir)
        return None

    # Python bare module name: a script's own directory is `sys.path[0]`, so
    # `import checks` in `tools/run.py` is `tools/checks.py`, ahead of the root.
    # Climb out of packages (there a bare name is absolute) to the first plain
    # directory and stop: only that one is treated as being on `sys.path`.
    #
    # ⚠⚠ Two refusals, and both err toward NO edge. A false edge gives a file
    # an importer it does not have, so `find_dead_code` stops reporting it and
    # nothing shows; a missed edge is the behaviour before this branch existed.
    # (1) A standard-library name is the standard library: `import types`
    # beside a `types.py` is not that file. (2) A directory with no
    # `__init__.py` that has a package ANYWHERE above it is a namespace
    # sub-package, not a script directory (`pkg/files/main.py` is imported as
    # `pkg.files.main`), so a bare name there is absolute. Any level, not the
    # parent alone: `pkg/types/llms/` is the same shape one directory deeper.
    # That also refuses a real script directory kept inside a package
    # (`pkg/tests/`, `pkg/demos/`).
    if (
        importer_path.endswith((".py", ".pyi"))
        and "." not in specifier
        and "/" not in specifier
        and specifier not in sys.stdlib_module_names
    ):
        script_dir = posixpath.dirname(importer_path)
        while script_dir and f"{script_dir}/__init__.py" in source_files:
            script_dir = posixpath.dirname(script_dir)
        inside_a_package = False
        above = script_dir
        while above and not inside_a_package:
            above = posixpath.dirname(above)
            init = f"{above}/__init__.py" if above else "__init__.py"
            inside_a_package = init in source_files
        if script_dir and not inside_a_package:
            for c in (f"{script_dir}/{specifier}/__init__.py", f"{script_dir}/{specifier}.py"):
                if c in source_files:
                    return c

    # Everything below reads the importer only for Gleam. For any other
    # importer the answer depends on the specifier, the file set and the alias
    # map alone, so it is computed once per specifier and file set: the
    # import-graph builders resolve every import of every file, and a large
    # repository repeats the same specifiers across thousands of files.
    # ⚠ (#1316) The answer also depends on the importer's language group
    # (`_own_forms`), so the memo key carries it: a Ruby answer cached first
    # must not be served to a Python importer of the same name.
    if not importer_path.endswith(".gleam"):
        memo = _tail_memo(source_files, alias_map)
        if memo is not None:
            key = (specifier, _own_forms(importer_path))
            hit = memo.get(key, _TAIL_MISS)
            if hit is _TAIL_MISS:
                hit = _resolve_tail(specifier, importer_path, source_files, alias_map)
                memo[key] = hit
            return hit
    return _resolve_tail(specifier, importer_path, source_files, alias_map)


_TAIL_MISS = object()
# file set -> [(alias_map, {specifier: resolved})]. The file set is a frozenset
# (it caches its own hash); an alias map is matched by identity, because the
# maps come from one cache per source root and are never edited in place.
_tail_memos: dict[frozenset, list] = {}
_TAIL_MEMO_MAX = 4
_TAIL_MEMO_LOCK = threading.Lock()


def clear_resolution_caches() -> None:
    """Drop the SQL-stem caches and the specifier memo.

    Callers use this rather than importing the dicts, because a dict imported
    by name stays the old object once this module rebinds the global.
    """
    with _SQL_STEM_LOCK:
        _sql_stem_cache.clear()
        _sql_stem_by_files.clear()
    with _TAIL_MEMO_LOCK:
        _tail_memos.clear()
        _answer_memos.clear()
        _jvm_layout_cache.clear()
        _jvm_package_cache.clear()
    _is_c_family_importer.cache_clear()
    global _last_answer_memo
    _last_answer_memo = None


# (#1317) Whole answers, per file set: {frozenset: [(alias_map, psr4_map, memo)]},
# memo keyed (importer, specifier). Bounded like the tail memo: at most
# _TAIL_MEMO_MAX file sets, oldest first, each with at most _TAIL_MEMO_MAX map
# pairs. A memo has no entry cap of its own; it holds one entry per distinct
# (importer, specifier) its file set was asked about, which is bounded by that
# repository's imports. Process memory only, nothing written.
_answer_memos: dict[frozenset, list] = {}


def _answer_memo(source_files, alias_map, psr4_map) -> Optional[dict]:
    """The answer memo for one file set and pair of maps, or None if not cacheable.

    ⚠ The maps are matched by IDENTITY, as the tail memo does: an index hands
    the same objects to every caller, and comparing two maps by value on every
    call would cost what the memo saves. An empty map and None resolve alike.
    """
    global _last_answer_memo
    if not isinstance(source_files, frozenset):
        return None
    alias_map = alias_map or None
    psr4_map = psr4_map or None
    # ⚠ Identity fast path. A builder makes a NEW `frozenset(index.source_files)`
    # per call and passes that one object for every import; a dict lookup with
    # an equal-but-different key compares every path, so without this every
    # call would pay a comparison of the whole file set.
    last = _last_answer_memo
    if last is not None and last[0] is source_files and last[1] is alias_map and last[2] is psr4_map:
        return last[3]
    memo = _answer_memo_slow(source_files, alias_map, psr4_map)
    _last_answer_memo = (source_files, alias_map, psr4_map, memo)
    return memo


_last_answer_memo: Optional[tuple] = None


def _answer_memo_slow(source_files: frozenset, alias_map, psr4_map) -> dict:
    with _TAIL_MEMO_LOCK:
        entries = _answer_memos.get(source_files)
        if entries is None:
            if len(_answer_memos) >= _TAIL_MEMO_MAX:
                _answer_memos.pop(next(iter(_answer_memos)))
            entries = _answer_memos[source_files] = []
        for held_alias, held_psr4, memo in entries:
            if held_alias is alias_map and held_psr4 is psr4_map:
                return memo
        memo = {}
        if len(entries) >= _TAIL_MEMO_MAX:
            entries.pop(0)
        entries.append((alias_map, psr4_map, memo))
        return memo


def _tail_memo(source_files, alias_map) -> Optional[dict]:
    """The specifier memo for one file set and alias map, or None if not cacheable."""
    if not isinstance(source_files, frozenset):
        return None
    with _TAIL_MEMO_LOCK:
        entries = _tail_memos.get(source_files)
        if entries is None:
            if len(_tail_memos) >= _TAIL_MEMO_MAX:
                _tail_memos.pop(next(iter(_tail_memos)))
            entries = _tail_memos[source_files] = []
        # An empty map and None resolve alike (the alias step is skipped), and
        # callers often pass a fresh `{}`, so both share one memo.
        alias_map = alias_map or None
        for held_map, memo in entries:
            if held_map is alias_map:
                return memo
        memo = {}
        if len(entries) >= _TAIL_MEMO_MAX:
            entries.pop(0)
        entries.append((alias_map, memo))
        return memo


def _resolve_tail(
    specifier: str,
    importer_path: str,
    source_files: set[str],
    alias_map: Optional[dict[str, list[str]]],
) -> Optional[str]:
    """resolve_specifier's absolute, Gleam, Python-module, alias and stem steps."""
    own = _own_forms(importer_path)
    # Absolute: try direct match first (e.g., for Go or absolute paths)
    for c in _candidates(specifier, own):
        if c in source_files:
            return c

    # Gleam module-style import: 'webse/config_types' →
    # 'cells/webse/src/webse/config_types.gleam'. Gleam module paths are
    # slash-joined lowercase segments resolved against a package's src/,
    # test/ or dev/ root; the target extension is always .gleam, so candidates
    # are built directly instead of via _candidates. The importer's own package
    # root is tried first: module paths are only unique per package, and
    # same-package imports are the common case. Stdlib and hex-dependency
    # imports (gleam/io, gleam/list) resolve to nothing — no edge is created.
    if importer_path.endswith(".gleam") and not specifier.startswith("."):
        candidate = specifier + ".gleam"
        if candidate in source_files:
            return candidate
        roots = _gleam_source_roots(source_files)
        # "Own" roots share the importer's package dir (the part above
        # src/test), so a test module prefers its package's src/ root too.
        # A root-level src/test (dirname "") means a single-package repo.
        own_roots = [
            r for r in roots
            if not posixpath.dirname(r) or importer_path.startswith(posixpath.dirname(r) + "/")
        ]
        for root in own_roots + [r for r in roots if r not in own_roots]:
            prefixed = f"{root}/{candidate}"
            if prefixed in source_files:
                return prefixed

    # Python module-style absolute import: 'app.notifications.mentions' →
    # 'app/notifications/mentions.py'. Also try prefixing with detected
    # Python source roots so layouts like backend/app/... or src/app/...
    # resolve correctly. Triggered when the specifier looks like a Python
    # module path: contains dots, no slashes, no backslashes, no leading dot.
    if (
        "." in specifier
        and "/" not in specifier
        and "\\" not in specifier
        and not specifier.startswith(".")
    ):
        module_path = specifier.replace(".", "/")
        # Try direct (repo-root layout)
        for c in _candidates(module_path, own):
            if c in source_files:
                return c
        # Try with each detected Python source root as a prefix
        for root in _python_source_roots(source_files):
            prefixed = f"{root}/{module_path}" if root else module_path
            for c in _candidates(prefixed, own):
                if c in source_files:
                    return c
        # Fallback for runtime-injected source roots (conftest.py sys.path
        # shims, PYTHONPATH, setuptools package_dir): the specifier's first
        # segment names a package that must sit directly under an effective
        # source root. If that package appears anywhere in the tree, its
        # parent dir is acting as a source root — even when the structural
        # detector above can't see that because the parent is itself a
        # package. Scoped by first-segment match, so no broad suffix sweep.
        first_segment = specifier.split(".", 1)[0]
        pkg_parents = _python_package_parents(source_files).get(first_segment)
        if pkg_parents:
            seen_roots = set(_python_source_roots(source_files))
            for parent in pkg_parents:
                if parent in seen_roots:
                    continue  # already tried above
                prefixed = f"{parent}/{module_path}" if parent else module_path
                for c in _candidates(prefixed, own):
                    if c in source_files:
                        return c

    # Alias expansion (tsconfig compilerOptions.paths: @/*, $lib/*, etc.)
    if alias_map:
        for expanded in _expand_aliases(specifier, alias_map):
            for c in _candidates(expanded, own):
                if c in source_files:
                    return c

    # Stem matching fallback: bare names like dbt ref('dim_client')
    # resolve to any .sql file whose stem matches.  Uses a cached stem
    # dict to avoid O(n) scans on repeated calls with the same source_files.
    # Not for an importer that reads only its own forms (L-294): a Ruby
    # `require 'utils'` never loads `utils.sql`.
    if own in _OWN_FORMS_ONLY:
        return None
    if "/" not in specifier and "." not in specifier and "\\" not in specifier:
        return _get_sql_stems(source_files).get(specifier.lower())

    return None
