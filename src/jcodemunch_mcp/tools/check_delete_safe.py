"""Preflight check: is it safe to delete this symbol?

Combines find_importers (with cross-repo), check_references (text + import search),
find_dead_code confidence, runtime evidence (when Phase 7 traces exist), and
entry-point heuristics into a single verdict + actionable recommendation.

Verdict tiers (most-permissive first):
  - safe_to_delete         — no importers, no refs, dead-code confidence ≥0.9, no runtime hits
  - test_coverage_only     — only test files reference it (orphan; consider removing tests too)
  - internal_only          — refs exist only within the symbol's own file
  - internal_uses_blocking — referenced by other symbols in this repo (refactor first)
  - external_uses_blocking — imported by other files in this repo
  - file_import_only       — another file imports its FILE, but no other file
                             names the symbol, so the block rests on the file
                             import alone; still blocks, never terminal. L-348
  - scip_referenced        — compiler-verified references (SCIP) the import graph + text search missed
  - cross_repo_blocking    — used by other indexed repos (highest static severity)
  - runtime_observed       — Phase 7 traces show this code runs (red flag regardless of static refs)
  - entry_point            — decorator/main pattern, or a file the framework profile, package.json or a Go main declares, suggests external invocation
  - corpus_inadequate      — nothing references it, and this index cannot support
                             that as proof (stale, withheld files, or an import
                             edge that only exists at runtime). #566/#569
  - name_not_searchable    — nothing references it BY NAME, and no call site
                             would write that name: a C# operator is invoked as
                             `a + b`, an indexer as `a[0]`. Absence of the token
                             is not evidence of disuse. #714
  - dynamic_import_boundary — nothing references it statically, and a Python
                             dynamic import scoped to its package can load it
                             (`import_module(f"adapters.{name}")`). The sites
                             are named. LEDGER L-70. Also a .NET control,
                             master page or build item, or a schema a build
                             or code generator may compile, or an ERB view
                             rendered by name or by convention, reached by
                             an edge the index does not carry
                             (`unseen_consumer`), or a Go file no `go.mod` the index read
                             covers (`go_module_unknown`, LEDGER L-59), or
                             any C# file, which an extension-method call or
                             reflection reaches with no edge in the index
                             (`csharp_namespace_imports`, LEDGER L-456), so no
                             C# symbol grades `safe_to_delete`.

⚠⚠ **`corpus_inadequate`, `name_not_searchable` and `dynamic_import_boundary`
each replace an absence verdict, never a blocking one.**
A found importer is positive evidence and a thin corpus cannot unfind it — the
same asymmetry `_stop_rule._HARD_BLOCKER` already encodes.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Optional

from ..retrieval.verdict import symbol_not_found
from ..storage import IndexStore, record_savings, estimate_savings, cost_avoided
from ..storage.generation import connect_readonly
from ..runtime.confidence import symbol_hit_count
from . import _name_reachability
from ._corpus_adequacy import UNPROVEN_CEILING, assess_corpus, text_blockers
from ..refresh_on_read import live_tree_check, live_tree_scoped
# (LEDGER L-349) The read rule lives in one module; check_edit_safe binds
# the same function.
from ._importer_reads import content_search_read_every as _content_search_read_every
from ._dynamic_boundary import FILES_CAP as DYNAMIC_FILES_CAP, DynamicBoundary
from ._entry_points import (
    declared_entry_point,
    excluded_source_tree_pattern,
    has_dotnet_evidence,
    unseen_consumer,
)
from ..parser.context._route_utils import _JVM_LANGUAGES, is_entry_point_decorator, is_jvm_override
from ._stop_rule import build_stop_rule
from ._test_paths import is_test_file as _is_test_file  # noqa: F401  (the one rule, LEDGER L-101)
from ._utils import index_status_to_tool_error, resolve_repo

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Severity scoring for individual blockers (1-5, higher = more dangerous)
# ---------------------------------------------------------------------------
_SEVERITY_CROSS_REPO = 5
_SEVERITY_RUNTIME = 5
_SEVERITY_ENTRY_POINT = 5
_SEVERITY_SCIP = 5           # compiler-verified reference — proven external use
_SEVERITY_EXTERNAL_IMPORT = 4
_SEVERITY_INTERNAL_REF = 3
_SEVERITY_TEST_ONLY = 2

# Decorator patterns suggesting external invocation
_ENTRY_DECORATOR_RE = re.compile(
    r"\b(route|get|post|put|patch|delete|command|task|signal|"
    r"event|listener|handler|subscribe|on|receiver|websocket|"
    r"endpoint|api|view|mount|app|cli|main|fixture)\b",
    re.IGNORECASE,
)



def _resolve_target(index, symbol: str) -> Optional[dict]:
    """Resolve a symbol id or name to one symbol dict."""
    for sym in index.symbols:
        if sym.get("id") == symbol:
            return sym
    candidates = [s for s in index.symbols if s.get("name") == symbol]
    if not candidates:
        return None
    # Prefer non-import kinds with the largest body
    candidates.sort(key=lambda s: (
        s.get("kind") == "import",
        -int(s.get("byte_length", 0) or 0),
    ))
    return candidates[0]


def _decorator_entry_point(
    target: dict, *, shared_rule_only: bool = False, include_override: bool = True,
) -> Optional[str]:
    """The first of the symbol's own decorators that marks an entry point.

    `shared_rule_only` reads only the rule the dead-code tools root on. The
    member walk passes it: this tool's own word list (`on`, `event`, `app`,
    `view`, ...) also matches inside annotation ARGUMENTS such as
    `@JsonProperty("on")` or `@Value("${app.name}")`, which is a loose guess
    about the symbol itself and a false root for the class that holds it.
    The member walk also passes `include_override=False` (L-480): an override
    roots its own method, never the class that holds it.
    """
    decorators = target.get("decorators") or []
    if isinstance(decorators, str):
        decorators = [decorators]
    lang = target.get("language")
    for dec in decorators:
        dec_str = str(dec) if not isinstance(dec, dict) else (dec.get("name") or "")
        if not dec_str:
            continue
        if is_jvm_override(dec_str, lang):
            if include_override:
                return f"override:{dec_str}"
            continue
        # The shared rule the dead-code tools root on (Spring's `@GetMapping`,
        # `@RestController`, the JVM framework names) as well as this tool's
        # own word list, so a decorator one tool roots is never deletable by
        # the other (L-448).
        if is_entry_point_decorator(dec_str, lang) or (
            not shared_rule_only and _ENTRY_DECORATOR_RE.search(dec_str)
        ):
            return f"decorator:{dec_str}"
    return None


def _member_entry_point(target: dict, index) -> Optional[str]:
    """A decorated entry point among the symbols the target CONTAINS (L-468).

    Deleting a class deletes its methods. A class with no annotation of its
    own that holds a `@GetMapping` handler was graded on the class alone, so
    the verdict certified deleting a live handler with it. Members are found
    by their `parent` id, nested classes included. Only a member's
    decorators count, and only under the shared rule: never the name
    heuristic (a `run` method) and never this tool's loose word list.
    """
    target_id = target.get("id")
    if not target_id:
        return None
    children: dict[str, list[dict]] = {}
    for sym in index.symbols:
        parent = sym.get("parent")
        if parent:
            children.setdefault(parent, []).append(sym)
    stack = list(children.get(target_id, ()))
    seen: set[str] = set()
    while stack:
        sym = stack.pop()
        sid = sym.get("id") or ""
        if sid in seen:
            continue
        seen.add(sid)
        hit = _decorator_entry_point(sym, shared_rule_only=True, include_override=False)
        if hit:
            return f"member:{sym.get('name')} {hit}"
        stack.extend(children.get(sid, ()))
    return None


def _constructor_entry_point(target: dict, index) -> Optional[str]:
    """A JVM constructor is graded on the class it builds (L-480).

    Spring creates a `@Controller` or `@Component` itself and injects through
    its constructor, so the constructor has no caller in the repository while
    the class is live. The constructor carries the class's own indicator, or
    the indicator of a member the class holds.
    """
    if target.get("language") not in _JVM_LANGUAGES:
        return None
    parent_id = target.get("parent")
    get_symbol = getattr(index, "get_symbol", None)
    if not parent_id or get_symbol is None:
        return None
    parent = get_symbol(parent_id)
    if not parent or parent.get("name") != target.get("name"):
        return None
    hit = _detect_entry_point(parent) or _member_entry_point(parent, index)
    return f"constructor_of:{parent.get('name')} {hit}" if hit else None


def _detect_entry_point(target: dict) -> Optional[str]:
    """Return the matched entry-point indicator if target looks like one."""
    hit = _decorator_entry_point(target)
    if hit:
        return hit
    # __main__ / main heuristics
    name = (target.get("name") or "").lower()
    if name in {"main", "__main__", "run", "serve", "cli", "app"}:
        return f"name:{name}"
    return None


def _entry_point_signal(target: dict, index, store, owner: str, name: str) -> Optional[str]:
    """The symbol's own entry-point indicator, else its file's declaration (L-445).

    ``_detect_entry_point`` reads only the symbol (decorators, a few names). A
    Next.js ``route.ts`` handler, a package.json entry or a Go ``main`` program
    is declared by its FILE, which ``find_dead_code`` and ``get_dead_code_v2``
    already read; without it the "no refs at all" path graded a live handler
    ``safe_to_delete``. Both delete paths (this tool and the deletion
    investigator) ask here.
    """
    own = (
        _detect_entry_point(target)
        or _member_entry_point(target, index)
        or _constructor_entry_point(target, index)
    )
    if own:
        return own
    declared = declared_entry_point(index, store, owner, name, target.get("file") or "")
    return f"declared:{declared}" if declared else None


def _runtime_hits(store: IndexStore, owner: str, name: str, symbol_id: str) -> Optional[int]:
    """Best-effort runtime hit count over the indexed trace window.

    Delegates to the one reader (#717); a local copy of this query is how
    `hit_count` outlived the schema that never had it.
    """
    try:
        db_path = store._sqlite._db_path(owner, name)
    except Exception as exc:  # noqa: BLE001
        logger.debug("_runtime_hits: db path unavailable: %s", exc, exc_info=True)
        return None
    return symbol_hit_count(db_path, symbol_id)


def _runtime_data_present(store: IndexStore, owner: str, name: str) -> bool:
    """Has *any* runtime trace been ingested for this repo?

    Distinct from :func:`_runtime_hits` — which conflates "no traces at
    all" with "this particular symbol has zero hits in traces that
    exist." This helper lets ``safe_to_delete`` verdicts caveat
    themselves honestly when the runtime channel was simply never
    populated.
    """
    try:
        db_path = store._sqlite._db_path(owner, name)
        if not db_path.exists():
            return False
        conn = connect_readonly(db_path, isolation_level="")
        try:
            row = conn.execute("SELECT 1 FROM runtime_calls LIMIT 1").fetchone()
            return row is not None
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.debug("check_delete_safe: runtime probe skipped: %s", exc, exc_info=True)
        return False


def _check_dead_code_conf(repo: str, target_id: str, storage_path: Optional[str]) -> float:
    """Look up find_dead_code's confidence score for this symbol."""
    try:
        from .find_dead_code import find_dead_code  # noqa: PLC0415
        out = find_dead_code(
            repo, granularity="symbol", min_confidence=0.0, include_tests=False,
            storage_path=storage_path,
        )
        entries = out.get("dead_symbols") or out.get("results") or []
        for e in entries:
            if e.get("symbol_id") == target_id:
                return float(e.get("confidence", 0.0))
    except Exception as exc:  # noqa: BLE001
        logger.debug("check_delete_safe: find_dead_code lookup skipped: %s", exc, exc_info=True)
    return 0.0


@live_tree_scoped
def check_delete_safe(
    repo: str,
    symbol: str,
    cross_repo: bool = True,
    include_runtime: bool = True,
    storage_path: Optional[str] = None,
) -> dict:
    """Composite preflight: can this symbol be deleted safely?

    Returns one verdict tier, a confidence score, a ranked list of blockers,
    and a one-line recommended action. Reuses find_importers + check_references
    + find_dead_code + runtime evidence; never mutates the codebase.

    Args:
        repo: Repository identifier.
        symbol: Symbol id or name to evaluate.
        cross_repo: Include other indexed repos in the analysis (default True).
        include_runtime: Consult runtime_calls for production evidence (default True).
        storage_path: Custom storage path.

    Returns:
        Dict with ``verdict``, ``confidence``, ``blockers`` list, ``recommended_action``,
        per-signal counts, and ``_meta``.
    """
    start = time.perf_counter()

    try:
        owner, name = resolve_repo(repo, storage_path)
    except ValueError as e:
        return {"error": str(e)}

    # Before the index loads: the check re-indexes a few changed files, or
    # says why the index cannot be shown to match the tree.
    live_tree = live_tree_check(f"{owner}/{name}", storage_path)
    store = IndexStore(base_path=storage_path)
    index = store.load_index(owner, name)
    if not index:
        return index_status_to_tool_error(store.inspect_index(owner, name))

    target = _resolve_target(index, symbol)
    if target is None:
        return symbol_not_found(symbol, index.symbols)

    target_id = target["id"]
    target_name = target.get("name", "")
    target_file = target.get("file", "")

    blockers: list[dict] = []

    # ── Signal 1: entry-point indicator ─────────────────────────────────
    entry_signal = _entry_point_signal(target, index, store, owner, name)
    if entry_signal:
        blockers.append({
            "kind": "entry_point",
            "detail": entry_signal,
            "severity": _SEVERITY_ENTRY_POINT,
        })

    # ── Signal 2: file-level importers (cross_repo when requested) ─────
    # Test-file importers are tracked separately so the verdict can correctly
    # downgrade to test_coverage_only when nothing but tests imports the file.
    external_import_count = 0
    test_import_count = 0
    cross_repo_count = 0
    try:
        from .find_importers import find_importers  # noqa: PLC0415
        importers_out = find_importers(
            repo=f"{owner}/{name}", file_path=target_file,
            cross_repo=cross_repo, storage_path=storage_path,
        )
        for entry in importers_out.get("importers", []) or []:
            if entry.get("cross_repo"):
                cross_repo_count += 1
                blockers.append({
                    "kind": "cross_repo_import",
                    "repo": entry.get("source_repo", ""),
                    "file": entry.get("file", ""),
                    "severity": _SEVERITY_CROSS_REPO,
                })
            else:
                imp_file = entry.get("file", "")
                if imp_file and imp_file != target_file:
                    if _is_test_file(imp_file):
                        test_import_count += 1
                        blockers.append({
                            "kind": "test_import",
                            "file": imp_file,
                            "severity": _SEVERITY_TEST_ONLY,
                        })
                    else:
                        external_import_count += 1
                        blockers.append({
                            "kind": "external_import",
                            "file": imp_file,
                            "severity": _SEVERITY_EXTERNAL_IMPORT,
                        })
    except Exception as exc:  # noqa: BLE001
        logger.debug("check_delete_safe: find_importers skipped: %s", exc, exc_info=True)

    # ── Signal 3: identifier text refs (catches duck-typed callers) ────
    internal_ref_count = 0
    test_ref_count = 0
    # (LEDGER L-348) Content references in any file but the target's own: when
    # there are none, a file-level importer is the whole of an "external use".
    refs_outside_target_file = 0
    refs_searched = False
    try:
        from . import check_references  # noqa: PLC0415
        # ⚠⚠ (LEDGER L-89) EVERY file, never a page. The public tool caps its
        # content search at 20 files (100 at most), and this verdict was built
        # from that page alone: twenty test files that merely MENTION the name
        # pushed the one real caller off it, and a used function graded
        # `test_coverage_only`. An absence claim needs the whole corpus -- a
        # count taken after the page is cut describes the page (#559). The
        # cost is at most one full scan, which a no-match search pays anyway.
        # (LEDGER L-91) Exclude the TARGET's span only: a same-named method
        # elsewhere that calls the target is a caller, not "a definition".
        ref_entries = [check_references._check_single(
            identifier=target_name, index=index, search_content=True,
            max_content_results=max(1, len(index.source_files)),
            owner=owner, name=name, store=store, start=time.perf_counter(),
            target_span=check_references.target_span_of(target),
        )]
        for entry in ref_entries:
            for ref in entry.get("content_references", []) or []:
                ref_file = ref.get("file", "")
                if not ref_file:
                    continue
                if ref_file != target_file:
                    refs_outside_target_file += 1
                # ⚠⚠ `ref_file == target_file` used to be skipped here, and it
                # was #406's defect one layer up: it discarded the FILE when the
                # thing that must be excluded is the DEFINITION. Before
                # v1.108.226 the skip was unreachable — `check_references` never
                # returned a reference in the defining file — so nothing showed
                # it was wrong. Measured on the two-function module in
                # tests/test_v1_108_226.py: `helper`, called by `main()` one line
                # below it, came back **`safe_to_delete` with zero blockers**.
                # That is this tool's whole job, answered backwards.
                #
                # `check_references` now excludes the definition's own line span,
                # so a reference reported in `target_file` is a genuine
                # same-file use and belongs in the count.
                if _is_test_file(ref_file):
                    test_ref_count += 1
                    if test_ref_count <= 3:
                        blockers.append({
                            "kind": "test_reference",
                            "file": ref_file,
                            "line": check_references.first_match_line(ref),
                            "severity": _SEVERITY_TEST_ONLY,
                        })
                else:
                    internal_ref_count += 1
                    if internal_ref_count <= 3:
                        blockers.append({
                            "kind": "internal_reference",
                            "file": ref_file,
                            "line": check_references.first_match_line(ref),
                            "severity": _SEVERITY_INTERNAL_REF,
                        })
        refs_searched = True
    except Exception as exc:  # noqa: BLE001
        logger.debug("check_delete_safe: check_references skipped: %s", exc, exc_info=True)

    # ── Signal 4: dead-code confidence ─────────────────────────────────
    dead_code_conf = _check_dead_code_conf(f"{owner}/{name}", target_id, storage_path)
    # ...and whether the corpus behind it can support an absence claim at all
    # (#566). Same authority `find_dead_code` uses, never a second reading.
    # ⚠ Imported at MODULE level deliberately: a function-local import resolves
    # through `_corpus_adequacy`'s globals, so patching it here would silently
    # do nothing -- the `cli/policy.py` monkeypatch trap, found by a test that
    # patched this name and watched the verdict not move.
    # Signal 3 searches the stored text, and under `cache_mode: metadata_only`
    # that is missing or an old copy: only a full index writes it (L-489).
    corpus_adequacy = assess_corpus(
        index, live_tree=live_tree,
        extra_blockers=text_blockers(),
    )

    # ── Signal 5: runtime evidence (Phase 7) ────────────────────────────
    runtime_hits = _runtime_hits(store, owner, name, target_id) if include_runtime else None
    runtime_data_present = _runtime_data_present(store, owner, name) if include_runtime else False
    if runtime_hits and runtime_hits > 0:
        blockers.append({
            "kind": "runtime_observed",
            "hit_count": runtime_hits,
            "severity": _SEVERITY_RUNTIME,
        })

    # ── Signal 6: SCIP compiler-verified references (compile-time evidence) ──
    # Files the compiler proved reference the target but the import graph + text
    # search missed (dynamic dispatch, barrel re-exports). A non-test external
    # one is proof the symbol is used — it flips an otherwise safe_to_delete
    # verdict to blocked. Honest no-op without ingested SCIP.
    from ._scip_consume import scip_reference_files, scip_meta_block  # noqa: PLC0415
    scip_external_count = 0
    scip_test_count = 0
    scip_block: Optional[dict] = None
    _scip_files, _scip_meta, _scip_stale = scip_reference_files(store, owner, name, target_id)
    _scip_files.pop(target_file, None)  # self-references are not external uses
    for _f in sorted(_scip_files):
        if _is_test_file(_f):
            scip_test_count += 1
            blockers.append({
                "kind": "scip_test_reference", "file": _f,
                "severity": _SEVERITY_TEST_ONLY, "verification": "compiler_verified",
            })
        else:
            scip_external_count += 1
            blockers.append({
                "kind": "scip_reference", "file": _f,
                "severity": _SEVERITY_SCIP, "verification": "compiler_verified",
            })
    if _scip_files:
        scip_block = scip_meta_block(
            _scip_meta, _scip_stale,
            verified_external_refs=scip_external_count, verified_test_refs=scip_test_count,
        )

    # ── Verdict selection ──────────────────────────────────────────────
    # Order matters — most restrictive first. Tests are counted separately
    # from external imports so test-only consumption downgrades the verdict.
    total_test_signals = test_ref_count + test_import_count + scip_test_count
    total_external_signals = external_import_count
    total_internal_signals = internal_ref_count

    # (L-445) A symbol's own indicator keeps its place. An entry point declared
    # by the symbol's FILE ranks below positive evidence of use: a file other
    # repos import, or one the compiler proves referenced, keeps that verdict,
    # its confidence and its action.
    _declared_by_file = bool(entry_signal) and entry_signal.startswith("declared:")
    if runtime_hits and runtime_hits > 0:
        verdict = "runtime_observed"
    elif entry_signal and not _declared_by_file:
        verdict = "entry_point"
    elif cross_repo_count > 0:
        verdict = "cross_repo_blocking"
    elif scip_external_count > 0:
        verdict = "scip_referenced"
    elif _declared_by_file:
        verdict = "entry_point"
    elif (
        total_external_signals > 0
        and refs_outside_target_file == 0
        and internal_ref_count == 0
        and test_ref_count == 0
        and refs_searched
        and _content_search_read_every(
            index, store, owner, name,
            # ⚠ (review round 2) The target's own file too: unread, its
            # same-file uses go uncounted and "its own file included" is false.
            # ⚠ (L-349 review) And the test importers: unread, a test that
            # names the symbol goes uncounted and `test_ref_count` reads 0.
            [target_file] + [
                b["file"] for b in blockers
                if b.get("kind") in ("external_import", "test_import")
            ],
            target_name,
        )
    ):
        # ⚠⚠ (LEDGER L-348) Another file imports the target's FILE, and no
        # indexed file names the symbol, its own included.
        # `external_uses_blocking` asserted a use nobody makes (an unexported
        # helper beside an exported function). The delete stays blocked: a
        # wildcard import, a computed member access or a re-export reaches a
        # symbol without writing its name, and no text search sees them. So
        # this verdict is BOUNDED, never terminal, and names the reading that
        # settles it. Each condition is load-bearing:
        #   - a same-file use is a found use; hiding it under this verdict
        #     dropped it from the answer (review), so it stays external;
        #   - `refs_searched`: a search that raised found nothing;
        #   - the importers were READ: a search that skipped them (missing or
        #     unreadable content, an unspanned same-named definition) found
        #     nothing either, and called a named use "no other file names it".
        verdict = "file_import_only"
    elif total_external_signals > 0:
        verdict = "external_uses_blocking"
    elif total_internal_signals > 0:
        verdict = "internal_uses_blocking"
    elif total_test_signals > 0:
        verdict = "test_coverage_only"
    elif dead_code_conf >= 0.9:
        verdict = "safe_to_delete"
    elif (total_internal_signals == 0 and total_external_signals == 0
          and total_test_signals == 0):
        # No refs at all, but dead-code analysis didn't reach high confidence.
        # Still surface as safe with a slightly lower confidence score.
        verdict = "safe_to_delete"
    else:
        verdict = "internal_only"

    # ── Corpus adequacy (#566/#569) ────────────────────────────────────
    # ⚠⚠ This is the DESTRUCTIVE surface of the same defect, and the branch
    # above is why it needed its own fix: the "no refs at all" fallback reaches
    # `safe_to_delete` REGARDLESS of dead_code_conf, and then floors the
    # confidence at 0.85. Capping `find_dead_code` alone left that path
    # certifying a delete over a stale index — the twelve `encoding/schemas`
    # encoders of #569 have no refs at all, so each one graded safe at 0.85.
    #
    # ⚠ Only the ABSENCE verdicts are overridden. A found importer is positive
    # evidence and an inadequate corpus cannot unfind it, which is the same
    # asymmetry `_HARD_BLOCKER` already encodes.
    # ── The name cannot reach a call site (#714) ───────────────────────
    # ⚠⚠ A SECOND cause with the same destructive shape, and it is not fixed
    # by re-indexing. A C# operator is invoked as `a + b`, an indexer as
    # `a[0]`, a conversion as `(string)a` -- the declaration's name
    # (`operator +`, `this[]`, `explicit operator string`) appears at NO call
    # site by construction, so "no references found" is not evidence about it.
    # Measured before this branch existed: on a corpus where every one of them
    # was used, the ordinary method in the same file returned
    # `internal_uses_blocking` and `operator +` returned `safe_to_delete` at
    # confidence 1.0, "No callers or refs found."
    #
    # ⚠ Same asymmetry as corpus adequacy: only ABSENCE verdicts are replaced.
    # A found reference is positive evidence, and an unsearchable name cannot
    # unfind it.
    unreachable_name = None
    if (
        # ⚠ `target`, the RESOLVED symbol -- not the `symbol` argument, which is
        # whatever the caller passed. Reading the argument would have looked
        # right: an id (`…::Vec.operator +#method`) is not an identifier either,
        # so the branch would fire for ids and silently not for plain names.
        not _name_reachability.name_can_appear_at_a_call_site(
            target.get("name", ""), target.get("language")
        )
        and verdict in ("safe_to_delete", "internal_only", "test_coverage_only", "file_import_only")
    ):
        verdict = "name_not_searchable"
        unreachable_name = {
            "action": "read the call sites by hand, or check runtime evidence",
            "why": (
                f"{target.get('name', '')!r} is not a name any call site writes, so a "
                f"reference search over names cannot establish that nothing uses it"
            ),
        }
        blockers.append({
            "kind": "name_not_searchable",
            "blockers": [unreachable_name["why"]],
            "severity": _SEVERITY_INTERNAL_REF,
        })

    # ── A dynamic import can load its file (LEDGER L-70) ───────────────
    # ⚠⚠ The destructive surface of #876's boundary. `get_blast_radius`
    # refused an empty walk for a file a package- or prefix-scoped dynamic
    # import can reach, while this tool certified the same symbol
    # `safe_to_delete`: the loader names the module at runtime, so no
    # importer and no reference exist to find. Same asymmetry as the two
    # gates above: only ABSENCE verdicts are replaced. An opaque site is
    # not a blocker (jjg, 2026-09-29); `get_blast_radius` discloses it.
    dynamic_gap = None
    reaching = DynamicBoundary(index.imports).reaching(target.get("file", ""))
    # (LEDGER L-81) `name_not_searchable` gains the gap and the blocker and
    # keeps its name, the narrower cause; skipping it hid the loaders. So does
    # `file_import_only` (LEDGER L-348): a loader is one more way to reach it.
    if reaching and verdict in (
        "safe_to_delete", "internal_only", "test_coverage_only", "name_not_searchable",
        "file_import_only",
    ):
        if verdict not in ("name_not_searchable", "file_import_only"):
            verdict = "dynamic_import_boundary"
        dynamic_gap = {
            "action": "read the named loaders for the module names they can produce",
            "why": (
                f"{len(reaching)} file(s) import a module by a computed name that can "
                f"reach this file (e.g. {reaching[0]}), so finding no importer is not "
                "evidence that nothing loads it"
            ),
        }
        blocker = {
            "kind": "dynamic_import_boundary",
            "blockers": [dynamic_gap["why"]],
            "files": reaching[:DYNAMIC_FILES_CAP],
            "severity": _SEVERITY_INTERNAL_REF,
        }
        if len(reaching) > DYNAMIC_FILES_CAP:
            blocker["files_total"] = len(reaching)
        blockers.append(blocker)

    # A .NET control, master page or build item, a schema a build compiles, or
    # an ERB view, is reached by an edge the index does not carry (LoadControl,
    # a stored control path, the project file, a code generator, `render` or a
    # controller's convention): the same unproven
    # absence as a dynamic import, under the same verdict.
    unseen = unseen_consumer(
        target.get("file", ""),
        dotnet=has_dotnet_evidence(index.source_files),
    )
    unseen_gap = False
    if unseen and dynamic_gap is None and verdict in (
        "safe_to_delete", "internal_only", "test_coverage_only", "name_not_searchable",
    ):
        if verdict != "name_not_searchable":
            verdict = "dynamic_import_boundary"
        unseen_gap = True
        dynamic_gap = {
            "action": (
                "check for a build or code generator outside the index that "
                "compiles this schema"
                if unseen == "schema_consumer"
                else "check for a `render` call naming this view, or a controller "
                "action or framework that renders it by convention"
                if unseen == "template_rendered"
                else "check how the host loads this file (LoadControl, a stored "
                "control path, the project file)"
            ),
            "why": (
                f"{target.get('file', '')} is {unseen}: it can be reached by an edge "
                "the index does not carry, so finding no importer is not evidence "
                "that nothing uses it"
            ),
        }
        blockers.append({
            "kind": unseen,
            "blockers": [dynamic_gap["why"]],
            "severity": _SEVERITY_INTERNAL_REF,
        })

    # (LEDGER L-59) A Go file no `go.mod` the index read covers: its imports
    # could not be mapped to directories, so finding no importer is not
    # evidence. `find_dead_code` caps the same file through the same rule;
    # capping the report alone would leave this tool certifying the delete.
    from ._csharp_imports import (  # noqa: PLC0415
        csharp_file_without_import_graph,
        why_no_import_graph,
    )
    from .find_dead_code import go_file_outside_module_map  # noqa: PLC0415

    if (
        dynamic_gap is None
        and go_file_outside_module_map(index, target.get("file", ""))
        and verdict in ("safe_to_delete", "internal_only", "test_coverage_only", "name_not_searchable")
    ):
        if verdict != "name_not_searchable":
            verdict = "dynamic_import_boundary"
        unseen_gap = True
        dynamic_gap = {
            "action": "index the tree with its go.mod, or check its importers by hand",
            "why": (
                f"{target.get('file', '')} is a Go file no go.mod in the index covers, "
                "so its package's import paths could not be mapped to files and finding "
                "no importer is not evidence that nothing imports it"
            ),
        }
        blockers.append({
            "kind": "go_module_unknown",
            "blockers": [dynamic_gap["why"]],
            "severity": _SEVERITY_INTERNAL_REF,
        })

    # The C# counterpart: an extension-method call and reflection leave no
    # edge, so finding no importer is not evidence for a C# file. Its type
    # edges let a C# symbol reach `file_import_only`, an absence claim over
    # importers that are a lower bound; it keeps its name, the narrower cause,
    # as `name_not_searchable` does, and gains the gap.
    if (
        dynamic_gap is None
        and csharp_file_without_import_graph(target.get("file", ""))
        and verdict in (
            "safe_to_delete", "internal_only", "test_coverage_only", "name_not_searchable", "file_import_only",
        )
    ):
        if verdict not in ("name_not_searchable", "file_import_only"):
            verdict = "dynamic_import_boundary"
        unseen_gap = True
        dynamic_gap = {
            "action": "search the project for the type and member names by hand, "
            "including views and reflection",
            "why": (
                f"{target.get('file', '')}: "
                f"{why_no_import_graph(target.get('file', ''))}, and finding no "
                "importer is not evidence that nothing uses it"
            ),
        }
        blockers.append({
            "kind": "csharp_namespace_imports",
            "blockers": [dynamic_gap["why"]],
            "severity": _SEVERITY_INTERNAL_REF,
        })

    corpus_gap = None
    # ⚠ Evaluated after the dynamic gate too: when that gate has already
    # replaced the absence verdict, a thin corpus is still a blocker and a
    # gap, and dropping it would hide the re-index that could change the
    # answer. The dynamic verdict keeps the name; it is the narrower cause,
    # and so does `name_not_searchable` (LEDGER L-81).
    # (LEDGER L-348 review) `file_import_only` is an absence claim too ("no
    # indexed file names it"): a withheld or stale file can be the one that
    # does. It keeps its name, the narrower cause, and gains the re-index gap.
    if not corpus_adequacy.adequate and verdict in (
        "safe_to_delete", "internal_only", "test_coverage_only", "dynamic_import_boundary",
        "name_not_searchable", "file_import_only",
    ):
        if verdict not in ("dynamic_import_boundary", "name_not_searchable", "file_import_only"):
            verdict = "corpus_inadequate"
        corpus_gap = {
            "action": "re-index this repo",
            "why": corpus_adequacy.warning(),
        }
        blockers.append({
            "kind": "corpus_inadequate",
            "blockers": list(corpus_adequacy.blockers),
            "severity": _SEVERITY_INTERNAL_REF,
        })

    # ── A file import is the only block (LEDGER L-348) ─────────────────
    import_gap = None
    if verdict == "file_import_only":
        importer_files = [b["file"] for b in blockers if b.get("kind") == "external_import"]
        shown = ", ".join(importer_files[:3]) + (
            f" and {len(importer_files) - 3} more" if len(importer_files) > 3 else ""
        )
        import_gap = {
            "action": (
                "read the importing files for a wildcard import, a member access "
                "by a computed name, or a re-export"
            ),
            "why": (
                f"{shown} import {target_file}, but the reference search found "
                f"{target_name!r} in no file it read, and it read those files and "
                f"{target_file}"
            ),
        }

    # ── Confidence ─────────────────────────────────────────────────────
    # Start at dead-code confidence (or 0.5 baseline) and decay per blocker.
    confidence = max(0.5, dead_code_conf)
    if verdict == "corpus_inadequate":
        # ⚠ The floor below is what made the old path dangerous: it raised an
        # unproven verdict to 0.85. Nothing was established here, so nothing is
        # floored.
        confidence = min(confidence, corpus_adequacy.ceiling)
    elif verdict == "dynamic_import_boundary":
        # Nothing was established either way: the same ceiling the other
        # unproven absence uses, never the 0.85 floor `safe_to_delete` gets.
        confidence = min(confidence, UNPROVEN_CEILING)
        if corpus_gap:
            confidence = min(confidence, corpus_adequacy.ceiling)
    elif verdict == "name_not_searchable":
        # ⚠ NOT `corpus_adequacy.ceiling`: the corpus may be perfectly adequate
        # -- the first draft used it and published confidence 1.0 on a refusal,
        # because adequacy answers a different question. `UNPROVEN_CEILING` is
        # the number this project already uses for "an absence nothing could
        # establish", which is exactly this.
        confidence = min(confidence, UNPROVEN_CEILING)
    elif verdict == "safe_to_delete":
        confidence = max(confidence, 0.85 if dead_code_conf < 0.9 else 0.95)
    elif verdict == "runtime_observed":
        confidence = 0.05  # nearly certain unsafe
    elif verdict == "cross_repo_blocking":
        confidence = 0.10
    elif verdict == "scip_referenced":
        confidence = 0.10  # compiler-proven external use
    elif verdict == "entry_point":
        confidence = 0.20
    elif verdict == "file_import_only":
        # ⚠⚠ (LEDGER L-348 review) The SAME confidence `external_uses_blocking`
        # gives, never more. The first draft used UNPROVEN_CEILING, which
        # caps a would-be-safe verdict DOWN; here it raised a blocking one from
        # 0.25 to 0.6, so adding an importer made a symbol look safer than it
        # did with none (0.45 as `internal_uses_blocking`). This verdict
        # corrects a claim; it must not move any symbol toward safe.
        confidence = 0.25
    elif verdict == "external_uses_blocking":
        confidence = 0.25
    elif verdict == "internal_uses_blocking":
        confidence = 0.45
    elif verdict == "test_coverage_only":
        confidence = 0.65
    elif verdict == "internal_only":
        confidence = 0.55

    # ── Recommended action ─────────────────────────────────────────────
    # Honest-hint caveat: when the verdict relies on the *absence* of
    # runtime evidence but no traces have ever been ingested for this
    # repo, the runtime channel can't actually prove safety — only
    # static signals can. Surface that in the recommended_action so
    # operators don't read "safe" as "we checked production traffic."
    safe_action = "No callers, refs, or runtime hits found — deletion appears safe."
    if include_runtime and not runtime_data_present:
        safe_action = (
            "No callers or refs found. Static signals only — no runtime traces "
            "ingested for this repo, so production traffic was not consulted. "
            "Run `import-trace` against representative traffic to strengthen this verdict."
        )

    actions = {
        "safe_to_delete": safe_action,
        "name_not_searchable": (
            "No references found BY NAME, and no call site would write this "
            "name: it is invoked syntactically. Read the call sites, or check "
            "runtime evidence, before deleting."
        ),
        "dynamic_import_boundary": (
            f"No static importer or reference found, but {dynamic_gap['why']}. "
            f"Before deleting, {dynamic_gap['action']}."
            if unseen_gap
            else "No static importer or reference found, but a dynamic import scoped to "
            "this package can load the file. Read the named loaders before deleting."
        ),
        "corpus_inadequate": (
            "No references found, but this index cannot support that as proof. "
            + (corpus_adequacy.warning() or "")
        ),
        "test_coverage_only": "Only tests reference this symbol. Remove the tests alongside it.",
        "internal_only": "Refs exist only in the same file. Safe with local refactor.",
        "internal_uses_blocking": (
            f"{internal_ref_count} internal reference(s) found. Rename/refactor callers first."
        ),
        "file_import_only": (
            f"{import_gap['why']}. The import alone keeps this blocked: "
            f"{import_gap['action']} before deleting."
            if import_gap
            else "Another file imports this file, but the reference search found this "
            "symbol's name in no file it read, the importers and its own file among them. "
            "Read the importing files before deleting."
        ),
        "external_uses_blocking": (
            f"{external_import_count} other file(s) in this repo import this. Update importers first."
        ),
        "scip_referenced": (
            f"{scip_external_count} file(s) carry a compiler-verified reference to this symbol "
            "(SCIP) that the import graph and text search didn't surface — dynamic dispatch or "
            "barrel re-exports. Update those call sites before deleting."
        ),
        "cross_repo_blocking": (
            f"{cross_repo_count} other repo(s) in the suite depend on this. Coordinate a deprecation."
        ),
        "runtime_observed": (
            f"Runtime traces show {runtime_hits} hits — this code runs in production. "
            "Investigate why static analysis missed the callers."
        ),
        "entry_point": (
            f"Overrides a supertype method ({entry_signal}): callers reach it through the "
            "supertype, which may be a library type this index does not hold. Never delete "
            "it on the absence of callers; check what the supertype requires."
            if (entry_signal or "").startswith("override:")
            else f"Entry-point indicator ({entry_signal}) — invoked externally by framework/CLI/protocol. "
            "Never delete blindly; verify routing config."
        ),
    }

    # Rank blockers by severity, truncate to top 5
    blockers.sort(key=lambda b: -b.get("severity", 0))
    blockers_out = blockers[:5]

    # Token-savings ledger (cheap response)
    raw_bytes = int(target.get("byte_length", 0) or 0) + 1000
    response_bytes = 800
    tokens_saved = estimate_savings(raw_bytes, response_bytes)
    total_saved = record_savings(tokens_saved, tool_name="check_delete_safe")

    elapsed = (time.perf_counter() - start) * 1000

    # L-445: a profile pattern that covers a whole source tree is not read as
    # an entry point here. Say so where it applied, so the verdict is not read
    # as the framework's word that nothing invokes this file.
    excluded_pattern = (
        None if entry_signal else excluded_source_tree_pattern(index, target_file)
    )
    recommended_action = actions.get(verdict, "Review blockers before deletion.")
    if excluded_pattern:
        recommended_action += (
            f" The {excluded_pattern['profile']} profile declares this file through "
            f"`{excluded_pattern['pattern']}`, which covers a whole source tree and is "
            "not read as an entry point here; check whether the framework invokes "
            "this symbol before deleting it."
        )

    result = {
        "verdict": verdict,
        "confidence": round(confidence, 2),
        "target": {
            "symbol_id": target_id,
            "name": target_name,
            "kind": target.get("kind", ""),
            "file": target_file,
            "line": target.get("line", 0),
        },
        "blockers": blockers_out,
        "recommended_action": recommended_action,
        # Executable stop rule beside the certainty language. `terminal` means
        # no further jcodemunch call moves this verdict; it does NOT mean safe.
        # See tools/_stop_rule.py for why this ships by default.
        "stop_rule": build_stop_rule(
            "check_delete_safe",
            verdict,
            cross_repo=cross_repo,
            include_runtime=include_runtime,
            runtime_data_present=runtime_data_present,
            corpus_gap=corpus_gap,
            dynamic_gap=dynamic_gap,
            name_gap=unreachable_name,
            import_gap=import_gap,
        ),
        "corpus_adequacy": corpus_adequacy.as_dict(),
        "signals": {
            "external_import_count": external_import_count,
            "test_import_count": test_import_count,
            "cross_repo_count": cross_repo_count,
            "internal_ref_count": internal_ref_count,
            "test_ref_count": test_ref_count,
            "scip_external_ref_count": scip_external_count,
            "scip_test_ref_count": scip_test_count,
            "dead_code_confidence": round(dead_code_conf, 3),
            "entry_point": entry_signal,
        },
        "_meta": {
            "timing_ms": round(elapsed, 1),
            "tokens_saved": tokens_saved,
            "total_tokens_saved": total_saved,
            **cost_avoided(tokens_saved, total_saved),
        },
    }
    if not corpus_adequacy.adequate:
        result["signal_warning"] = corpus_adequacy.warning()
    if scip_block is not None:
        result["_meta"]["scip"] = scip_block
    if excluded_pattern:
        result["signals"]["entry_point_pattern_excluded"] = excluded_pattern
    if runtime_hits is not None:
        result["signals"]["runtime_hits"] = runtime_hits
    if include_runtime:
        result["signals"]["runtime_data_present"] = runtime_data_present
    return result
