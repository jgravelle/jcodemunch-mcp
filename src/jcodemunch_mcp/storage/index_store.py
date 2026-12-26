"""Index storage with save/load, byte-offset content retrieval, and incremental indexing."""

import functools
import hashlib
import json
import logging
import os
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .. import config as _config
from ..parser.symbols import Symbol
from ..path_map import parse_path_map, remap
from .sqlite_store import (
    IndexIdentityConflict,
    SQLiteIndexStore,
    _VERIFIED_PATHS,
    _default_base_path,
    _meta_names_other_repo,
)
from ..git_read import git_env, git_read

logger = logging.getLogger(__name__)

# Bump this when the index schema changes in an incompatible way.
# v17 (1.108.96): adds `scip_edges` / `scip_unmapped` / `scip_meta` tables
# for compile-time evidence ingest (`import-scip`). Compiler-verified
# reference/implementation edges from a SCIP index file; kept separate
# from the runtime_* family so runtime coverage stats stay purely
# observational. Empty and zero-cost until `import-scip` runs.
# Tables 16-vintage upgrade in place via _migrate_v16_to_v17.
# v16 (1.98.0): adds `runtime_stack_events(symbol_id, source, severity,
# count, first_seen, last_seen)` table for Phase 5 stack-frame ingest.
# Severity ∈ {error, warn, info} per stack frame; lets agents distinguish
# "this symbol fired in 17 error stacks" from "fired once in INFO logging."
# Tables 15-vintage upgrade in place via _migrate_v15_to_v16.
# v15 (1.98.0): adds `runtime_columns(model_name, column_name, source,
# count, last_seen, first_seen)` table for Phase 4 SQL-log ingest.
# Tracks which dbt/SQLMesh model columns are actually read in production
# queries vs. merely declared in the manifest. Tables 14-vintage upgrade
# in place via _migrate_v14_to_v15; existing runtime_calls/edges/imports
# rows are preserved.
# v14 (1.97.0): adds runtime_calls/runtime_edges/runtime_imports/
# runtime_unmapped/runtime_redaction_log tables for Phase 0+ trace
# ingestion. Empty until import_runtime_signal runs.
# v13 (1.96.0): manifest gains `source_roots: list[str]` — the list of
# git-root-relative subdir prefixes that have been walked into this
# index. With v1.96 subdir merging, `index ./packages` then `index
# ./scripts` from one clone coalesce into a single `elastic/kibana`
# index whose `source_roots` is `["packages", "scripts"]` and whose
# file paths are git-root-relative.  v12 indexes had file paths
# relative to the indexed subdir (not the git root); they are
# detected as old-format on first v1.96 indexing run and discarded
# in favour of a fresh git-root-rooted walk.
INDEX_VERSION = 17

# Generation of the SYMBOL EXTRACTION semantics, independent of the storage
# schema above. Bump this when a parser change makes previously extracted
# symbols untrustworthy rather than merely incomplete — the stored rows are
# schema-valid, so INDEX_VERSION cannot express it, and a lower INDEX_VERSION
# would not force anything anyway (only a stored version GREATER than
# INDEX_VERSION is refused).
#
# An index stamped with an older generation gets ONE full re-parse on the next
# index_folder / index_repo call, reported as
# rebuild_reason="parser_generation_upgrade". Written only by the full-save
# path, because only a full corpus parse earns the stamp; an incremental save
# leaves it untouched, so a partially re-parsed index keeps claiming the older
# generation.
#
# gen 1 (1.108.244, #414): 16 extractors sliced a decoded str with tree-sitter
#   BYTE offsets, so every symbol after the first non-ASCII character in a file
#   got a name taken from an unrelated run of source. The wrong name is baked
#   into the symbol id, and re-indexing does NOT fix it — the file content is
#   unchanged, so the incremental path never re-parses it.
#
# gen 2 (2026-08-25): NOT a new defect — the counter simply was not bumped
#   when four parser changes altered which symbols exist. All four are the
#   shape this exists for: the file content is unchanged, so the incremental
#   path never re-reads it and the new symbols never appear.
#     .246 a class field initializer no longer donates members to its class
#     .254 Python package-relative imports built no graph edge
#     .267 Kotlin and Bash constants are extracted
#     #428 Rust, Go, Java and PHP constants are extracted
#
#   ⚠⚠ The 8 indexes measured at generation 1 on 2026-08-25 were
#   PERMANENTLY EXEMPT from repair, because a stamp EQUAL to the constant is
#   indistinguishable from a current one. That is the half with no other
#   remedy, and it is why this is a bump rather than a trigger change:
#   re-running the upgrade more often cannot reach an index that already
#   claims to be current.
#
#   ⚠ Effect size is SMALL and should not be oversold: measured on NestJS at
#   a pinned commit, 0.5% of ids changed (58 gone, 61 new, 10,652 identical).
#   The case is the drift, not corruption.
#
#   ⚠⚠ THE REAL LESSON, and it outlives this bump: this counter is a MANUAL
#   assertion about an AUTOMATED thing, so it drifts silently and the drift
#   is invisible precisely where it matters. Bumping it fixes today and not
#   the mechanism. Deriving it from the extractor sources and the grammar
#   versions is specced in docs/prd-extraction-fingerprint.md; until that
#   exists, ANY parser change that alters which symbols exist must bump this
#   line in the same commit.
#
# gen 3 (1.108.299, #549): Racket `struct` forms now contribute the accessors,
#   predicate, setters and constructors the macro generates — names that occur
#   NOWHERE in the file text, so they exist in an index only if synthesised.
#
#   ⚠ #548 shipped Racket itself WITHOUT a bump and that was correct: `.rkt`
#   was `wrong_extension` in every existing index, so the language arrived
#   through DISCOVERY. This one is the opposite case and the distinction is
#   the whole test — 1.108.297 and 1.108.298 both parse `.rkt`, so an index
#   built by either holds Racket files at generation 2 with the old symbol
#   set, the content is unchanged, and the incremental path will never re-read
#   them. Coverage does not need a bump; extraction does.
#
#   ⚠ Scope is NARROW and should not be oversold: `.rkt`/`.rktl`/`.rktd` only,
#   and the window of affected indexes opened on 2026-08-24. It is bumped
#   anyway because a stamp equal to the constant is unrepairable later, which
#   makes the cheap decision now and the impossible one afterwards.
#
# gen 4 (1.108.300, #550): `from . import <sibling>` now builds an edge to the
#   SIBLING MODULE instead of to the package's `__init__.py`, and a Python file
#   whose prose contains a line starting `import ` no longer loses every edge it
#   has to an IndexError.
#
#   ⚠ Import EDGES, not symbols, and the counter covers them: `.254` (Python
#   package-relative import edges) was one of the four changes that justified
#   gen 2, on the identical argument. File content is unchanged, so incremental
#   never re-reads, and the edges that were never built stay never built.
#
#   ⚠ Effect is the largest yet measured for this counter and is not a drift
#   argument: 87 sibling edges on this repo's own `src/` that did not exist, 30
#   modules made reachable, and the reporter measured `find_dead_code` going
#   from 42 dead files to 22 -- i.e. 20 live files were being reported dead.
#   Two bumps in two releases is the cost of the mechanism being manual, which
#   is the standing complaint above, not a reason to skip one.
#
# ⚠ The Racket extraction changes of 2026-08-27 (the `#lang` gate,
#   `define-struct` supertype headers, `define-generics`, docstring adjacency,
#   call references ...) did NOT bump this counter, although every one alters
#   what unchanged `.rkt` content yields and the gate REMOVES fabricated
#   symbols that a 1.108.297-.301 index still holds. The counter is one
#   integer for the whole tree, so a bump re-parses every language for
#   everybody, and Racket support was three days old with (as far as anyone
#   knows) one user. Gens 5 and 6 below, bumped the same day for other
#   languages, carry every existing index through the full re-parse anyway;
#   what remains is the narrower, forward-looking mechanism in
#   `CodeIndex.racket_config_digest`: an index built before the stamp existed
#   has NO such meta key, and a local index holding Racket files with no key
#   re-parses once (`tools/_utils.racket_reparse_reason`). Unlike a skipped
#   bump, that stays repairable later -- an absent key is detectable at any
#   date, where a stamp equal to the constant is not.
#
# gen 5 (1.108.302-dev): RUST EXTRACTION -- three definition classes that
#   yielded no symbol at all.
#
#   `union Foo { .. }` was absent from RUST_SPEC entirely; a trait method with
#   a signature and no default body is a `function_signature_item`, a different
#   node type from `function_item`, so the half of a trait an implementor MUST
#   provide was the half we could not find; and a `const`/`static` inside a
#   function body was excluded by the locals gate.
#
#   ⚠⚠ SYMBOLS on UNCHANGED CONTENT, which is the clearest case this counter
#   has. Unlike `.mts`/`.cts` (an extension nobody had parsed, so coverage
#   arriving through DISCOVERY) and unlike #548's Racket (same), every `.rs`
#   file in an existing index was already parsed at gen 4 with the old symbol
#   set. Incremental never re-reads unchanged content, so without a bump those
#   definitions stay missing forever.
#
#   ⚠ Measured on ripgrep @ 3fce3b5b: 3474 -> 3514 symbols (+1.2%), coverage
#   95.0% -> 95.8%, and `missing_unexplained` went from three kinds to none.
#   `benchmarks/rust_fidelity/` is the artifact; `extra` and `wrong_span` stay
#   at 0 either side.
#
# gen 6 (1.108.303-dev): max_nesting could not see Python's control flow.
#
#   `_max_nesting_depth` counted BRACKETS to stay language-agnostic. In a brace
#   language `{` tracks blocks; in Python `if`/`for`/`while` open a block with a
#   colon and an indent and contribute NO bracket depth, so the field reported
#   the deepest EXPRESSION instead -- a different quantity under the same name.
#
#   ⚠⚠ Measured on this repo's `index_folder`: brackets 3, AST truth 6. An
#   underreport by HALF on the one axis that separates a wide flat dispatcher
#   from deeply tangled logic, i.e. it supported the opposite conclusion about
#   the symbol. Now max(bracket, indentation), which can only raise a depth, so
#   brace languages and minified bodies are unchanged.
#
#   ⚠ SYMBOLS on UNCHANGED CONTENT again, same argument as gen 5: max_nesting is
#   stored per symbol, incremental never re-reads unchanged files, so without a
#   bump every existing index keeps the wrong depth forever.
#
#   ⚠ Second bump in two releases. That is the cost of this counter being
#   MANUAL, not a reason to skip one -- and the value is user-facing via
#   get_symbol_complexity, get_hotspots, get_extraction_candidates and
#   get_pr_risk_profile. It feeds NO score, so no grade moves.
# gen 7 (1.108.303-dev): Rust impl methods had no owner.
#
#   `impl Foo { fn new }` and `impl Bar { fn new }` both emitted a bare `new`,
#   kind `function`, parent None -- distinguished only by a `~1`/`~2` suffix on
#   the id. The trait's own declaration qualified correctly (`T.go`), so traits
#   had an owner and impls did not. `impl_item` sat in `symbol_node_types`
#   mapped to "class" for the extractor's whole life and never produced one
#   symbol, because no `name_fields` entry could name it -- and a container
#   becomes a parent only if it EMITTED one.
#
#   ⚠⚠ Measured on ripgrep @ 3fce3b5b: 1,331 of 3,514 symbols (37.9%) shared a
#   bare name with a sibling in the SAME file, across 44 of 110 files.
#   `crates/core/flags/defs.rs` alone repeated `is_switch` 108 times, one per
#   flag. After: 55 (1.6%). Also +3 symbols -- `associated_type` (a trait's
#   `type Carried;`) was absent from the spec, the same shape as gen 5's
#   `function_signature_item`.
#
#   ⚠⚠ The fidelity harness scored all of this as a PERFECT run and could not
#   have done otherwise: it keyed bare names in a SET, and a set cannot count.
#   Proven by deleting the second symbol of every duplicated name in the
#   fixtures -- `extra` and `missing` did not move. `undercount` and
#   `qual_mismatch` now gate at 0 beside them, and the oracle emits `qual`.
#
#   ⚠ SYMBOLS on UNCHANGED CONTENT, third time running: `qualified_name`,
#   `kind` (2,199 Rust symbols promoted `function` -> `method`) and `parent`
#   are all stored per symbol. `search_symbols`, `find_references` and
#   `check_rename_safe` all read them, so an unbumped index keeps answering
#   `Foo::new` and `Bar::new` as one name forever.
#
# gen 8 (#732): KOTLIN PROPERTIES -- a class indexed with its methods and none
#   of its state.
#
#   `property_declaration` was in `KOTLIN_SPEC.constant_patterns` and not in
#   its `symbol_node_types`, so `val owner`, `var balance`, a `private val` and
#   a top-level `val` yielded no symbol at all. A data class -- whose entire
#   surface is properties -- was an empty name in the index.
#
#   ⚠⚠ SYMBOLS on UNCHANGED CONTENT, gen 5's case exactly: every `.kt` file in
#   an existing index was already parsed at gen 7 with the old symbol set, and
#   incremental never re-reads unchanged content, so without a bump Kotlin
#   properties stay missing forever for everyone who already has an index.
#
#   ⚠⚠ **This bump also repairs #698, which SHIPPED IN 1.108.319 WITHOUT ONE.**
#   `abstract_class_declaration` was absent from both TypeScript specs, so
#   every abstract class was missing and its methods lost their owner -- the
#   same unchanged-content case -- and the released fix reaches only files that
#   have changed since. The counter is one integer for the whole tree, so the
#   re-parse this bump forces carries that fix to existing indexes too. It is
#   named here rather than left as a silent side effect, because a repair
#   nobody recorded is indistinguishable from one that did not happen.
#
#   ⚠⚠ **It carries #821 too, by the same rule and for the same reason.** A
#   member of a renumbered twin held its owner's PRE-renumbering id -- an id no
#   symbol carries -- and the fix changes `parent` for content that has NOT
#   changed, so an existing index keeps the dangling pointers until something
#   forces a re-parse. Gen 8 was unreleased when #821 merged, so this counter
#   already covers it; the line is here because the rule is to NAME the
#   repairs a bump carries, not to rely on one that happened to be open.
#
#   ⚠⚠ **And #797: C struct and union members.** New SYMBOLS on unchanged
#   content, gen 5's and gen 8's Kotlin case in a third language -- every `.c`
#   file already indexed holds its structs as bare names until re-parsed.
#
#   ⚠⚠ **And #823: every name of a C/C++ `typedef int A, B;`**, new symbols on
#   unchanged content again, plus one MOVED id: a C function-pointer typedef
#   was named the literal `(*Cb)` and is `Cb` now, so its old id resolves to
#   nothing until the file is re-parsed.
#
#   ⚠⚠ **And #830: a C-family type REFERENCE is no longer a declaration.**
#   The other direction: symbols DISAPPEAR on unchanged content. Every `.c`,
#   `.cpp` and `.ino` file already indexed keeps a fabricated `type` for
#   each `struct S` it merely mentions (a field type, a parameter, a cast, a
#   forward declaration) until re-parsed, and a consumer asking where `S` is
#   defined keeps getting that file.
#
#   ⚠⚠ **And #826: spans MOVE for every grouped Go `var`/`const`.** Each name
#   in a `const ( ... )` / `var ( ... )` block recorded the whole block; it
#   records its own spec now, so an already-indexed `.go` file serves the
#   block for every one of those names until re-parsed.
#
#   ⚠⚠ **And #827: every templated C++/Arduino class and struct gains its
#   `;`.** `byte_length` and `content_hash` move by one byte on unchanged
#   content (and `end_line` where the `;` sits on its own line); an
#   already-indexed template serves the fragment until re-parsed.
#
#   ⚠⚠ **And #819/#820: a Dart `extension type` and its members, and an
#   enum body's data members**, are NEW symbols on unchanged content; an
#   already-indexed `.dart` file serves a bare `doubled` with no owner and no
#   `Meters` until re-parsed.
#
#   ⚠⚠ **And #809/#811: Zig, PowerShell and MATLAB class members.** New
#   symbols (every struct field, class property and `properties` entry) and
#   populated `parent`s on unchanged content, plus one MOVED id: a Zig `fn`
#   inside a container was `function` and is `method`, so its old id
#   resolves to nothing until the file is re-parsed.
#
#   ⚠⚠ **And #812: Pascal, F# and Nim class members.** Every field, method
#   and property of a Pascal class or record, an F# type and a Nim object
#   is a NEW symbol on unchanged content, plus one MOVED id: a Pascal
#   class-scoped `const` was emitted bare (`LIMIT`) and is `TAudit.LIMIT`
#   with an owner, so its old id resolves to nothing until re-parsed.
#
#   ⚠⚠ **And #824: every type after the first in an F# `type ... and ...`
#   chain, and every binding after the first in a `let rec ... and ...`
#   chain, is a NEW symbol** on unchanged content; the FIRST type of a
#   chain MOVES its span (the whole statement -> its own definition) and
#   with it its `signature` (`type A() =` -> `A() =`, the keyword dropped)
#   while its id does not. An already-indexed `.fs` file serves the first
#   name alone until re-parsed.
#
#   ⚠⚠ **And #841: a Zig `packed`/`extern` struct or union (and `opaque`)
#   MOVES from `constant` to `class`/`type`** on unchanged content, and its
#   fields and fns are NEW owned symbols; and in the OTHER direction a
#   constant whose initializer's text merely begins with `struct`, `enum`
#   or `union` (`const V = struct_like;`) was a fabricated `class`/`type`
#   and MOVES to `constant`. An already-indexed `.zig` file serves the old
#   answer for both until re-parsed.
#
#   ⚠⚠ **And #837: spans MOVE for every name of a multi-declarator JS/TS/TSX
#   `let`/`const`/`var`** (and of a `const f = () => ..., g = ...` function
#   pair): each records its own `variable_declarator` instead of the whole
#   statement, so `byte_offset`, `byte_length`, `signature` and
#   `content_hash` change on unchanged content while the id does not; an
#   already-indexed file serves the whole statement for each name until
#   re-parsed.
#
#   ⚠⚠ **And #835: every C prototype is a NEW `function` symbol** on
#   unchanged `.c` content (a prototype whose definition is in the same
#   file yields nothing, so no definition's id moves); an already-indexed
#   `.c` file answers nothing for a prototype until re-parsed. ⚠ In a `.h`
#   that resolves to C, one id MOVES: two prototypes of one name were
#   `f#function~1`/`~2` and are one `f#function` (the second is a mention
#   of the first). A prototype beside its definition in a `.h` was already
#   one symbol on the released tree and still is (measured in review).
#
#   ⚠⚠ **And #833/#798: every C++/Arduino type, field and method declared
#   inside a FUNCTION BODY moves.** A local of a free function was a
#   file-scope symbol (`S`) and is `f.S`; a local of a member function was
#   qualified under the class (`K.L`) and is `K.m.L`. An already-indexed
#   file serves the old ids until re-parsed.
#
#   ⚠⚠ **And #807: every Kotlin FILE-SCOPE property's id moves.** It was
#   `name#property` and is `name#constant` for a `val` whose value is its
#   initializer, `name#variable` for a `var` and for a `val` whose read runs
#   code (a getter, an extension property, a delegate). Names, spans and
#   signatures are unchanged; class, object, companion and object-literal
#   members keep `#property`. ⚠ EVERY symbol whose parent is a file-scope
#   property keeps its own id, but its `parent` moves with the owner's new id
#   (`#property` -> `#constant` or `#variable`): an object literal's members
#   and a local function or class, anywhere in the property's initializer,
#   delegate or same-line accessor (`val o = object { val b = 2 }`, `var h:
#   Any = object { ... }`, `val l = run { object : R { ... } }`, `val f = run
#   { fun g() = 1; g() }`, `val g by lazy { class L }`, `val a: Any get() {
#   return object { ... } }`).
#   An already-indexed file serves the old ids until re-parsed.
#
#   ⚠⚠ **And #803: a JS/TS/TSX class EXPRESSION is a `class` named by its
#   binder.** `const C = class {}` moves `C#constant` (or `C#variable` for a
#   `let`) to `C#class`; its methods move from a bare `m#method` to
#   `C.m#method` and its fields appear (`C.x#field`). An anonymous `export
#   default class`, TS `export =` and `module.exports = class` are `default`
#   (a named one keeps its own name, `module.exports = class S` is `S`);
#   `obj.P = class` is `P`. A class expression NOTHING binds is unchanged.
#   The same moves reach every file whose script is re-parsed as JS/TS: Astro
#   frontmatter, Razor `<script>` blocks and template-underlying JS. Member
#   spans are unchanged; the new class symbol spans its binder's statement
#   (a `const C = class` spans exactly what `C#constant` did).
#
#   ⚠⚠ **And #802: a TypeScript constructor PARAMETER PROPERTY is a member
#   of its class.** `constructor(private readonly svc: Svc) {}` adds
#   `C.svc#constant` (`readonly`) or `C.svc#field`, owned by the class and
#   spanning the parameter. The symbols are new, in `.ts`/`.tsx`
#   files and every script re-parsed as TypeScript (Astro frontmatter,
#   template-underlying TS). A member of a class with no symbol is withheld.
#   One id moves: a STATIC member sharing the name (`static a` beside
#   `constructor(public a)`) goes from `C.a#field` to `C.a#field~1` or
#   `~2`, by source order.
#
#   ⚠⚠ **And #754: a Swift `deinit` is a method of its type.** It was declared
#   and never emitted (the grammar names nothing); `Holder.deinit#method` is
#   new, spanning the declaration. Nothing moves.
#
#   ⚠⚠ **And #759: a PHP enum case is a `constant` of its enum.**
#   `Suit.Hearts#constant` is new, pure or backed. Nothing moves.
#
#   ⚠⚠ **And #843: a Nim routine whose name is wrapped is indexed.** An
#   exported routine (`proc runIt*`, every routine kind) and an operator
#   (``proc `+`*``, ``proc `$` ``, named without backticks) were skipped and
#   are new `function` symbols. One reader, `_declared_name`, now serves
#   routines, types and object fields, so three kinds of id MOVE: a type
#   was named by its declaration's TEXT, which holds type parameters and
#   pragmas (`G*[T]#type`, `Inh {.inheritable.}#type`, and every field id
#   built on them) and is `G#type` / `Inh#type` (#847); a backticked type or field keeps no backticks
#   (`` `Weird`#type `` is `Weird#type`, `` Node.`from` `` is `Node.from`), and
#   an exported backticked field (`` `type`*: string ``), dropped before, is new.
#
#   ⚠⚠ **And #844/#846: one reader for a Pascal declared name.** New: a
#   method body (`function TAudit.RunIt ... begin ... end;`, a `method` of
#   its class), a generic type (`TBox<T>` is `TBox#class`, parameters in the
#   signature) and its members, a generic method and a free generic function
#   (`F<T>`, `Max<T>`), and a helper's members (the helper still `TH#type`).
#   Ids MOVE for two reasons. SCOPE: a generic type or helper was skipped
#   but its body walked with the ENCLOSING owner, so what sat there one
#   scope too high now carries its owner (`C#constant` is `TBox.C#constant`,
#   `TIn#class` is `TBox.TIn#class`, `TO.P#method` is `TO.TI.P#method`).
#   ORDINALS: symbols sharing a qualified name and kind are `~1..~N` in
#   document order, unsuffixed when alone, so every name whose set changed
#   renumbers: `TAudit.RunIt#method` is `~1` beside its body's `~2`,
#   `TProc#type` is `~1` beside `TProc<T>`, a twin left alone loses its
#   suffix, and a `~N` can name a DIFFERENT symbol than before.
#
#   ⚠⚠ **And #845 (Pascal): an interface's members are indexed.** `declIntf`
#   is walked, so `IFoo.Bar#method` and `IFoo.Q#property` are new. The
#   interface stays `IFoo#type`. Ids MOVE by the same two causes. SCOPE:
#   the unentered body was walked with the ENCLOSING owner, so whatever it
#   emitted moves into the interface (nested in a type, its members:
#   `TOuter.Foo` is `TOuter.IInner.Foo`; with no owner, a grammar-only
#   `const` or type: `K#constant` is `IFoo.K#constant`). ORDINALS: a name
#   whose twins changed renumbers (a twin left alone loses its suffix; a
#   grammar-only `procedure IFoo.Bar` body is `~2`). A top-level interface
#   of routines and properties moves nothing.
#
#   ⚠⚠ **And #845 (F#): abstract slots, `interface ... with` members and
#   `new()` constructors are indexed** (`IShape.Area#property`,
#   `C.Dispose#method`, `C.C#method`), and so are `interface ... end` and
#   `delegate of` types (`I#type`, `D#type`) and a `struct ... end` body.
#   A type chained by `and` to one of those spans its own definition now. The old walk emitted nothing from
#   them, so nothing moves by scope; ids MOVE by ORDINALS where a concrete
#   member gains a twin (`default this.Name` beside `abstract Name`:
#   `C.Name#property` is `~1`/`~2`).
#
#   ⚠⚠ **And #848: F# is parsed by the pinned `tree-sitter-fsharp` wheel,
#   not the pack's grammar**, which failed to parse nearly half of real F#
#   files and error-recovered the rest into the shapes the old ids record.
#   Nearly every F# id in a file the pack could not parse MOVES. SCOPE: a
#   module the pack flattened nests again (`DisallowedAssignmentArgs#type`
#   is `LegacyValidations.DisallowedAssignmentArgs#type`), and a `let`
#   inside a body the pack hoisted to the top is not indexed, as it never
#   was on a clean parse. NEW: members after `static member val ... with
#   get, set`, whole functions and types the pack dropped, and a bodiless
#   `type X`. NAMES: an annotated function (`let g (y: int) : int`) is `g`
#   under the new grammar, and a type's access modifier left its name
#   (`internal X#type` is `X#type`). ORDINALS renumber wherever a name's
#   set changed.
#
#   ⚠⚠ **And #850: a C-family variable with a function-shaped declarator
#   or a lambda initializer is not a function.** LEAVE: a block-scope
#   `fp#function` or `l#function` (a local emits nothing), and, in C++ and
#   Arduino, any variable initialised with a lambda holding a function
#   declarator (Arduino: every lambda), at any scope. RENAME: a declaration
#   naming a variable then a prototype is the prototype (`void (*ga)(int),
#   gb(int);` in C++ and Arduino: `ga#function` is `gb#function`, and
#   `N.ga` is `N.gb` in a namespace). NEW: anywhere outside a class body
#   (file, namespace, `extern "C"`, template and block scope), in C, C++ and
#   Arduino alike, `int x, y(int);` gives
#   `y#function` and `void (*ga)(int), gb(int);` in C gives `gb#function`,
#   where all three gave nothing. ORDINALS renumber wherever a
#   name's set changed. A file-scope `int (*gfp)(int);` stays (#755).
#
#   ⚠⚠ **And #852: a C-family prototype list binds every name.** NEW: `g#function`
#   beside `f#function` for `int f(int), g(int);`, at every scope a
#   `declaration` reaches, in C, C++ and Arduino. ORDINALS: a C++ overload
#   pair `int f(int), f(double);` is `f#function~1`/`~2` where it was
#   `f#function`. In C++, Arduino and any `.h` (never a `.c`), a later
#   declarator whose parameter could be a constructor argument (a type name
#   with no declared parameter name) binds nothing extra (LEDGER L-25).
#
#   ⚠⚠ **And #856: an F# non-`rec` `let ... and ...` chain binds every
#   name.** NEW: `b#constant` for `let a = 1 / and b = 2` at module level,
#   and in a type body `T.b` PLUS every member after the chain (`T.M`),
#   which the grammar's error recovery had swallowed. Each binding records
#   its own bytes. A `#if` branch pair binds `~1`/`~2` twins. MOVES: in a
#   named module every member after the chain returns to the module
#   (`c#constant` -> `M.c#constant`). No id moves on #848's four-project
#   corpus.
#
#   ⚠⚠ **And #858: a Kotlin accessor on its own line owns its body.** SPANS
#   widen: a property whose getter/setter the grammar spilled into a sibling
#   (or an own-line `by` delegate) now covers it, as the one-line form always
#   has (203 properties on four
#   projects, none narrowed). MOVES: what the accessor declares gets the
#   property as owner (`FakeFileSystem.now#method` ->
#   `FakeFileSystem.clock.now#function`; at file scope `gg` -> `g.gg`).
#
#   ⚠⚠ **And #861: a class in a Vue or Svelte `<script>` owns its members.**
#   NEW: every member a `.ts`/`.js` file of the same script publishes
#   (`Svc.m#method`, `Svc.x#field`, `Svc.a#field`). MOVES: a class-valued
#   binding is a class (`C#constant` -> `C#class`); abstract, anonymous-default
#   (`default#class`), `module.exports =` and `X.P =` classes are new; a class
#   in a method body loses its bare `Inner#class` duplicate. The class symbol keeps
#   its id and gains real bytes, a hash and the generic signature. No id
#   moves on 2,020 `.vue`/`.svelte` files of two projects (none has a
#   script class; re-measured on the final extractor).
#
#   ⚠⚠ **And L-37: a class in an Astro frontmatter or `<script>`, or a Razor
#   `<script>` or `@code` block, owns its members.** No id moves; only
#   `parent` changes (`Comp.K.k` was owned by `Comp`, now by `Comp.K`).
#
#   ⚠⚠ **And L-40: a Vue/Svelte class expression bound to nothing publishes
#   its members.** NEW: `m#method` (and fields) for
#   `new (class { m() {} })()`, `register(class {...})`, `[class {...}]`,
#   owned by the component, as a `.js` file publishes them bare. MOVES: a
#   same-named symbol already published is numbered beside it (an Options
#   `methods: { m() {} }` goes `m#method` -> `m#method~1`).
#
#   ⚠⚠ **And L-38: a Vue/Svelte hand walk stops at a method or generator
#   body.** GONE: a bare `K#class` for a class inside an object method,
#   getter, generator method or `function*` (a `.js` file names it
#   `setup.K`), and a helper function declared inside a method or a
#   function/generator EXPRESSION (`inc#function` for
#   `setup() { function inc() {} }`; `inner` in `function () {...}`).
#
#   ⚠⚠ **And L-39: a Vue or Svelte `lang="tsx"` script is read as TSX.**
#   NEW: what JSX used to hide (`g#function`, `f#function` beside a
#   `return <b/>`). GONE: a stray `K#class` that error recovery published
#   from inside a function, and what follows an old-style `<T>x` cast (not
#   valid TSX; a `.tsx` file already drops it). Other scripts are unchanged.
#
#   ⚠⚠ **And L-42: a Vue/Svelte function-valued binding is a function.**
#   NEW: `f#function` for `const f = () => 1` / `= function () {}`, owned by
#   the component, as a `.js` file publishes it. MOVES: a same-named
#   `function h` is numbered beside the binding (`h#function` ->
#   `h#function~1`), as in a `.js` file; the corpora hold no such pair.
#
#   ⚠⚠ **And L-36/L-43: a Vue Options script keeps its top-level
#   declarations, and a `defineComponent({...})` script its options.**
#   NEW: functions, bindings and types beside an options object; the
#   options of `defineComponent({...})`, `Vue.extend({...})` and a
#   default export wrapped in `as`/`satisfies`/parentheses/`!`/`<X>`;
#   `data()` and
#   `data: function () {}`. MOVES: an options member (`props`, `data`)
#   and a same-named top-level declaration are numbered `~1`/`~2`, so
#   whichever was published alone moves (`props#constant` ->
#   `props#constant~1`, `data#function` -> `data#function~1`).
#
#   ⚠⚠ **And L-44: a Vue component reads every `<script>` block.** NEW:
#   everything in the second block (usually `<script setup>`), and a
#   component whose first block is a bodiless `<script src>`. MOVES: a
#   name declared in both blocks is numbered `~1`/`~2`.
#
#   ⚠⚠ **And L-07: a C++ out-of-class definition is a member.** MOVES:
#   `run#function` for `int A::run() {}` becomes `A.run#method` (owned by
#   `A` when `A` is in the file); a body and its in-file declaration are
#   numbered `~1`/`~2`; a declaration numbered only because its body shared
#   its bare name loses the suffix. `ns::f` bodies gain their namespace.
#   Members of `namespace a::b { }` move from `a::b.A` to `a.b.A`.
#
#   ⚠⚠ **And L-45: a C-family class behind an export macro is a class.**
#   MOVES: `Status#function` for `class LEVELDB_EXPORT Status {}` becomes
#   `Status#class`, and its members gain their owner.
#
#   ⚠⚠ **And L-47: a C-family enum behind an export macro is an enum.**
#   MOVES: `enum class API E { A };` gains `E#type` where it published
#   nothing; in a class body `S.E#field` becomes `S.E#type`; C's
#   `E#function` for `enum API E { A };` becomes `E#type`, and C's
#   `cs#function` for the array `enum Color cs[2] { RED, GREEN };` goes.
#
#   ⚠⚠ **And L-46: a C++ type defined with a qualified name is its owner's
#   member.** MOVES: `Impl#class` for `class Widget::Impl {}` becomes
#   `Widget.Impl#class` (parent `Widget` when it is in the file) and its
#   members follow; `W::I#type` for `struct a::W::I` becomes `a.W.I#type`; an
#   out-of-line specialisation `B<int>` becomes `A.B`, so two of one
#   template in a file (`std::hash<A>`, `std::hash<B>`) are `std.hash~1`/`~2`;
#   `A::B#class` for `class ::A::B` becomes `A.B#class`; an existing id can
#   gain a `~N` when a moved type now shares its name.
#
#   ⚠⚠ **And L-52: a C++ header of namespaced declarations is read as C++.**
#   MOVES: in such a `.h`, `n#function` and bare `f#function` rows from the
#   C misparse become `n.f#function`, `n.A#class` and `n.A.f#method`.
#
#   ⚠⚠ **And L-54: a C++ template specialisation keeps its arguments.**
#   MOVES: `hash#type~1`/`~2` for `hash<A>`/`hash<B>` become `hash<A>#type`
#   and `hash<B>#type`, their members follow, and ids numbered only because
#   specialisations shared a bare name lose the `~N`. This SUPERSEDES the
#   L-46 lines above for specialisations: against v1.108.319, an out-of-line
#   `std::hash<A>` goes from `hash<A>` to `std.hash<A>`, and `A::B<int>`
#   from `B<int>` to `A.B<int>`. An out-of-line body in a file without its
#   class keeps the arguments too (`hash<A>.h`, no parent); a member
#   specialised under `template <>` (`FloatingPoint<float>::Max`) is
#   `FloatingPoint<float>.Max` owned by the primary.
#
# 9 (#876): a Python dynamic import is an import EDGE. `__import__("x")` and
#   `importlib.import_module("x")` with a literal target, or a literal passed
#   one step into a parameter that feeds one, gain an edge to `x`; a target
#   still not a literal is recorded as a `dynamic_unresolved` marker edge,
#   with its scope, which `blast_verdict` reads: a scope reaching the file
#   refuses an empty walk, an opaque one is disclosed. ⚠⚠ No symbol id
#   moves; only `files.imports` changes, on UNCHANGED content, so an existing
#   index gains the edges only by a re-parse (Standing lesson 08-05).
#
# 10 (L-126): a dbt macro, test, snapshot or materialization, and a Jinja or
#   Twig `macro`/`block`, takes the `{# comment #}` that ends directly above
#   it as its docstring. Every such directive after the first documented one
#   carried the FIRST comment of the file. ⚠⚠ No symbol id moves; only
#   `docstring` (and a summary built from it) changes, on UNCHANGED content.
#
# 11 (L-129, L-130, L-131): three more rules for that docstring. A comment
#   that trails code on its line is not the next directive's; a `{#` inside
#   `{{ ... }}` or `{% ... %}` opens no comment; and a whitespace-control
#   mark is dropped only for its own dialect (`+` Jinja and dbt, `~` Twig).
#   ⚠⚠ No symbol id moves; only `docstring` changes, on UNCHANGED content.
#
# 12 (L-159): a call through a receiver records the METHOD. In Go, Java, Rust,
#   Ruby and C# `t.Recv()` recorded `t`, so a method read as never called and
#   a function named like a receiver read as called. ⚠⚠ No symbol id moves;
#   only `call_references` changes, on UNCHANGED content, and the dead-code
#   and call-hierarchy tools read nothing else for these languages.
#
# 13 (L-164): a call written inside a Rust macro invocation is recorded. The
#   grammar leaves a macro's arguments as tokens, so `assert_eq!(f(x), y)`
#   recorded no call of `f`. ⚠⚠ No symbol id moves; only `call_references`
#   changes, on UNCHANGED content.
#
# 14 (L-166): a Java constructor's `super(...)` records the superclass's
#   constructor, by the name the class extends. It recorded nothing, so the
#   constructor of a class that is only subclassed read as never called.
#   No symbol id moves; only `call_references` changes, on UNCHANGED content.
#
# 15 (L-170): a C# `new Made(...)` records the class it creates. It recorded
#   nothing, so a C# constructor read as never called however often its class
#   was created. No symbol id moves; only `call_references` changes, on
#   UNCHANGED content.
#
# 16 (L-171): a Go call the grammar reads as a conversion to a generic type
#   (`Generic[int](1)`, `fs[i](1)`) records what it calls. It recorded
#   nothing. No symbol id moves; only `call_references` changes, on UNCHANGED
#   content.
#
# 17 (L-172): a Ruby method called with no receiver and no arguments
#   (`settings`) records a call where the method around it has introduced no
#   local of that name. It recorded nothing unless it was a receiver. No
#   symbol id moves; only `call_references` changes, on UNCHANGED content.
#
# 18 (L-173 item 7): a JavaScript or TypeScript call through a string key
#   (`t["m"]()`) records the member. It recorded the container. No symbol id
#   moves; only `call_references` changes, on UNCHANGED content.
#
# 19 (L-176): a Python `from x import (...)` spread over several lines, or
#   continued with a backslash, records the names it imports. It recorded
#   none, so `find_references` missed every name imported that way. No symbol
#   id moves; only `files.imports` changes, on UNCHANGED content.
#
# 20 (follow-up to #1012): a Web Forms attribute value may be single-quoted or
#   unquoted. A page whose directive or server control uses either form gains
#   its codebehind and handler edges, its control symbols and its server-script
#   symbols, on UNCHANGED content.
#
# 21: a `///` XML doc comment (C#, AL) summarises as the sentence
#   inside its `<summary>`, not the literal tag. No symbol id moves; `summary`
#   changes on UNCHANGED content, and an AL `docstring` keeps its XML as a C#
#   one does (an empty stub stays no docstring); a doc comment of only
#   sections such as `<inheritdoc/>` falls to the signature. ⚠⚠ The bump alone
#   repairs nothing: a re-parse REUSES the stored summaries of unchanged files,
#   so `_indexing_pipeline.preservable_summaries` no longer carries over one
#   stored beside a docstring -- free to recompute, because no AI summarizer is
#   ever given a symbol with a docstring. Paid AI summaries are still kept. ⚠ An
#   AL `<Summary></Summary>` or `<summary/>` stub loses its docstring here, so
#   with AI enabled it costs one summarizer call on this re-parse, as a fresh
#   index would.
#
# 22: a T-SQL/Sybase stored procedure or trigger is a symbol (recovered by
#   source scan), a bracket-quoted name is `schema.name`, and a SQL table,
#   view or index has its own kind instead of `type`. ⚠⚠ Symbol ids MOVE:
#   `type` -> `table`/`view`/`index`, and `dbo].[X` -> `dbo.X`.
#
# 23: a SQL file is parsed one batch (`GO` / `/`) at a time, so one
#   unparseable statement no longer loses every object after it, and named
#   constraints, Sybase rules, defaults and `sp_addtype` types are symbols.
#   ⚠⚠ The rows change on UNCHANGED content: objects that were lost appear.
#
# 24 (L-188): git blame's property names (`last_author`, `last_modified`) are
#   no longer search keywords. `keywords` changes on UNCHANGED content, and
#   enrichment runs only on re-parsed files, so without this bump an edited file
#   would drop them while untouched files kept them: one index holding both
#   states, the ranking skew the fix removes.
#
# 25 (L-177): import forms that recorded no names, or no edge, record them --
#   a Python `import` continued by a backslash, a Scala selector, a PHP group
#   use, a Haskell import list, a Dart `show`, a destructuring `require` and a
#   Kotlin `as` import. `files.imports` changes on UNCHANGED content, so a
#   re-parse is the only way an existing index gains the names.
#
# 26 (#1177): a Flask `@x.route(..., methods=[...])` reports the verbs it
#   names, not always `GET`. The decorator-routes context (`ecosystem_context`
#   and the file summary's route line) changes on UNCHANGED content, and
#   enrichment runs only on re-parsed files, the generation-24 shape. ⚠ The
#   bump does not rewrite a stored AI summary that already says GET: a
#   re-parse keeps paid AI summaries (see 21), so those need
#   `summarize_repo(force=true)`.
# 27 (L-202): a XAML view with `x:Class` gains an edge to its code-behind,
#   carrying the class and the handler names its markup wires. `files.imports`
#   changes on UNCHANGED content, so a re-parse is the only way an existing
#   index gains the edge (the generation-25 shape).
# 28 (#1315): C-family `#import`, `#include_next`, an indented `#include` and
#   `# include` are edges. `files.imports` changes on UNCHANGED content (the
#   generation-25 shape). The resolver half of #1315 needs no re-parse.
# 29 (L-263, L-291): a JS/TS function assigned to a member at module scope is a
#   symbol (`res.send = function () {}`, `exports.f = ...`,
#   `Foo.prototype.m = ...`), and a bound function's signature is its header,
#   not its body. Symbols and signatures change on UNCHANGED content.
# 30 (#1374): a `;`-terminated Java or Kotlin import followed by a carriage
#   return or trailing spaces is an edge; the import pattern stopped there,
#   so a CRLF checkout lost every Java import. `files.imports` changes on
#   UNCHANGED content (the generation-25 shape). The resolver half of #1374
#   (JVM source roots, `.java`/`.kt`) needs no re-parse.
# 31 (#1375): a Java or Kotlin wildcard import is an edge: `import a.b.*`
#   becomes one `a.b.Name` edge per type name the file uses, and
#   `import static a.b.C.*` an edge to `a.b.C`. `files.imports` changes on
#   UNCHANGED content (the generation-25 shape).
# 32 (#1377): a Java or Kotlin file's own package is an implicit wildcard
#   import, so each type name the file uses becomes a `<package>.Name` edge
#   marked `same_package`. `files.imports` changes on UNCHANGED content (the
#   generation-25 shape).
# 33 (L-360): an import edge keeps the aliases its statement wrote, as
#   `aliases: {local: imported}` (Python `from m import a as b`, JS/TS
#   `import { a as b }` and a destructured `require`, Kotlin `import a.B as C`,
#   Rust `use a::b as c`, Gleam `import m.{f as g}`), so the call graph can
#   match a call written under the local name. `files.imports` changes on
#   UNCHANGED content (the generation-25 shape).
# 34 (L-362): a Rust file records one import edge per `use` path, keyed on
#   the whole path rather than its first segment, and the specifier drops
#   ` as c` and a trailing `::*`. `files.imports` changes on UNCHANGED
#   content (the generation-25 shape). The resolver half (`crate::`,
#   `self::`, `super::` to a file) needs no re-parse.
# 35 (L-366): a path inside a Rust `use` brace group (`use crate::{a::b}`,
#   nested groups included) is an edge of its own, where the whole tree
#   recorded the specifier before the first brace. `files.imports` changes
#   on UNCHANGED content (the generation-25 shape). The resolver half
#   (a nested crate's `tests/`, a crate with lib.rs and main.rs) needs
#   none. Sibling workspace crates are NOT resolved (L-367).
# 36 (#1629): a Rust `use` whose brace group holds a `//` or `/* */`
#   comment is an edge; the first `/` ended the match and the statement
#   made none. A body also stops at the next `use` keyword. `files.imports`
#   changes on UNCHANGED content (the generation-25 shape).
# 37 (L-377): a Scala import rename records `aliases: {local: imported}`
#   (`import a.b.{C => D}`, `{C as D}`, and Scala 3's `import a.b.C as D`,
#   now recorded as `a.b` with names `[C]`, like the brace form).
#   `files.imports` changes on UNCHANGED content (the generation-25 shape).
# 38 (L-386): a Scala import below column 0 (in a nested `package` block,
#   an `object`, a `class` or a method) is recorded; only `^import` was.
#   Comments and strings are removed before matching, so an indented
#   `import` line inside one is not. `files.imports` changes on UNCHANGED
#   content (the generation-25 shape).
# 39 (L-383): a plain Scala import `import a.b.C` records C as its name
#   (it recorded none), and every comma-joined clause of one import line
#   is an edge (`import a.b.C, c.d.E` recorded only the first).
#   `files.imports` changes on UNCHANGED content (the generation-25 shape).
# 40: parameter counts include later parameters after nested parentheses in
#   tuple defaults and callback types. Stored metrics change on unchanged
#   content, so indexes and parse caches must use the new generation.
# 41: Python parameter counts use declared identifier-backed bindings rather
#   than text punctuation. Stored metrics change on unchanged source, so both
#   indexes and parse caches must refresh through the established generation.
# 43: A terminal top-level parameter separator and following slash-style trivia
#   add no binding. Stored counts change on unchanged source, so indexes and
#   parse caches refresh through the established generation.
# 44 (L-448): Java, Kotlin, PHP, Scala and Dart declarations record their
#   annotations as decorators, read where each grammar puts them (Java and
#   Kotlin `modifiers`, PHP `attribute_list`, Scala and Dart children); Java
#   fields and constants too. Every Java symbol recorded none. Stored symbols
#   change on unchanged source, so indexes and parse caches refresh through
#   the generation.
# 45 (L-462): a Kotlin annotation that tree-sitter-kotlin reads as an
#   expression before an expression-bodied `fun` (`@GetMapping("/x")` above
#   `fun f() = g(this)` and another declaration) is recorded on that `fun`;
#   it recorded none. Stored symbols change on unchanged source, so indexes
#   and parse caches refresh through the generation.
# 46 (L-453, L-471, L-472, L-387): Swift attributes, Apex annotations and
#   Groovy annotations are recorded as decorators, and a Groovy method or
#   class under an annotation with arguments is indexed (the arguments broke
#   it into an ERROR node, so it was absent). Rust `mod x;` is an import
#   edge, and Scala wildcard and same-package uses are edges as Java's and
#   Kotlin's are. Stored symbols and `files.imports` change on unchanged
#   source, so indexes and parse caches refresh through the generation.
# 47: a C# file records a scope record (the types it declares and the type
#   names each of them uses) beside its `using` edges, and an indented or
#   `global` using is an edge; the record is what C# type edges are derived
#   from. `files.imports` changes on UNCHANGED content (the generation-25 shape).
# 48 (L-477): a Groovy script's calls (`println f(x)`, `def r = f(x)`,
#   `assert f(x)`, `println(f(x))`, `A.f()`) are no longer indexed as
#   definitions of `f`, a class field initialized by a call is a field, not a
#   method, and every Groovy symbol ends at its own text instead of the next
#   line's start. Stored symbols change on unchanged source, so indexes and
#   parse caches refresh through the generation.
PARSER_GENERATION = 48


@dataclass(frozen=True)
class IndexLoadStatus:
    """Presence and queryability status for a repository index."""

    repo: str
    owner: str
    name: str
    backend: str
    index_present: bool
    loadable: bool
    status: str
    load_error: Optional[str] = None
    hint: Optional[str] = None
    indexed_at: str = ""
    symbol_count: Optional[int] = None
    file_count: Optional[int] = None
    languages: Optional[dict[str, int]] = None
    index_version: Optional[int] = None
    git_head: str = ""
    display_name: str = ""
    source_root: str = ""

    def as_fields(self, include_empty: bool = False) -> dict:
        """Return status fields suitable for tool/listing payloads."""
        fields = {
            "index_present": self.index_present,
            "loadable": self.loadable,
            "status": self.status,
            "backend": self.backend,
        }
        if include_empty or self.load_error:
            fields["load_error"] = self.load_error
        if include_empty or self.hint:
            fields["hint"] = self.hint
        return fields


@functools.lru_cache(maxsize=16)
def _load_index_json_cached(index_path: str, mtime_ns: int) -> Optional[dict]:
    """Cache parsed JSON keyed on (path, mtime). mtime_ns ensures
    automatic invalidation when the file changes on disk."""
    try:
        with open(index_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        logger.debug("Failed to load index JSON: %s", index_path, exc_info=True)
        return None


def _invalidate_index_cache() -> None:
    """Clear the index JSON cache after writes."""
    _load_index_json_cached.cache_clear()


def _file_hash(content: str) -> str:
    """SHA-256 hash of file content string."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _file_hash_bytes(content_bytes: bytes) -> str:
    """SHA-256 hash from pre-encoded bytes — avoids redundant encode() call."""
    return hashlib.sha256(content_bytes).hexdigest()


def _get_git_head(repo_path: Path) -> Optional[str]:
    """Get current HEAD commit hash for a git repo, or None."""
    try:
        result = subprocess.run(
            git_read(str(repo_path), "rev-parse", "HEAD"), env=git_env(),
            cwd=str(repo_path),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        logger.debug("Failed to get git HEAD for %s", repo_path, exc_info=True)
    return None


def _get_git_branch(repo_path: Path) -> Optional[str]:
    """Get current branch name for a git repo, or None.

    Returns the symbolic branch name (e.g. "main", "feature/foo").
    For detached HEAD, returns the commit SHA instead.
    Returns None for non-git directories.
    """
    try:
        result = subprocess.run(
            git_read(str(repo_path), "rev-parse", "--abbrev-ref", "HEAD"), env=git_env(),
            cwd=str(repo_path),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            branch = result.stdout.strip()
            if branch == "HEAD":
                # Detached HEAD — use commit SHA as branch identifier
                return _get_git_head(repo_path)
            return branch
    except Exception:
        logger.debug("Failed to get git branch for %s", repo_path, exc_info=True)
    return None


@dataclass
class CodeIndex:
    """Index for a repository's source code."""
    repo: str                    # "owner/repo"
    owner: str
    name: str
    indexed_at: str              # ISO timestamp
    source_files: list[str]      # All indexed file paths
    languages: dict[str, int]    # Language -> file count
    symbols: list[dict]          # Serialized Symbol dicts (without source content)
    index_version: int = INDEX_VERSION
    file_hashes: dict[str, str] = field(default_factory=dict)  # file_path -> sha256
    git_head: str = ""           # HEAD commit hash at index time (for git repos)
    file_summaries: dict[str, str] = field(default_factory=dict)  # file_path -> summary
    source_root: str = ""        # Absolute source root for local indexes, empty for remote
    git_root: str = ""           # Absolute git working tree root when detected (v1.95+); anchor for v1.96 subdir merging
    source_roots: list[str] = field(default_factory=list)  # v1.96+: git-root-relative subdir prefixes walked into this index ([""] = full git-root walk)
    file_languages: dict[str, str] = field(default_factory=dict)  # file_path -> language
    display_name: str = ""       # User-facing name (for local hashed repo IDs)
    imports: Optional[dict[str, list[dict]]] = None  # file_path -> [{specifier, names}]; None = not indexed yet (pre-v1.3.0)
    context_metadata: dict = field(default_factory=dict)  # Provider metadata (e.g., dbt_columns)
    file_blob_shas: dict[str, str] = field(default_factory=dict)  # file_path -> GitHub blob SHA (remote repos only)
    file_mtimes: dict[str, int] = field(default_factory=dict)  # file_path -> os.stat().st_mtime_ns
    file_sizes: dict[str, int] = field(default_factory=dict)   # file_path -> size in bytes (UTF-8 encoded)
    alias_map: dict[str, list[str]] = field(default_factory=dict)  # tsconfig/jsconfig path aliases; auto-loaded from source_root
    psr4_map: dict[str, str] = field(default_factory=dict)  # PHP PSR-4 namespace map from composer.json; auto-loaded from source_root
    package_names: list[str] = field(default_factory=list)    # Package names published by this repo (from manifest files)
    branch: str = ""                 # Git branch name at index time (empty = base/default branch or non-git)
    file_cap_status: dict = field(default_factory=dict)  # v1.108.126: {truncated, files_discovered, files_indexed, files_skipped_cap, max_folder_files} when the max_folder_files walk cap dropped files; {"truncated": False} otherwise. Empty = pre-v1.108.126 index (unknown).
    parser_generation: int = 0  # v1.108.244: extraction-semantics generation this index's symbols were produced by. ⚠ Defaults to 0 (= unknown/legacy) deliberately: a construction site that forgets to carry it costs one re-parse, while defaulting to the current generation would silently certify symbols nobody re-parsed.
    racket_config_digest: Optional[str] = None  # config.racket_config_digest() at save time: `racket_definition_forms` + `racket_langs` change what the Racket parser emits for UNCHANGED content, and the incremental path never re-reads unchanged content, so a mismatch at the next index forces one full re-parse. Same rule as parser_generation, scoped to one project's config. ⚠ None means NEVER STAMPED (the meta key is absent): an index built before the stamp existed. A local index holding Racket files with None re-parses once. ⚠ That was written to stand IN PLACE OF a PARSER_GENERATION bump (#556), and 1.108.303 bumped the counter to 7 anyway for an unrelated Rust fix -- so those particular indexes are reached twice over. The stamp is not redundant: a bump fires once per release, and this fires whenever a PROJECT edits `racket_definition_forms` or `racket_langs`, which no global counter can see. "" is a stamped, unconfigured project and never differs from itself.
    racket_reader_generation: Optional[int] = None  # racket_reader.READER_GENERATION at save time, stamped beside the digest above under the same rule (every LOCAL index holding Racket files; None = never stamped = parsed by tree-sitter). A mismatch forces one full re-parse with reason `racket_reader_changed`, so a reader change reaches exactly the indexes that hold `.rkt` files without a PARSER_GENERATION bump for everybody.
    coverage: dict = field(default_factory=dict)  # v1.108.145: coverage contract for absence claims — {files_discovered, files_indexed, skip_counts{reason:count}, no_symbols_count, walk, recorded_at} from the last full discovery walk. Empty = unknown (pre-upgrade index or no full walk recorded).
    summaries_generation: str = ""  # L-228: the `summaries_generation` meta row, which `update_symbol_summaries` advances. A summary-only write leaves `indexed_at` alone, so a result cache keyed on `indexed_at` alone kept serving old summaries; this is the part of the key that moves. "" = never advanced.

    def __post_init__(self) -> None:
        if not self.display_name:
            self.display_name = self.name
        # Build O(1) lookup structures once at load time.
        self._symbol_index: dict[str, dict] = {s["id"]: s for s in self.symbols if "id" in s}
        self._source_file_set: set[str] = set(self.source_files)
        # Lazy BM25 cache — populated on first search, invalidated by new CodeIndex
        self._bm25_cache: dict = {}
        # Guards check-then-build on _bm25_cache: concurrent cold searches must
        # not each rebuild full-corpus BM25/PageRank state (#370)
        self._bm25_lock = threading.Lock()
        # Lazy import-name inverted index — populated on first find_references call
        self._import_name_index: Optional[dict[str, list[tuple[str, dict]]]] = None
        # Lazy reverse lookup: built on first access via get_callers_by_name()
        self._callers_by_name: Optional[dict[tuple[str, str], list[str]]] = None
        # Load tsconfig/jsconfig path aliases from source_root if not already provided
        if not self.alias_map and self.source_root:
            try:
                from ..parser.imports import _load_tsconfig_aliases
                # The file list vouches for the tree only after a full
                # discovery walk the file cap didn't cut. A `paths=` first
                # index, or one from before coverage was recorded, keeps the walk.
                whole = (self.coverage or {}).get("walk") == "full" and not (
                    (self.file_cap_status or {}).get("truncated")
                )
                self.alias_map = _load_tsconfig_aliases(
                    self.source_root, known_files=self.source_files if whole else None
                )
            except Exception:
                pass
        # Load PSR-4 namespace map from composer.json if PHP files are present
        if not self.psr4_map and self.source_root:
            try:
                if "php" in self.languages:
                    from ..parser.imports import build_psr4_map
                    self.psr4_map = build_psr4_map(self.source_root)
            except Exception:
                pass
        # Racket: a collection path names a DIRECTORY declared by info.rkt,
        # so `(require foo/bar)` from `foo-lib/` resolves through a map the
        # way PHP's PSR-4 does. The map's edges are ADDED here, beside the
        # collection-path edge, rather than threaded through the resolver's
        # 26 call sites (the #550 shape). Runs at construction, so an index
        # built by the indexer carries them into its save, and an older index
        # gains them on load; idempotent, so both are safe.
        if self.imports and self.source_root and "racket" in (self.languages or {}):
            try:
                from ..parser.imports import augment_racket_collection_edges
                augment_racket_collection_edges(self.imports, self.source_root, self._source_file_set)
            except Exception:
                logger.debug("racket collection edges unavailable", exc_info=True)
        # (#1376) A Kotlin import that names a top-level declaration
        # (`import a.b.buildSnapshot`, declared in `a/b/SnapshotMapper.kt`)
        # gains an edge to the declaring file, the same ADDED-edge shape as
        # Racket's. Derived from the symbols on every construction, so a
        # declaration that moved files moves its edge.
        # (L-382) Scala too: one file may declare any number of top-level names.
        langs = self.languages or {}
        if self.imports and ("kotlin" in langs or "java" in langs or "scala" in langs):
            try:
                from ..parser.imports import augment_jvm_declaration_edges
                augment_jvm_declaration_edges(self.imports, self.symbols, self._source_file_set)
            except Exception:
                logger.debug("jvm declaration edges unavailable", exc_info=True)
        # A C# file uses a type by its simple name through its own namespace
        # or a `using`, and a namespace is no folder, so no `using` resolves
        # to a file. Each used type gains an edge to the files that declare
        # it, the same ADDED-edge shape, derived from every file's scope
        # record on every construction.
        if self.imports and "csharp" in langs:
            try:
                from ..parser.imports import augment_csharp_type_edges
                augment_csharp_type_edges(self.imports, self._source_file_set, self.symbols)
            except Exception:
                logger.debug("csharp type edges unavailable", exc_info=True)
        # (L-264) A Go import by module path (`github.com/gin-gonic/gin/binding`)
        # gains an edge to a file of the package it names, read through the
        # tree's `go.mod` files, the same ADDED-edge shape.
        # (L-59) The module directories those edges were built from, kept so a
        # reader asks the map the edges used rather than re-reading `go.mod`
        # (a `go.mod` written after this load would lift a cap while the
        # edges are still stale). Empty when no map was read: no `go.mod`, no
        # local tree, or a read that failed. Derived, never stored.
        self.go_module_dirs: tuple[str, ...] = ()
        # ⚠ The map is read even when no file has imports: a tree of Go files
        # that import nothing is still covered by its `go.mod`.
        if self.source_root and "go" in langs:
            try:
                from ..parser.imports import augment_go_module_edges, go_modules
                modules = go_modules(self.source_root, self._source_file_set)
                self.go_module_dirs = tuple(sorted(set(modules.values())))
                if self.imports:
                    augment_go_module_edges(
                        self.imports, self.source_root, self._source_file_set, modules=modules
                    )
            except Exception:
                self.go_module_dirs = ()
                logger.debug("go module edges unavailable", exc_info=True)
        # (L-367) A Rust `use` of a sibling workspace crate
        # (`use grep_searcher::Searcher`) gains an edge to the file it names,
        # read through the members' `Cargo.toml` files, the same ADDED-edge
        # shape.
        if self.imports and self.source_root and "rust" in langs:
            try:
                from ..parser.imports import augment_rust_workspace_edges
                augment_rust_workspace_edges(self.imports, self.source_root, self._source_file_set)
            except Exception:
                logger.debug("rust workspace edges unavailable", exc_info=True)

    def get_callers_by_name(self) -> dict[tuple[str, str], list[str]]:
        """Lazy reverse lookup: (caller_file, called_name) -> [symbol IDs].

        Built on first call from AST call_references stored per symbol.
        Keyed by (caller_file, called_name) to avoid bare-name collisions.
        """
        if self._callers_by_name is None:
            idx: dict[tuple[str, str], list[str]] = {}
            for s in self.symbols:
                caller_file = s.get("file", "")
                for ref in s.get("call_references", []):
                    if caller_file and ref:
                        idx.setdefault((caller_file, ref), []).append(s["id"])
            self._callers_by_name = idx
        return self._callers_by_name

    # Keys added by BM25 caching — must not leak into API responses
    _INTERNAL_KEYS = {"_tokens", "_tf", "_dl"}

    def get_symbol(self, symbol_id: str) -> Optional[dict]:
        """Find a symbol by ID (O(1)).

        Returns a shallow copy with internal BM25 cache keys stripped
        so callers never see _tokens/_tf/_dl in API responses.
        """
        sym = self._symbol_index.get(symbol_id)
        if sym is None:
            return None
        if sym.keys() & self._INTERNAL_KEYS:
            return {k: v for k, v in sym.items() if k not in self._INTERNAL_KEYS}
        return sym

    def _get_symbol_raw(self, symbol_id: str) -> Optional[dict]:
        """Internal symbol lookup — returns the live dict with BM25 cache keys intact.
        Only for use by search/scoring code that needs _tokens/_tf/_dl."""
        return self._symbol_index.get(symbol_id)

    def has_source_file(self, file_path: str) -> bool:
        """Check whether a file is present in the index."""
        return file_path in self._source_file_set

    def search(self, query: str, kind: Optional[str] = None, file_pattern: Optional[str] = None, limit: int = 0) -> list[dict]:
        """Search symbols with weighted scoring.

        Args:
            limit: When > 0, use a bounded heap to cap memory at ~limit items.
                   Results may slightly exceed limit to preserve ties at the boundary.
                   When 0, return all matches (legacy behavior).
        """
        import heapq

        query_lower = query.lower()
        query_words = set(query_lower.split())

        if limit > 0:
            # Bounded heap: keep only the top `limit` scores using a min-heap
            heap: list[tuple[int, int, dict]] = []  # (score, counter, sym)
            counter = 0
            for sym in self.symbols:
                if kind and sym.get("kind") != kind:
                    continue
                if file_pattern and not self._match_pattern(sym.get("file", ""), file_pattern):
                    continue
                score = self._score_symbol(sym, query_lower, query_words)
                if score > 0:
                    counter += 1
                    if len(heap) < limit:
                        heapq.heappush(heap, (score, counter, sym))
                    elif score > heap[0][0]:
                        heapq.heapreplace(heap, (score, counter, sym))
            return [sym for _, _, sym in sorted(heap, key=lambda x: x[0], reverse=True)]
        else:
            scored = []
            for sym in self.symbols:
                if kind and sym.get("kind") != kind:
                    continue
                if file_pattern and not self._match_pattern(sym.get("file", ""), file_pattern):
                    continue
                score = self._score_symbol(sym, query_lower, query_words)
                if score > 0:
                    scored.append((score, sym))
            scored.sort(key=lambda x: x[0], reverse=True)
            return [sym for _, sym in scored]

    def _match_pattern(self, file_path: str, pattern: str) -> bool:
        """Match file path against glob pattern (`path_glob`'s rule)."""
        from .. import path_glob
        return path_glob.matches(file_path, pattern)

    def _score_symbol(self, sym: dict, query_lower: str, query_words: set) -> int:
        """Calculate search score for a symbol."""
        score = 0

        # 1. Exact name match (highest weight)
        name_lower = sym.get("name", "").lower()
        if query_lower == name_lower:
            score += 20
        elif query_lower in name_lower:
            score += 10

        # 2. Name word overlap
        for word in query_words:
            if word in name_lower:
                score += 5

        # 3. Signature match
        sig_lower = sym.get("signature", "").lower()
        if query_lower in sig_lower:
            score += 8
        for word in query_words:
            if word in sig_lower:
                score += 2

        # 4. Summary match
        summary_lower = sym.get("summary", "").lower()
        if query_lower in summary_lower:
            score += 5
        for word in query_words:
            if word in summary_lower:
                score += 1

        # 5. Keyword match
        keywords = set(sym.get("keywords", []))
        matching_keywords = query_words & keywords
        score += len(matching_keywords) * 3

        # 6. Docstring match
        doc_lower = sym.get("docstring", "").lower()
        for word in query_words:
            if word in doc_lower:
                score += 1

        return score


class IndexStore:
    """Storage for code indexes with byte-offset content retrieval."""

    def __init__(self, base_path: Optional[str] = None):
        """Initialize store.

        Args:
            base_path: Base directory for storage. Defaults to ~/.code-index/
        """
        if base_path:
            self.base_path = Path(base_path).expanduser().resolve()
        else:
            self.base_path = _default_base_path()

        _key = str(self.base_path)
        if _key not in _VERIFIED_PATHS:
            self.base_path.mkdir(parents=True, exist_ok=True)
            _VERIFIED_PATHS.add(_key)
        self._sqlite = SQLiteIndexStore(base_path=self.base_path)

    def close(self) -> None:
        """Checkpoint and close all WAL files for every indexed repo.

        Call from server shutdown to compact WAL files before exit.
        Safe to call multiple times or when no repos are indexed.
        """
        if not self.base_path.exists():
            return
        for db_file in self.base_path.glob("*.db"):
            self._sqlite.checkpoint_db(db_file)

    def cleanup_orphan_indexes(self) -> int:
        """Delete indexes whose source_root no longer exists on disk.

        Delegates to SQLiteIndexStore.cleanup_orphan_indexes().
        """
        return self._sqlite.cleanup_orphan_indexes()

    def heal_pack_index_paths(self) -> int:
        """Blank the pack builder's clone paths on installed pack indexes.

        Delegates to SQLiteIndexStore.heal_pack_index_paths(). ⚠ This facade is
        what every caller actually holds — `server.py` and the CLI construct
        `IndexStore`, not `SQLiteIndexStore` — so a method added only to the
        implementation is invisible in production (#419).
        """
        return self._sqlite.heal_pack_index_paths()

    def _safe_repo_component(self, value: str, field_name: str) -> str:
        """Validate and sanitize owner/name components used in on-disk cache paths.

        Characters outside [A-Za-z0-9._-] (e.g. spaces) are replaced with hyphens
        so that directories with special characters in their names can be indexed.
        Path separators are still rejected outright.
        """
        import re

        if not value or value in {".", ".."}:
            raise ValueError(f"Invalid {field_name}: {value!r}")
        if "/" in value or "\\" in value:
            raise ValueError(f"Invalid {field_name}: {value!r}")
        # Sanitize invalid characters to hyphens rather than raising
        value = re.sub(r"[^A-Za-z0-9._-]", "-", value)
        value = re.sub(r"-+", "-", value).strip("-")
        if not value:
            raise ValueError(f"Invalid {field_name}: sanitized to empty string")
        return value

    def _repo_slug(self, owner: str, name: str) -> str:
        """Stable and safe slug used for index/content file paths."""
        safe_owner = self._safe_repo_component(owner, "owner")
        safe_name = self._safe_repo_component(name, "name")
        return f"{safe_owner}-{safe_name}"

    def _slot(self, owner: str, name: str) -> str:
        """The slot name for a repository, after the identity check.

        Every facade path into a slot comes through here, and the check is the
        SQLite store's one ``_guard_slot``: raises ``IndexIdentityConflict``
        when the slot's index records another repository.
        """
        slug = self._repo_slug(owner, name)
        self._sqlite._guard_slot(self.base_path / f"{slug}.db", owner, name)
        return slug

    def _index_path(self, owner: str, name: str) -> Path:
        """Path to index JSON file."""
        return self.base_path / f"{self._slot(owner, name)}.json"

    def _lock_path(self, owner: str, name: str) -> Path:
        """Path to per-repo advisory lock file."""
        return self.base_path / f"{self._slot(owner, name)}.json.lock"

    def _meta_path(self, owner: str, name: str) -> Path:
        """Path to lightweight metadata sidecar for list_repos."""
        return self.base_path / f"{self._slot(owner, name)}.meta.json"

    def _checksum_path(self, index_path: Path) -> Path:
        """Path to SHA-256 integrity checksum sidecar."""
        return index_path.with_suffix(".json.sha256")

    def _write_checksum(self, index_path: Path, index_bytes: bytes) -> None:
        """Write SHA-256 checksum sidecar for index integrity verification."""
        sha = hashlib.sha256(index_bytes).hexdigest()
        try:
            self._checksum_path(index_path).write_text(sha, encoding="utf-8")
        except Exception:
            logger.debug("Failed to write checksum sidecar for %s", index_path, exc_info=True)

    def _verify_checksum(self, index_path: Path) -> bool:
        """Verify index file against its SHA-256 checksum sidecar.

        Returns True if no sidecar exists (backwards-compatible) or checksum matches.
        Logs a warning on mismatch but still returns True (non-blocking).
        """
        sha_path = self._checksum_path(index_path)
        if not sha_path.exists():
            return True  # No sidecar — old index, skip check
        try:
            expected = sha_path.read_text(encoding="utf-8").strip()
            actual = hashlib.sha256(index_path.read_bytes()).hexdigest()
            if actual != expected:
                logger.warning(
                    "Index integrity check failed for %s — expected %s, got %s. "
                    "The index may have been modified externally. Re-index to fix.",
                    index_path, expected[:12], actual[:12],
                )
            return True
        except Exception:
            logger.debug("Checksum verification error for %s", index_path, exc_info=True)
            return True  # Err on the side of loading

    def _write_meta_sidecar(self, index: "CodeIndex") -> None:
        """Write a small metadata sidecar alongside the full index."""
        meta = {
            "repo": index.repo,
            "indexed_at": index.indexed_at,
            "symbol_count": len(index.symbols),
            "file_count": len(index.source_files),
            "languages": index.languages,
            "index_version": index.index_version,
            "git_head": index.git_head,
            "display_name": index.display_name,
            "source_root": index.source_root,
        }
        meta_path = self._meta_path(index.owner, index.name)
        try:
            fd, tmp_name = tempfile.mkstemp(dir=meta_path.parent, suffix=".meta.tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(meta, f)
                Path(tmp_name).replace(meta_path)
            except Exception:
                Path(tmp_name).unlink(missing_ok=True)
        except Exception:
            logger.debug("Failed to write meta sidecar", exc_info=True)

    def _content_dir(self, owner: str, name: str) -> Path:
        """Path to raw content directory (guarded: see ``_slot``)."""
        return self.base_path / self._slot(owner, name)

    def _safe_content_path(self, content_dir: Path, relative_path: str) -> Optional[Path]:
        """Resolve a content path and ensure it stays within content_dir.

        Prevents path traversal when writing/reading cached raw files from
        untrusted repository paths.
        """
        from ..security import resolve_within

        return resolve_within(content_dir, relative_path)

    def _write_cached_text(self, path: Path, content: str) -> None:
        """Write cached text without newline translation."""
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(content)

    def _read_cached_text(self, path: Path) -> Optional[str]:
        """Read cached text without newline normalization."""
        try:
            with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
                return f.read()
        except OSError:
            return None

    def _repo_metadata_from_data(self, data: dict, owner: str, name: str) -> tuple[str, str, str]:
        """Normalize repo/owner/name fields from stored JSON."""
        repo_id = data.get("repo", f"{owner}/{name}")
        if "/" in repo_id:
            repo_owner, repo_name = repo_id.split("/", 1)
        else:
            repo_owner, repo_name = owner, name
        return repo_id, data.get("owner", repo_owner), data.get("name", repo_name)

    def _file_languages_from_symbols(self, symbols: list[dict]) -> dict[str, str]:
        """Compute file -> language using symbol metadata."""
        file_languages: dict[str, str] = {}
        for sym in symbols:
            file_path = sym.get("file")
            language = sym.get("language")
            if file_path and language and file_path not in file_languages:
                file_languages[file_path] = language
        return file_languages

    def _file_languages_for_paths(
        self,
        paths: list[str],
        symbols: list[dict],
        existing: Optional[dict[str, str]] = None,
    ) -> dict[str, str]:
        """Fill file -> language for the given paths using symbols then extension fallback."""
        from ..parser.languages import get_language_for_path

        symbol_languages = self._file_languages_from_symbols(symbols)
        file_languages = dict(existing or {})

        for file_path in paths:
            language = (
                symbol_languages.get(file_path)
                or file_languages.get(file_path)
                or get_language_for_path(file_path)
                or ""
            )
            if language:
                file_languages[file_path] = language

        return {file_path: file_languages[file_path] for file_path in paths if file_path in file_languages}

    def _languages_from_file_languages(self, file_languages: dict[str, str]) -> dict[str, int]:
        """Compute language -> file count from stored file language metadata."""
        counts: dict[str, int] = {}
        for language in file_languages.values():
            counts[language] = counts.get(language, 0) + 1
        return counts

    def save_index(
        self,
        owner: str,
        name: str,
        source_files: list[str],
        symbols: list[Symbol],
        raw_files: dict[str, str],
        languages: Optional[dict[str, int]] = None,
        file_hashes: Optional[dict[str, str]] = None,
        git_head: str = "",
        file_summaries: Optional[dict[str, str]] = None,
        source_root: str = "",
        file_languages: Optional[dict[str, str]] = None,
        display_name: str = "",
        imports: Optional[dict[str, list[dict]]] = None,
        context_metadata: Optional[dict] = None,
        file_blob_shas: Optional[dict[str, str]] = None,
        file_mtimes: Optional[dict[str, int]] = None,
        package_names: Optional[list[str]] = None,
        git_root: str = "",
        source_roots: Optional[list[str]] = None,
        file_cap_status: Optional[dict] = None,
        parser_generation: Optional[int] = None,
        prune_embeddings: bool = False,
        publication_stats: Optional[dict[str, int]] = None,
        keep_folder: bool = False,
        github_writes: Optional[str] = None,
        coverage: Optional[dict] = None,
        replace_newer: bool = False,
    ) -> "CodeIndex":
        """Save index via SQLite backend."""
        # Validate owner/name for path separators (before any slug computation)
        if "/" in owner or "\\" in owner:
            raise ValueError(f"Invalid owner: {owner!r}")
        if "/" in name or "\\" in name:
            raise ValueError(f"Path separator not allowed in name: {name!r}")
        # Preserve existing language computation logic
        normalized_source_files = sorted(dict.fromkeys(source_files or list(raw_files.keys())))
        serialized_symbols = [self._symbol_to_dict(s) for s in symbols]
        merged_file_languages = self._file_languages_for_paths(
            normalized_source_files,
            serialized_symbols,
            existing=file_languages,
        )
        resolved_languages = languages or self._languages_from_file_languages(merged_file_languages)

        if file_hashes is None:
            file_hashes = {fp: _file_hash(content) for fp, content in raw_files.items()}

        result = self._sqlite.save_index(
            owner=owner, name=name,
            source_files=normalized_source_files, symbols=symbols,
            raw_files=raw_files, languages=resolved_languages,
            file_hashes=file_hashes, git_head=git_head,
            file_summaries=file_summaries, source_root=source_root,
            file_languages=merged_file_languages, display_name=display_name,
            imports=imports, context_metadata=context_metadata,
            file_blob_shas=file_blob_shas, file_mtimes=file_mtimes,
            package_names=package_names, git_root=git_root,
            source_roots=source_roots, file_cap_status=file_cap_status,
            parser_generation=parser_generation,
            prune_embeddings=prune_embeddings,
            publication_stats=publication_stats,
            keep_folder=keep_folder,
            github_writes=github_writes,
            coverage=coverage,
            replace_newer=replace_newer,
        )

        # Clean up any legacy JSON now that data is safely in SQLite.
        index_path = self._index_path(owner, name)
        if index_path.exists():
            try:
                index_path.rename(index_path.with_suffix(".json.migrated"))
            except OSError:
                index_path.unlink(missing_ok=True)
        self._meta_path(owner, name).unlink(missing_ok=True)
        self._lock_path(owner, name).unlink(missing_ok=True)
        self._checksum_path(index_path).unlink(missing_ok=True)

        # The set of indexes changed: a remembered repo-key miss may now be wrong (#960).
        _config.forget_repo_resolutions()
        return result

    def has_index(self, owner: str, name: str) -> bool:
        """Return True if an index exists (SQLite or JSON). An index that
        belongs to another repository is not this repository's: False."""
        try:
            return self._sqlite.has_index(owner, name) or self._index_path(owner, name).exists()
        except IndexIdentityConflict:
            return False

    def inspect_index(self, owner: str, name: str, branch: str = "") -> IndexLoadStatus:
        """Return index presence/loadability without changing load_index's contract."""
        sqlite_status = self._sqlite.inspect_index(owner, name, branch=branch)
        if sqlite_status.loadable or sqlite_status.status == "identity_conflict":
            return sqlite_status

        if not branch:
            index_path = self._index_path(owner, name)
            if index_path.exists():
                data = _load_index_json_cached(str(index_path), index_path.stat().st_mtime_ns)
                if data and _meta_names_other_repo(data, owner, name):
                    data = None  # a legacy JSON naming another repository is not ours
                if data:
                    return IndexLoadStatus(
                        repo=data.get("repo", f"{owner}/{name}"),
                        owner=owner,
                        name=name,
                        backend="json",
                        index_present=True,
                        loadable=True,
                        status="loadable",
                        indexed_at=data.get("indexed_at", ""),
                        symbol_count=len(data.get("symbols", [])),
                        file_count=len(data.get("source_files", [])),
                        languages=data.get("languages", {}),
                        index_version=data.get("index_version"),
                        git_head=data.get("git_head", ""),
                        display_name=data.get("display_name", ""),
                        source_root=data.get("source_root", ""),
                    )
                return IndexLoadStatus(
                    repo=f"{owner}/{name}",
                    owner=owner,
                    name=name,
                    backend="json",
                    index_present=True,
                    loadable=False,
                    status="json_invalid",
                    load_error="json_invalid",
                    hint="Re-index this repository to rebuild the unreadable JSON index.",
                )

        return sqlite_status

    def load_index(self, owner: str, name: str, branch: str = "") -> Optional[CodeIndex]:
        """Load index from storage. Prefers SQLite, auto-migrates from JSON.

        When branch is non-empty and a branch delta exists, the base index
        is composed with the delta to produce a branch-specific view.
        """
        # Try SQLite first
        result = self._sqlite.load_index(owner, name, branch=branch)
        if result is not None:
            return result

        # Try auto-migration from JSON (no branch support for legacy JSON)
        if not branch:
            try:
                index_path = self._index_path(owner, name)
            except IndexIdentityConflict as e:
                logger.warning("%s", e)
                return None
            if index_path.exists():
                logger.info("Auto-migrating %s/%s from JSON to SQLite", owner, name)
                result = self._sqlite.migrate_from_json(index_path, owner, name)
                if result is not None:
                    _invalidate_index_cache()
                    # A legacy JSON keeps its own `repo`: never serve one that
                    # names another repository under this name.
                    if _meta_names_other_repo({"repo": result.repo}, owner, name):
                        logger.warning(
                            "Legacy index in the slot for %s/%s is %s; not serving it",
                            owner, name, result.repo,
                        )
                        return None
                    return result

        return None

    def open_selective(self, owner: str, name: str, **kwargs):
        """Selective read view, or None meaning *use ``load_index``* (#398 Arc 2).

        ⚠ ``None`` is never an absence claim about the repository. Every caller
        must fall back to ``load_index``, which is also the JSON auto-migration
        path — a legacy JSON-only repo has no SQLite rows to select from and
        must migrate before anything can read it.
        """
        return self._sqlite.open_selective(owner, name, **kwargs)

    def read_file_symbols(self, owner: str, name: str, files: list):
        """``(indexed_at, mtime_ns, symbols)`` for the named files, or None (use another path)."""
        return self._sqlite.read_file_symbols(owner, name, files)

    def get_symbol_content(self, owner: str, name: str, symbol_id: str, _index: Optional["CodeIndex"] = None) -> Optional[str]:
        """Read symbol source using stored byte offsets.

        Delegates to the SQLite backend for a single-row lookup.
        Pass _index to avoid a redundant load_index() call when the caller
        already holds a loaded index.
        """
        return self._sqlite.get_symbol_content(owner, name, symbol_id, _index)

    def get_file_content(
        self,
        owner: str,
        name: str,
        file_path: str,
        _index: Optional["CodeIndex"] = None,
    ) -> Optional[str]:
        """Read a cached file's full content."""
        return self._sqlite.get_file_content(owner, name, file_path, _index)

    def read_cached_source(self, owner: str, name: str, file_path: str) -> Optional[str]:
        """A file's text from the content cache (path-contained); None if absent."""
        return self._sqlite.read_cached_source(owner, name, file_path)

    def content_mark(self, owner: str, name: str) -> Optional[str]:
        """A value that every save of this index's files or symbols changes."""
        return self._sqlite.content_mark(owner, name)

    def text_as_indexed(
        self, owner: str, name: str, file_path: str, digest: Optional[str], root: Optional[str]
    ) -> Optional[str]:
        """A file's text, from the content cache or else from ``root``, but only
        the text its index row was made from (``digest``, the row's hash). None:
        no copy holds it any more. A stored copy can be old or missing, and the
        file on disk can have changed since."""
        from ..key_files import read_own_file

        if not digest:
            return None
        for read in (lambda: self.read_cached_source(owner, name, file_path), lambda: read_own_file(root, file_path)):
            text = read()
            if text is not None and _file_hash(text) == digest:
                return text
        return None

    def missing_cached_copies(self, owner: str, name: str, file_paths) -> list[str]:
        """The listed files whose cached text is absent."""
        return self._sqlite.missing_cached_copies(owner, name, file_paths)

    def files_without_their_text(self, owner: str, name: str, index) -> list[str]:
        """The files with no stored text, or whose copy holds another spelling's."""
        return self._sqlite.files_without_their_text(owner, name, index)

    def detect_changes(
        self,
        owner: str,
        name: str,
        current_files: dict[str, str],
    ) -> tuple[list[str], list[str], list[str]]:
        """Detect changed, new, and deleted files by comparing hashes."""
        current_hashes = {fp: _file_hash(content) for fp, content in current_files.items()}
        return self.detect_changes_from_hashes(owner, name, current_hashes)

    def detect_changes_from_hashes(
        self,
        owner: str,
        name: str,
        current_hashes: dict[str, str],
    ) -> tuple[list[str], list[str], list[str]]:
        """Detect changed, new, and deleted files from precomputed hashes.

        Delegates to the SQLite backend for a single-row lookup.
        """
        return self._sqlite.detect_changes_from_hashes(owner, name, current_hashes)

    def detect_changes_with_mtimes(
        self,
        owner: str,
        name: str,
        current_mtimes: dict[str, int],
        hash_fn: Callable[[str], str],
    ) -> tuple[list[str], list[str], list[str], dict[str, str], dict[str, int]]:
        """Fast-path change detection using mtimes, falling back to hash on mismatch.

        Delegates to the SQLite backend for a single-row lookup.

        Args:
            owner: Repository owner.
            name: Repository name.
            current_mtimes: rel_path -> st_mtime_ns for all current files.
            hash_fn: Callable that takes a rel_path and returns its SHA-256 hash.

        Returns:
            Tuple of (changed_files, new_files, deleted_files,
                      hashes_for_changed_and_new, updated_mtimes).
        """
        return self._sqlite.detect_changes_with_mtimes(owner, name, current_mtimes, hash_fn)

    def newer_format_error(self, owner: str, name: str) -> Optional[str]:
        """What to say when this version may not write the index; see the SQLite method."""
        return self._sqlite.newer_format_error(owner, name)

    def db_stamp(self, owner: str, name: str) -> Optional[int]:
        """Moves with every write to the index; see the SQLite method."""
        return self._sqlite.db_stamp(owner, name)

    def github_writes(self, owner: str, name: str) -> Optional[str]:
        """Changes at every `index_repo` save; see the SQLite method."""
        return self._sqlite.github_writes(owner, name)

    def record_folder(self, owner: str, name: str, folder: str, git_root: str) -> bool:
        """Give an index made from GitHub its folder; see the SQLite method."""
        return self._sqlite.record_folder(owner, name, folder, git_root)

    def update_symbol_summaries(
        self, owner: str, name: str, summaries: dict[str, tuple[str, str]]
    ) -> int:
        """Write new summaries and nothing else (#1161); see the SQLite method."""
        return self._sqlite.update_symbol_summaries(owner, name, summaries)

    def update_summaries_from_symbols(self, owner: str, name: str, symbols: list) -> int:
        """`update_symbol_summaries` for Symbol objects (L-227): each non-empty
        summary, guarded by the content hash it was written from."""
        return self._sqlite.update_symbol_summaries(
            owner, name, {s.id: (s.summary, s.content_hash) for s in symbols if s.summary}
        )

    def incremental_save(
        self,
        owner: str,
        name: str,
        changed_files: list[str],
        new_files: list[str],
        deleted_files: list[str],
        new_symbols: list[Symbol],
        raw_files: dict[str, str],
        languages: Optional[dict[str, int]] = None,
        git_head: str = "",
        file_summaries: Optional[dict[str, str]] = None,
        file_languages: Optional[dict[str, str]] = None,
        imports: Optional[dict[str, list[dict]]] = None,
        context_metadata: Optional[dict] = None,
        file_blob_shas: Optional[dict[str, str]] = None,
        file_hashes: Optional[dict[str, str]] = None,
        file_mtimes: Optional[dict[str, int]] = None,
        package_names: Optional[list[str]] = None,
        file_cap_status: Optional[dict] = None,
        prune_embeddings: bool = False,
        publication_stats: Optional[dict[str, int]] = None,
        github_writes: Any = ...,
    ) -> Optional[CodeIndex]:
        """Incrementally update via SQLite backend."""
        # Compute file_languages for changed/new files using existing logic.
        # Query only the file_languages column — NOT the full index.
        changed_or_new = sorted(set(changed_files) | set(new_files))
        new_symbol_dicts = [self._symbol_to_dict(s) for s in new_symbols]
        existing_fl = self._sqlite.get_file_languages(owner, name)
        merged_file_languages = self._file_languages_for_paths(
            changed_or_new, new_symbol_dicts,
            existing={**existing_fl, **(file_languages or {})},
        )

        return self._sqlite.incremental_save(
            owner=owner, name=name,
            changed_files=changed_files, new_files=new_files,
            deleted_files=deleted_files, new_symbols=new_symbols,
            raw_files=raw_files, languages=languages, git_head=git_head,
            file_summaries=file_summaries, file_languages=merged_file_languages,
            imports=imports, context_metadata=context_metadata,
            file_blob_shas=file_blob_shas, file_hashes=file_hashes,
            file_mtimes=file_mtimes, package_names=package_names,
            file_cap_status=file_cap_status,
            prune_embeddings=prune_embeddings,
            publication_stats=publication_stats,
            github_writes=github_writes,
        )

    def save_branch_delta(self, owner: str, name: str, branch: str, **kwargs) -> None:
        """Save a branch delta layer. Delegates to SQLite backend."""
        return self._sqlite.save_branch_delta(owner, name, branch, **kwargs)

    def list_branches(self, owner: str, name: str) -> list[dict]:
        """List indexed branches for a repo. Delegates to SQLite backend."""
        return self._sqlite.list_branches(owner, name)

    def delete_branch_delta(self, owner: str, name: str, branch: str) -> bool:
        """Delete a branch delta. Delegates to SQLite backend."""
        return self._sqlite.delete_branch_delta(owner, name, branch)

    def _languages_from_symbols(self, symbols: list[dict]) -> dict[str, int]:
        """Compute language->file_count from serialized symbols."""
        return self._languages_from_file_languages(self._file_languages_from_symbols(symbols))

    def _repo_entry_from_data(self, data: dict, _pairs=None) -> Optional[dict]:
        """Build a repo listing entry from index or sidecar data."""
        repo_id = data.get("repo")
        if not repo_id:
            return None
        # Sidecar has symbol_count/file_count directly; full index has lists
        symbol_count = data.get("symbol_count")
        if symbol_count is None:
            symbol_count = len(data.get("symbols", []))
        file_count = data.get("file_count")
        if file_count is None:
            file_count = len(data.get("source_files", []))
        repo_entry = {
            "repo": repo_id,
            "indexed_at": data.get("indexed_at", ""),
            "symbol_count": symbol_count,
            "file_count": file_count,
            "languages": data.get("languages", {}),
            "index_version": data.get("index_version", 1),
            "index_present": True,
            "loadable": True,
            "status": "loadable",
            "backend": "json",
        }
        if data.get("git_head"):
            repo_entry["git_head"] = data["git_head"]
        if data.get("git_root"):
            repo_entry["git_root"] = data["git_root"]
        if data.get("display_name"):
            repo_entry["display_name"] = data["display_name"]
        if data.get("source_root"):
            if _config.get("redact_source_root", False):
                repo_entry["source_root"] = data.get("display_name", "") or ""
            else:
                repo_entry["source_root"] = remap(data["source_root"], _pairs if _pairs is not None else parse_path_map())
        return repo_entry

    def _try_json_fallback(
        self,
        slug: str,
        _pairs,
        json_files_to_migrate: list[Path],
    ) -> Optional[dict]:
        """Return a legacy JSON listing entry when SQLite is unloadable."""
        json_path = self.base_path / f"{slug}.json"
        if not json_path.exists():
            return None
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            entry = self._repo_entry_from_data(data, _pairs)
            if entry:
                json_files_to_migrate.append(json_path)
            return entry
        except Exception:
            return None

    def list_source_roots(self) -> list[str]:
        """Source roots only — no per-repo COUNT(*) scans (see sqlite_store).

        Legacy JSON-only indexes are deliberately not consulted: reading a
        whole manifest for one field is the cost this method exists to avoid,
        and any load migrates them to SQLite anyway. Fail-open for consumers
        (a missing root silences a nudge, never blocks).
        """
        return self._sqlite.list_source_roots()

    def list_repos(self) -> list[dict]:
        """List all indexed repositories (SQLite + legacy JSON)."""
        repos = []
        seen_slugs: set[str] = set()
        json_files_to_migrate: list[Path] = []
        _pairs = parse_path_map()

        # Pass 1: SQLite databases
        for db_file in self.base_path.glob("*.db"):
            slug = db_file.stem
            try:
                # None: not an index, decided by content (L-144). The slug
                # stays unseen, so a legacy JSON index of that name still
                # surfaces in pass 2.
                entry = self._sqlite._list_repo_from_db(db_file, _pairs)
                if entry is None:
                    continue
                seen_slugs.add(slug)
                if entry and entry.get("loadable") is False:
                    if json_entry := self._try_json_fallback(slug, _pairs, json_files_to_migrate):
                        repos.append(json_entry)
                        continue
                if entry:
                    repos.append(entry)
            except Exception:
                logger.debug("Skipping corrupted DB: %s", db_file, exc_info=True)
                # An unreadable file is listed (or its JSON is), so pass 2
                # must not list the JSON a second time.
                seen_slugs.add(slug)
                parts = slug.split("-", 1)
                owner, name = parts if len(parts) == 2 else ("local", slug)
                status = self._sqlite.inspect_index(owner, name)
                entry = {
                    "repo": status.repo,
                    **status.as_fields(include_empty=True),
                }
                if json_entry := self._try_json_fallback(slug, _pairs, json_files_to_migrate):
                    repos.append(json_entry)
                    continue
                repos.append(entry)

        # Pass 2: legacy JSON — eagerly migrate to SQLite so that every
        # repo is in the canonical format before any tool can interact with it.
        # This prevents data loss when invalidate_cache is called before
        # load_index has had a chance to trigger lazy migration.

        # Fast exit: if no legacy JSON files exist, skip the glob passes entirely.
        if not any(self.base_path.glob("*.json")):
            repos.sort(key=lambda r: r["repo"])
            return repos

        for meta_file in self.base_path.glob("*.meta.json"):
            slug = meta_file.name.removesuffix(".meta.json")
            if slug in seen_slugs:
                continue
            # Check if a matching .json exists for migration
            json_path = self.base_path / f"{slug}.json"
            if json_path.exists():
                json_files_to_migrate.append(json_path)
            seen_slugs.add(slug)
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                entry = self._repo_entry_from_data(data, _pairs)
                if entry:
                    repos.append(entry)
            except Exception:
                continue

        for index_file in self.base_path.glob("*.json"):
            slug = index_file.name.removesuffix(".json")
            # ⚠ `pathlib.glob` matches DOTFILES, unlike a shell glob. The storage
            # root holds internal state files alongside indexes — `.pack-<id>.json`
            # is the starter-pack install marker — and treating one as a repo index
            # is not a cosmetic mistake (#417, @MotoMato85). The slug splits into
            # owner `.pack`, the schema guard rejects it, and every command routing
            # through list_repos() prints "stale or corrupt JSON index; remove it
            # with `delete-index .pack/<id>`". Following that advice DELETES the
            # marker: `_repo_slug(".pack", "<id>")` round-trips to the marker's own
            # filename, so `delete-index` unlinks it and the pack's "already
            # installed" check goes blind while its indexes stay on disk.
            # A repo index is never dot-prefixed: GitHub owners cannot start with a
            # dot, and local indexes are `local/<name>-<hash>`.
            if slug.startswith(".") or slug in seen_slugs or slug.endswith(".meta"):
                continue
            json_files_to_migrate.append(index_file)
            try:
                with open(index_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                entry = self._repo_entry_from_data(data, _pairs)
                if entry:
                    repos.append(entry)
            except Exception:
                continue

        # Eagerly migrate discovered JSON indexes to SQLite (fire-and-forget;
        # failures are logged but don't block the listing).
        for json_path in json_files_to_migrate:
            slug = json_path.stem
            # Extract owner/name from slug: "owner-name" → ("owner", "name")
            parts = slug.split("-", 1)
            if len(parts) != 2:
                continue
            owner, name = parts
            if self._sqlite.inspect_index(owner, name).loadable:
                continue  # already migrated and loadable
            try:
                logger.info("Eager-migrating %s from JSON to SQLite", json_path)
                self._sqlite.migrate_from_json(json_path, owner, name)
            except Exception:
                logger.warning(
                    "Failed to eager-migrate %s — will retry on next load_index",
                    json_path, exc_info=True,
                )

        repos.sort(key=lambda repo: repo["repo"])
        return repos

    def delete_index(self, owner: str, name: str, force: bool = False) -> bool:
        """Delete an index (SQLite DB + sidecars + content dir).

        Legacy .json index files are only deleted when a SQLite .db already
        existed (meaning the data was safely migrated).  If the JSON is the
        *only* copy of the data, deleting it would silently discard user data
        with no backup.  In that case we preserve the JSON — it will be
        replaced automatically on the next index_folder / save_index call.

        Args:
            owner: Repository owner.
            name: Repository name.
            force: When True, delete the JSON even if it is the sole copy.
                Use this from invalidate_cache (explicit user action) to ensure
                the index is fully cleared including any legacy JSON files.
        """
        db_existed = self._sqlite.has_index(owner, name)
        deleted = self._sqlite.delete_index(owner, name)
        # A resolved repo key must not outlive its index (#960).
        _config.forget_repo_resolutions()

        index_path = self._index_path(owner, name)
        meta_path = self._meta_path(owner, name)
        lock_path = self._lock_path(owner, name)

        if index_path.exists():
            if db_existed or force:
                # Data was already in SQLite (or caller explicitly requests full
                # wipe); JSON is redundant or force-deleted.
                index_path.unlink()
                deleted = True
            else:
                # JSON is the sole copy — do NOT delete it.
                # Still report deleted=True so invalidate_cache returns success
                # (the SQLite system has nothing to offer; the JSON will be
                # overwritten on the next index_folder run).
                logger.warning(
                    "delete_index: preserving unmigrated JSON for %s/%s — "
                    "it will be replaced on the next index_folder run.",
                    owner, name,
                )
                deleted = True

        meta_path.unlink(missing_ok=True)
        lock_path.unlink(missing_ok=True)
        self._checksum_path(index_path).unlink(missing_ok=True)

        _invalidate_index_cache()
        return deleted

    def _symbol_to_dict(self, symbol: Symbol) -> dict:
        """Convert Symbol to dict (without source content)."""
        return {
            "id": symbol.id,
            "file": symbol.file,
            "name": symbol.name,
            "qualified_name": symbol.qualified_name,
            "kind": symbol.kind,
            "language": symbol.language,
            "signature": symbol.signature,
            "docstring": symbol.docstring,
            "summary": symbol.summary,
            "decorators": symbol.decorators,
            "keywords": symbol.keywords,
            "parent": symbol.parent,
            "line": symbol.line,
            "end_line": symbol.end_line,
            "byte_offset": symbol.byte_offset,
            "byte_length": symbol.byte_length,
            "content_hash": symbol.content_hash,
            "ecosystem_context": getattr(symbol, "ecosystem_context", "") or "",
            "cyclomatic": getattr(symbol, "cyclomatic", 0) or 0,
            "max_nesting": getattr(symbol, "max_nesting", 0) or 0,
            "param_count": getattr(symbol, "param_count", 0) or 0,
            "call_references": getattr(symbol, "call_references", []) or [],
        }

    def _index_to_dict(self, index: CodeIndex) -> dict:
        """Convert CodeIndex to dict."""
        return {
            "repo": index.repo,
            "owner": index.owner,
            "name": index.name,
            "indexed_at": index.indexed_at,
            "source_files": index.source_files,
            "languages": index.languages,
            "symbols": index.symbols,
            "index_version": index.index_version,
            "parser_generation": getattr(index, "parser_generation", 0),
            "file_hashes": index.file_hashes,
            "git_head": index.git_head,
            "file_summaries": index.file_summaries,
            "source_root": index.source_root,
            "file_languages": index.file_languages,
            "display_name": index.display_name,
            **({} if index.imports is None else {"imports": index.imports}),
            **({"context_metadata": index.context_metadata} if index.context_metadata else {}),
            **({"file_blob_shas": index.file_blob_shas} if index.file_blob_shas else {}),
            **({"file_mtimes": index.file_mtimes} if index.file_mtimes else {}),
        }
