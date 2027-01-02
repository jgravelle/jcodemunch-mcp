"""MCP server for jcodemunch-mcp."""

import argparse
import asyncio
import atexit
import errno
import functools
import hmac
import json
import jsonschema
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import IO, Any, Optional

# Before anything slow: records the parent PID, so a client that dies while
# this server is still importing is still seen as gone (BACKLOG row 64).
from . import parent_watch as _parent_watch_origin  # noqa: F401,E402

from mcp.server import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.types import Tool, ToolAnnotations, TextContent, Resource, Prompt, PromptMessage, GetPromptResult, CallToolResult

from .cli._stdio import _force_utf8_stdio
from . import __version__
from . import config as config_module
from . import path_arguments as _path_arguments
from .embeddings.advice import PROVIDER_HINT as _PROVIDER_HINT
from . import runtime_identity
from .tools import _arg_contract
# Tool modules are imported lazily inside each call_tool() dispatch branch.
# This defers loading heavy dependencies (tree-sitter, httpx, pathspec) until
# the first actual call to a tool that needs them, reducing cold-start latency
# for sessions that only use query tools and never trigger indexing.
from .parser.symbols import KIND_ORDER, VALID_KINDS
from .summarizer import get_provider_name
from .reindex_state import await_freshness_if_strict
from .storage import result_cache_invalidate as _result_cache_invalidate
from .storage import result_cache_write_epoch as _result_cache_write_epoch
from .storage import result_cache_evict_if_written_since as _result_cache_evict_if_written_since
from .storage import write_pulse as _write_pulse

try:
    from .watcher import watch_folders, WatcherError, WatcherManager
except ImportError:
    watch_folders = None  # type: ignore[assignment, misc]
    WatcherManager = None  # type: ignore[assignment, misc]
    WatcherError = type("WatcherError", (Exception,), {})  # type: ignore[assignment, misc]

# Global watcher manager instance (set in _run_server_with_watcher)
_watcher_manager: Optional["WatcherManager"] = None


# Canonical list of all registered tool names (unfiltered).
# Keep in sync with _build_tools_list(). Used by `config --check` and
# `claude-md --generate` to detect CLAUDE.md / hook-script drift.
_CANONICAL_TOOL_NAMES: tuple[str, ...] = (
    # Indexing
    "index_repo", "index_folder", "summarize_repo", "index_file",
    "index_dependency",
    # Discovery
    "list_repos", "resolve_repo", "suggest_queries",
    "get_repo_outline", "get_file_tree", "get_file_outline",
    # Search & Retrieval
    "search_symbols", "get_symbol_source", "get_context_bundle",
    "get_file_content", "search_text", "search_columns", "get_ranked_context",
    "assemble_task_context",
    # Relationships
    "find_importers", "find_references", "check_references",
    "get_dependency_graph", "get_class_hierarchy", "get_related_symbols",
    "get_call_hierarchy",
    # Impact & Safety
    "get_blast_radius", "check_rename_safe", "check_delete_safe", "check_edit_safe",
    "get_impact_preview", "get_changed_symbols", "plan_refactoring",
    "get_symbol_provenance", "get_pr_risk_profile", "get_endpoint_impact",
    # Symbol navigation
    "find_implementations",
    # Architecture
    "get_dependency_cycles", "get_coupling_metrics", "get_layer_violations",
    "get_extraction_candidates", "get_cross_repo_map", "get_group_contracts",
    "get_tectonic_map", "get_signal_chains", "get_decorator_census", "get_architecture_metrics",
    "render_diagram", "get_project_intel", "list_workspaces",
    # Quality & Metrics
    "get_symbol_complexity", "get_churn_rate", "get_delivery_metrics", "get_hotspots",
    "get_parity_map",
    "get_repo_health", "get_symbol_importance", "get_repo_map", "find_dead_code",
    "get_dead_code_v2", "get_untested_symbols", "find_similar_symbols", "search_ast",
    # Diffs & Embeddings
    "get_symbol_diff", "embed_repo",
    # Utilities
    "get_session_stats", "get_session_context", "get_session_snapshot", "plan_turn", "register_edit", "invalidate_cache", "test_summarizer",
    "audit_agent_config", "get_watch_status", "analyze_perf", "tune_weights", "check_embedding_drift",
    "suggest_corrections",
    # Canonical handoff (#374)
    "finalize_handoff",
    # Agent stand-up briefing
    "digest",
    # Health-radar diff (PR-time diff-grade reports)
    "diff_health_radar",
    # Per-file risk (powers VS Code gutter)
    "get_file_risk",
    # Runtime tier switching
    "set_tool_tier", "announce_model",
    # Composite retrieval
    "winnow_symbols",
    # Runtime trace ingest + analytics (Phases 1-6)
    "import_runtime_signal",
    "get_runtime_coverage",
    "find_hot_paths",
    "find_unused_paths",
    "get_redaction_log",
    # Self-guide (force-included; lets one-line CLAUDE.md pull full policy on demand)
    "jcodemunch_guide",
)

# Category groupings for the generated CLAUDE.md snippet (`claude-md --generate`).
# Module-level so test_tool_registration_consistency can enumerate it: every
# tool the builder emits must appear here AND in _CANONICAL_TOOL_NAMES, or the
# meta-test fails listing the gap. Keeps a new tool from drifting across the
# registration surfaces (the recurring "added the tool in 4 of 5 places" trap).
_SNIPPET_TOOL_CATEGORIES: list[tuple[str, list[str]]] = [
    ("Indexing", ["index_repo", "index_folder", "summarize_repo", "index_file",
                  "index_dependency"]),
    ("Discovery", ["list_repos", "resolve_repo", "suggest_queries",
                   "get_repo_outline", "get_file_tree", "get_file_outline"]),
    ("Search & Retrieval", ["search_symbols", "get_symbol_source", "get_context_bundle",
                             "get_file_content", "search_text", "search_columns",
                             "get_ranked_context", "assemble_task_context"]),
    ("Relationships", ["find_importers", "find_references", "check_references",
                       "get_dependency_graph", "get_class_hierarchy",
                       "get_related_symbols", "get_call_hierarchy",
                       "find_implementations"]),
    ("Impact & Safety", ["get_blast_radius", "check_rename_safe", "check_delete_safe",
                          "check_edit_safe",
                          "get_impact_preview", "get_changed_symbols",
                          "plan_refactoring", "get_symbol_provenance",
                          "get_pr_risk_profile", "get_endpoint_impact"]),
    ("Architecture", ["get_dependency_cycles", "get_coupling_metrics",
                      "get_layer_violations", "get_extraction_candidates",
                      "get_cross_repo_map", "get_tectonic_map",
                      "get_signal_chains", "render_diagram",
                      "get_project_intel", "list_workspaces",
                      "get_group_contracts", "get_decorator_census",
                      "get_architecture_metrics"]),
    ("Quality & Metrics", ["get_symbol_complexity", "get_churn_rate",
                            "get_delivery_metrics", "get_parity_map", "get_hotspots",
                            "get_repo_health", "diff_health_radar",
                            "get_file_risk", "get_symbol_importance",
                            "get_repo_map", "find_similar_symbols",
                            "find_dead_code", "get_dead_code_v2",
                            "get_untested_symbols", "search_ast",
                            "winnow_symbols"]),
    ("Diffs & Embeddings", ["get_symbol_diff", "embed_repo"]),
    ("Session-Aware Routing", ["plan_turn", "get_session_context", "get_session_snapshot", "register_edit", "digest", "finalize_handoff"]),
    ("Utilities", ["get_session_stats", "analyze_perf", "tune_weights", "check_embedding_drift",
                    "invalidate_cache", "test_summarizer",
                    "audit_agent_config", "suggest_corrections", "get_watch_status"]),
    ("Runtime Trace Ingest & Analytics", [
        "import_runtime_signal", "get_runtime_coverage",
        "find_hot_paths", "find_unused_paths", "get_redaction_log",
    ]),
    ("Runtime Tier Switching", ["set_tool_tier", "announce_model"]),
    ("Self-Guide", ["jcodemunch_guide"]),
]

# --------------------------------------------------------------------------- #
# Tool profiles: tiered sets for controlling context budget.                   #
# core ⊂ standard ⊂ full.  Config key: tool_profile (default "full").         #
# --------------------------------------------------------------------------- #
_TOOL_TIER_CORE: frozenset[str] = frozenset({
    # Indexing
    "index_repo", "index_folder", "index_file",
    # Discovery
    "list_repos", "resolve_repo", "get_repo_outline",
    "get_file_tree", "get_file_outline",
    # Search & Retrieval
    "search_symbols", "get_symbol_source", "get_file_content",
    "search_text", "get_context_bundle", "get_ranked_context",
    "assemble_task_context",
    # Relationships
    "find_importers", "find_references",
})

_TOOL_TIER_STANDARD: frozenset[str] = _TOOL_TIER_CORE | frozenset({
    # Indexing extras
    "summarize_repo", "embed_repo", "index_dependency",
    "import_runtime_signal", "get_runtime_coverage", "find_hot_paths", "find_unused_paths",
    "get_redaction_log",
    # Discovery extras
    "suggest_queries", "search_columns",
    # Relationships
    "check_references", "get_dependency_graph",
    "get_class_hierarchy", "get_related_symbols", "get_call_hierarchy",
    # Impact & Safety
    "get_blast_radius", "check_rename_safe", "check_delete_safe", "check_edit_safe",
    "get_impact_preview", "get_changed_symbols", "get_symbol_diff",
    "get_symbol_provenance", "get_pr_risk_profile", "get_endpoint_impact",
    # Symbol navigation
    "find_implementations",
    # Quality & Metrics
    "get_symbol_complexity", "get_churn_rate", "get_delivery_metrics", "get_hotspots",
    "get_parity_map",
    "get_symbol_importance", "get_repo_map", "find_dead_code", "get_dead_code_v2",
    "get_untested_symbols", "find_similar_symbols",
    "get_repo_health", "search_ast", "winnow_symbols",
    # Architecture
    "get_dependency_cycles", "get_coupling_metrics", "get_layer_violations",
    "get_cross_repo_map", "get_group_contracts",
    "get_tectonic_map", "get_signal_chains", "get_decorator_census", "get_architecture_metrics",
    "render_diagram", "get_project_intel", "list_workspaces",
    # Utilities
    "invalidate_cache", "get_watch_status", "analyze_perf", "tune_weights", "check_embedding_drift",
    "suggest_corrections",
    # Canonical handoff (#374)
    "finalize_handoff",
    # Agent stand-up briefing
    "digest",
    # Health-radar diff
    "diff_health_radar",
    # Per-file risk (powers VS Code gutter)
    "get_file_risk",
})

# full = everything (no filter applied)

_PROFILE_TIERS: dict[str, frozenset[str] | None] = {
    "core": _TOOL_TIER_CORE,
    "standard": _TOOL_TIER_STANDARD,
    "full": None,  # None = no filtering
}

# Tools that survive tier filtering (always visible in core/standard tiers).
# announce_model is the exception outside the counter surface: it is left
# out while adaptive_tiering is off (see _build_tools_list).
# jcodemunch_guide is included so a one-line CLAUDE.md keeps working at any tier.
_ALWAYS_PRESENT_TOOLS: frozenset[str] = frozenset({"set_tool_tier", "announce_model", "jcodemunch_guide"})

# Subset of _ALWAYS_PRESENT_TOOLS that ALSO survives disabled_tools. These are
# runtime tier controls — disabling them would lock the user out of switching
# tiers in-session. jcodemunch_guide is intentionally NOT in this set (issue
# #298): it's a documentation snippet, not a control surface, so users who
# explicitly list it in disabled_tools should be honored.
_UNDISABLEABLE_TOOLS: frozenset[str] = frozenset({"set_tool_tier", "announce_model"})

# --- The Counter: adaptive tool surface (front door) ----------------------- #
# order/menu/route collapse the whole tool surface to a 3-tool front door without
# removing any capability. See docs/prd-adaptive-tool-surface.md + counter.py.
from . import counter as _counter

_COUNTER_FRONT_DOOR: frozenset[str] = _counter.FRONT_DOOR

# Unfiltered tool catalog, captured by _build_tools_list before tier/surface
# filtering. Single source of truth for menu() and order()'s action allowlist,
# so the front door can surface/dispatch any action regardless of resident tier.
_RAW_CATALOG: "Optional[list]" = None


# One authority for surface resolution: counter.resolve_tool_surface (pure,
# also readable from the out-of-process hooks without paying this module's
# import). v1.108.260 made the reported value agree with what is served.
VALID_TOOL_SURFACES = _counter.VALID_TOOL_SURFACES
_UNRECOGNIZED_SURFACES_LOGGED: set = set()


def _surface_resolution() -> tuple:
    """(effective, requested, recognized) for the active tool surface.

    v1.108.260 (#424 follow-up). `JCODEMUNCH_TOOL_SURFACE=countr` used to report
    itself back verbatim while silently serving the full 91-tool surface, because
    only "counter" is ever special-cased. Someone debugging "why didn't my token
    cost drop" then read a receipt that CONFIRMED their typo.

    ⚠ Fifth occurrence of the diagnostic-disagrees-with-the-runtime class (see
    .250 and .255). The reported value must be what is actually in force.

    ⚠ Resolving to "full" is not enough on its own: silently normalising hides
    the typo in the other direction. The requested value is carried alongside so
    the receipt can say the setting was REJECTED, not merely that something else
    is active.
    """
    effective, requested, recognized = _counter.resolve_tool_surface(
        os.environ.get("JCODEMUNCH_TOOL_SURFACE"),
        config_module.get("tool_surface", "full"),
    )
    if recognized:
        return effective, requested, recognized

    if requested not in _UNRECOGNIZED_SURFACES_LOGGED:
        _UNRECOGNIZED_SURFACES_LOGGED.add(requested)
        logger.warning(
            "Unrecognized tool_surface %r; using 'full'. Valid values: %s. "
            "(Set via JCODEMUNCH_TOOL_SURFACE or the 'tool_surface' config key.)",
            requested, ", ".join(VALID_TOOL_SURFACES),
        )
    return "full", requested, False


def _effective_surface() -> str:
    """Active tool surface. 'counter' collapses list_tools to the front door;
    'full' (the default) preserves existing tiered behavior unchanged.
    Env JCODEMUNCH_TOOL_SURFACE wins over config 'tool_surface'.

    ⚠ Always one of VALID_TOOL_SURFACES. An unrecognized value resolves to
    "full", which is what it has always DONE; see `_surface_resolution` for why
    it used to be reported differently.
    """
    return _surface_resolution()[0]


# --- MCP `instructions` (initialize response) ------------------------------ #
# The one piece of jcodemunch prose that survives TOOL DEFERRAL. When a host has
# more tools than its schema budget allows it sends tool NAMES only and withholds
# the JSONSchemas until a ToolSearch-style lookup fetches them. We ship 91 tools
# on the default surface, so in a deferred session every description we budget
# and smell-test (`test_description_smells.py`, the 4,000-token core_compact
# ceiling) is invisible at exactly the moment steering matters most.
#
# The MCP spec delivers `instructions` on a separate track from the tool list, so
# it arrives whole even then. Two jobs, in this order:
#   1. Defuse the deferral tax. ONE lookup loads the whole working set for the
#      session, so the cost is a single round trip and not two calls per use.
#   2. Say what each tool is FOR as a decision rule, not a feature summary. In a
#      plain MCP client with no hooks and no skill listing, this string plus the
#      tool descriptions are the entire steering budget we get.
#
# ⚠ Budget: under _MCP_INSTRUCTIONS_MAX_CHARS. Nothing proves a longer one
# survives un-truncated, and observed sibling servers sit at 660-984.
# ⚠ Every tool named here must be a real dispatchable name on the surface it is
# named for; `tests/test_mcp_instructions.py` binds the prose to the catalog so
# this cannot rot into advertising a tool we do not serve.

_MCP_INSTRUCTIONS_MAX_CHARS = 1000

# Default host prefix for MCP tool names. The real prefix comes from whatever key
# the user wrote in their MCP config, so this is the common case, not a promise.
_MCP_TOOL_PREFIX = "mcp__jcodemunch__"

# Named in the order an agent should reach for them, most-used first.
_INSTRUCTION_TOOLS_FULL: tuple = (
    ("resolve_repo", "is it indexed? Once, before the first index call."),
    ("get_ranked_context", '"how does X work" in one budgeted call.'),
    ("search_symbols", "a symbol by name."),
    ("get_file_outline", "a file's shape without reading it."),
    ("get_symbol_source", "one id, or an array to batch."),
    ("find_references", "who imports a name."),
)

# A row's second tool and the clause naming it, said only while that tool is
# published. `core` serves neither `check_references` nor `get_call_hierarchy`,
# so a fixed row sent a deferred session to look up a name the lookup cannot
# find; and where the call graph IS published, nothing here named it, so a
# "who calls X" question went to Grep with the tool loaded and unused.
_INSTRUCTION_CLAUSES: dict = {
    "search_symbols": (("search_text", "; search_text for strings and config"),),
    "find_references": (
        ("check_references", "; check_references: where it's used"),
        ("get_call_hierarchy", "; get_call_hierarchy: who calls it"),
    ),
}


def _instruction_rows(surface: str, published: "Optional[set]" = None) -> list:
    """The (name, why) rows the instructions name on `surface`.

    On `full`, a row or clause is kept only for a tool `_build_tools_list`
    publishes (or `published`, when given), so the string never names a tool the
    session cannot load. `counter` publishes its three verbs always.

    ⚠ The `counter` return comes BEFORE `_build_tools_list` is called, and it
    must stay first: `_build_tools_list` -> `_apply_always_load` ->
    `_instruction_tool_names("counter")` lands here, so a counter branch that
    read the published list would recurse without end.
    """
    if surface == "counter":
        return list(_INSTRUCTION_TOOLS_COUNTER)
    if published is None:
        published = {t.name for t in _build_tools_list(surface_override=surface)}
    rows = []
    for name, why in _INSTRUCTION_TOOLS_FULL:
        if name not in published:
            continue
        clauses = _INSTRUCTION_CLAUSES.get(name)
        if clauses:
            why = why.rstrip(".") + "".join(c for tool, c in clauses if tool in published) + "."
        rows.append((name, why))
    return rows

_INSTRUCTION_TOOLS_COUNTER: tuple = (
    ("route", "start here: the task in plain words, back an action to run."),
    ("menu", "search the catalog when you know roughly what you want."),
    ("order", "dispatch any action by name: order(action, args). Read-only by default."),
)


def _instruction_tool_names(surface: str, published: "Optional[set]" = None) -> list:
    """Tool names named in the instructions for `surface`, in reach-for order."""
    return [name for name, _ in _instruction_rows(surface, published)]


def _tool_search_query(
    surface: str, prefix: str = _MCP_TOOL_PREFIX, published: "Optional[set]" = None
) -> str:
    """The `select:` argument that loads every named tool in one lookup."""
    names = _instruction_tool_names(surface, published)
    return "select:" + ",".join(prefix + n for n in names)


def _indexed_here(timeout: float = 1.5, looked=None) -> "Optional[int]":
    """File count of the index covering the working directory, or None.

    Used for the stdio transport only, where the working directory is the
    user's project. None means "could not establish": not indexed, no usable
    count, an index built from a different working tree, an error, or a lookup
    slower than `timeout` (resolve_repo has a documented hang, #303, and
    startup must not wait on it). The lookup runs on a daemon thread so a stuck
    one cannot hold the process open.

    ⚠ The index must have been built FROM this directory or one containing it:
    resolve_repo can answer `indexed: true` for a separate checkout of the same
    project (it flags that `working_tree_mismatch`), and claiming "this repo is
    indexed" there would point the agent at the other tree. So the answer
    counts only when its `source_root` contains the working directory; a
    missing `source_root` is unknown, not a match.
    `looked` is a `_startup_lookup()` result already in hand; without it this
    makes the lookup itself.
    """
    cwd, r = looked if looked is not None else _startup_lookup(timeout)
    if cwd is None or not isinstance(r, dict) or r.get("indexed") is not True or r.get("working_tree_mismatch"):
        return None
    root = r.get("source_root")
    if not root:
        return None
    try:
        root_path = Path(root).expanduser().resolve()
        if cwd != root_path and not cwd.is_relative_to(root_path):
            return None
    except (OSError, ValueError):
        return None
    n = r.get("file_count")
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        return None
    return n


def _separate_copy_here(looked) -> bool:
    """True when the working directory is a separate copy of a repo indexed from
    another folder (`resolve_repo`'s `working_tree_mismatch`, read through
    `separate_copy`). Logs the folder the index reads at WARNING, because the
    instructions line it unlocks names no path (a path has no length bound and
    the instructions do)."""
    try:
        from .tools.resolve_repo import separate_copy, separate_copy_sentence

        found = separate_copy(looked[1]) if looked else None
        if found is None:
            return False
        logger.warning("%s", separate_copy_sentence(*found))
        return True
    except Exception:  # startup must never fail on a note
        logger.debug("separate-copy startup check failed", exc_info=True)
        return False


def _startup_lookup(timeout: float = 1.5):
    """`(cwd, resolve_repo(cwd))` for the startup checks, or `(None, None)`.

    The answer is None when the lookup failed or ran past `timeout`; it runs
    on a daemon thread so a stuck one cannot hold the process open.
    """
    import threading

    box: dict = {}
    try:
        cwd = Path.cwd().resolve()
    except OSError:  # e.g. the working directory was deleted
        logger.debug("startup index lookup: no usable working directory", exc_info=True)
        return None, None

    def _look() -> None:
        try:
            from .tools.resolve_repo import resolve_repo

            box["r"] = resolve_repo(str(cwd))
        except Exception:
            logger.debug("startup index lookup failed", exc_info=True)

    t = threading.Thread(target=_look, name="jcm-startup-index-lookup", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        logger.debug("startup index lookup exceeded %.1fs; not claiming an index", timeout)
        return cwd, None
    return cwd, box.get("r")


def _mcp_instructions(
    surface: "Optional[str]" = None,
    prefix: str = _MCP_TOOL_PREFIX,
    indexed_files: "Optional[int]" = None,
    separate_copy: bool = False,
    published: "Optional[set]" = None,
) -> str:
    """The `instructions` string for the initialize response, surface-aware.

    `published` is the set of tool names the session is served; None asks
    `_build_tools_list`. A tool that is not published is not named.

    `indexed_files` is the working directory's index size when the caller has
    established it (`_indexed_here`); the opening then says the repo IS indexed
    and how big it is. None keeps the "can be indexed" wording.

    `separate_copy` (`_separate_copy_here`) says the working directory is a
    copy of a repo indexed from another folder. On `counter` the opening says
    so and gives the call that indexes this folder; `full` is at its budget,
    so it keeps its text and the server log carries the sentence.
    """
    surface = surface or _effective_surface()
    if surface != "counter" and published is None:
        published = {t.name for t in _build_tools_list(surface_override=surface)}
    rows = _instruction_rows(surface, published)
    # (2026-10-14, owner's ruling) The opening said "Prefer it/them over
    # Read/Grep/Glob/Bash" and the first row "Call it first", after the policy
    # (1.108.357) had stopped saying either: on a small repository that steering
    # costs turns, and agents quoted this string as their reason. It now says
    # what the policy says, so the two cannot point opposite ways.
    if indexed_files is not None:
        unit = "file" if indexed_files == 1 else "files"
        subject = f"This repo is indexed by jcodemunch ({indexed_files:,} {unit})"
    else:
        subject = "This repo can be indexed by jcodemunch"
    if separate_copy and indexed_files is None and surface == "counter":
        subject = (
            "Repo indexed elsewhere; index this copy with "
            'order("index_folder", {"path":".","identity_mode":"local"}, allow_state_change=true)'
        )
    if surface == "counter":
        opening = f"{subject}. Its whole tool catalog sits behind a 3-verb front door: route, menu and order."
    else:
        opening = f"{subject}: every symbol, its file:line span and who references what."
    routes = (
        "Use it for who uses a symbol, what a change breaks, call graphs, a large "
        "repo or an open question. On a small repository, a known name or a file "
        "you are editing, built-in Grep and Read are often as cheap."
    )
    lines = [opening, routes]
    if surface == "counter":
        # A bug report usually names its code, and the line above already says
        # Grep finds a known name. This one says what the index adds after that.
        # Each route() phrasing is checked against the intent rules by
        # tests/test_instructions_named_code.py. `full`'s text is at its budget.
        lines.append(
            'When an issue names the code, Grep finds it. Before you edit, '
            'route("who calls <name>") or route("what breaks if I change <name>") '
            "names the action that lists its callers or what the edit reaches."
        )
    # The ToolSearch line is for Claude Code alone, so it follows the tool
    # bullets: a client may keep only the first 512 characters, and those
    # should say what the server is for and which tools to start with
    # (tests/test_instructions_first_512.py).
    lines.append("")
    lines += ["- %s: %s" % (name, why) for name, why in rows]
    # With every row tool unpublished (`disabled_tools`, a custom bundle) the
    # lookup would read `select:` and load nothing, so the line is left out.
    if rows:
        lines += [
            "",
            "**Tools deferred? Load all in ONE lookup:** ToolSearch "
            '"%s".' % _tool_search_query(surface, prefix, published),
        ]
    return "\n".join(lines)


def _initialization_options(indexed_files: "Optional[int]" = None, separate_copy: bool = False):
    """`create_initialization_options()` carrying our `instructions` string.

    `indexed_files` and `separate_copy` are passed by the stdio transport only
    (see `_indexed_here` and `_separate_copy_here`).

    ⚠ Built per run() rather than passed to `Server(...)` at import: the surface
    is resolved from env + config, and neither is settled when this module is
    imported.
    """
    opts = server.create_initialization_options()
    if "instructions" not in type(opts).model_fields:
        # An mcp SDK without the field. The declared floor (>=1.30.0) has it;
        # this guard stays for an SDK installed past the declared range.
        # Nothing to say, and nowhere to say it.
        logger.debug("InitializationOptions has no `instructions` field; skipping")
        return opts
    return opts.model_copy(
        update={"instructions": _mcp_instructions(indexed_files=indexed_files, separate_copy=separate_copy)}
    )


def _counter_front_door_tools() -> list:
    """Tool definitions for order / menu / route."""
    return [
        Tool(
            name="order",
            description=(
                "Dispatch any jcodemunch action by name: order(action, args). The "
                "single-verb front door to the full tool catalog. Read-only by "
                "default — actions that change index/session state require "
                "allow_state_change=true, and execution/file-write verbs are refused. "
                "For exploration questions ('how does X work'), "
                "order('get_ranked_context', {repo, query, token_budget}) answers in "
                "ONE call — prefer it over chained search/outline/source hops; add "
                "compress=true to fit more symbols in the same budget. "
                "Call 'menu' to discover actions, or 'route' to pick one from a task."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "Name of the catalog action to run (e.g. 'search_symbols')."},
                    "args": {"type": "object", "description": "Arguments for that action, exactly as you'd pass them directly.", "default": {}},
                    "allow_state_change": {"type": "boolean", "description": "Opt in to dispatching an index/session state-changing action (e.g. index_repo).", "default": False},
                },
                "required": ["action"],
            },
        ),
        Tool(
            name="menu",
            description=(
                "Discover catalog actions without keeping the full tool catalog "
                "resident: menu(query?). Returns compact rows (action, summary, "
                "required args, state_changing). With no query, lists the catalog. "
                "Pair with 'order' to dispatch the chosen action."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional. Keywords describing what you want to do; ranks matching actions."},
                    "limit": {"type": "integer", "description": "Max actions to return.", "default": 25},
                },
            },
        ),
        Tool(
            name="route",
            description=(
                "Map a natural-language task to the best catalog action(s): "
                "route(task, repo?, execute?). Returns ranked recommendations with "
                "ready-to-run argument templates. With execute=true, dispatches the "
                "top recommendation and returns its result in the same call, "
                "collapsing discover-then-call into one round-trip. Recommends "
                "assemble_task_context / plan_turn for context-gathering intents."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "What you're trying to do, in plain language."},
                    "repo": {"type": "string", "description": "Repository identifier (required to execute repo-scoped actions)."},
                    "execute": {"type": "boolean", "description": "If true, dispatch the top recommended action and return its result.", "default": False},
                    "model": {"type": "string", "description": "Optional active model id; piggybacks tier-switch like plan_turn(model=...)."},
                },
                "required": ["task"],
            },
        ),
    ]


def _raw_catalog_tools() -> list:
    """Return the unfiltered catalog, building it once on demand."""
    global _RAW_CATALOG
    if _RAW_CATALOG is None:
        _build_tools_list()  # populates _RAW_CATALOG as a side effect
    return _RAW_CATALOG or []


# Declared on the REGISTERED evidence producers only (#377 phase 2), so that
# passing it to a tool that cannot mint is surfaced as an ignored argument rather
# than silently accepted — the v1.108.175 contract doing its job. Kept as one
# string so the four producers cannot drift into describing it differently.
_RECEIPT_ARG_DESCRIPTION = (
    "Opt in to an immutable evidence receipt (jcodemunch.evidence/v1). Response "
    "carries only the id in _meta.receipts; read the body from munch://evidence/<id>. "
    "Binds the exact subject (symbol id, line range, content hash) and the snapshot "
    "it was measured against, so a handoff citing it attests what was retrieved "
    "rather than the whole file. Default false = unchanged response."
)

_DECLARED_ARG_KEYS: "Optional[dict]" = None


def _declared_arg_keys(name: str):
    """Declared inputSchema property names for a tool, or None if unknown.

    Built from the same catalog `list_tools` publishes, snapshotted BEFORE the
    compact-schemas strip, so the contract can never drift from what the tool
    actually accepts. None (not an empty set) when the tool or its schema is
    missing: an absent declaration is not evidence that a caller's key is wrong.
    """
    if _DECLARED_ARG_KEYS is None:
        _build_tools_list()  # populates the snapshot as a side effect
    return (_DECLARED_ARG_KEYS or {}).get(name)


def _catalog_rows() -> "list[dict]":
    """Menu-shaped rows for every real action (front door excluded)."""
    rows = []
    for t in _raw_catalog_tools():
        if t.name in _COUNTER_FRONT_DOOR:
            continue
        row = _counter.catalog_entry(t.name, t.description or "", t.inputSchema or {})
        row["_description"] = t.description or ""
        rows.append(row)
    return rows


def _catalog_names() -> set:
    return {t.name for t in _raw_catalog_tools() if t.name not in _COUNTER_FRONT_DOOR}


def _schema_weight(tool) -> int:
    """Schema token weight of ONE tool, estimator bytes/4.

    ⚠ The single producer of this number. It was a closure inside
    `_tool_surface_stats` until the tier-switch pricing needed the same scale;
    a second copy that agreed digit for digit is what makes a later divergence
    invisible (the `analyze_perf._percentile` lesson).
    """
    import json as _json

    payload = _json.dumps(
        {
            "name": tool.name,
            "description": tool.description or "",
            "inputSchema": tool.inputSchema or {},
        },
        separators=(",", ":"),
        default=str,
    )
    return max(1, len(payload.encode("utf-8")) // 4)


def _schema_tokens_for_profile(profile: str) -> int:
    """Schema token weight a profile WOULD publish, without switching to it.

    ⚠⚠ Routes through `_build_tools_list`, never a local filter. The first
    draft filtered the raw catalog by the tier bundle and was wrong by three
    tools in every tier: it kept the hidden front door, dropped the
    force-included tier controls, and ignored `disabled_tools`. It priced a
    surface no client receives. Measuring by actually switching would instead
    mutate session state to answer a question about whether to mutate it.
    """
    return sum(_schema_weight(t) for t in _build_tools_list(profile_override=profile))


_SURFACE_OFFER_STATE_FILE = "surface_offer_state.json"


def _surface_offer_state_path() -> "Path":
    """Where the one-time announcement latch lives.

    ⚠⚠ The latch is HERE and not in `surface_offer.py`, which must never write
    anything -- its no-write property is asserted over its AST. It also is NOT
    the user's config: a server start must not touch `config.jsonc` (Practice 8),
    and `surface_offer_seen` stays the user's key to set, never ours.
    """
    from pathlib import Path

    base = os.environ.get("CODE_INDEX_PATH") or str(Path.home() / ".code-index")
    return Path(base) / _SURFACE_OFFER_STATE_FILE


def _announce_surface_offer(transport: str = "unknown") -> bool:
    """Log the surface offer once per install. Returns whether it announced.

    ⚠ Fail-safe in every direction: an unwritable storage dir, an unreadable
    latch or any pricing failure SKIPS the notice. Nothing about a server start
    may depend on an advisory line.

    ⚠⚠ **Silent when there is nothing to offer**, which is the whole difference
    between a notice and a nag: already on the target surface, delta
    non-positive, or `surface_offer_seen` set. The latch is written only when a
    line was actually emitted, so a run that had nothing to say does not consume
    the one announcement.
    """
    import json as _json
    from datetime import datetime, timezone

    try:
        path = _surface_offer_state_path()
        if path.is_file():
            return False
        stats = _tool_surface_stats()
        offer = stats.get("surface_offer")
        if not offer:
            return False
        from .surface_offer import render_offer_log_line

        logger.warning("%s", render_offer_log_line(offer))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(
                _json.dumps(
                    {
                        "announced_at": datetime.now(timezone.utc).isoformat(),
                        "surface": offer.get("current_surface"),
                        "version": __version__,
                        # ⚠ WHO said it. A once-per-install notice with no
                        # attribution cannot answer "did a human ever see
                        # this?" -- a background server whose stderr nobody
                        # reads delivers it technically and not practically.
                        "pid": os.getpid(),
                        "transport": transport,
                    }
                ),
                encoding="utf-8",
            )
            tmp.replace(path)
        except OSError:
            # ⚠ An unwritable latch means the notice may repeat on the next
            # start. That is the correct direction to fail: repeating an
            # advisory line is recoverable, suppressing it forever is not.
            logger.debug("surface offer latch not written", exc_info=True)
        return True
    except Exception:
        logger.debug("surface offer announcement skipped", exc_info=True)
        return False


_SURFACE_NOTICE_STATE_FILE = "surface_notice_state.json"
# The one tool whose answer carries the notice: the call the policy and the
# start-up instructions put first, and one with no compact encoder of its own.
_SURFACE_NOTICE_TOOL = "resolve_repo"


def _surface_notice_state_path() -> "Path":
    """The once-per-install marker for the in-answer notice (see `_surface_offer_state_path`)."""
    from .surface_offer import notice_marker_path

    return notice_marker_path(_SURFACE_NOTICE_STATE_FILE)


def _surface_notice_for(name: str, result: object) -> "dict | None":
    """The surface offer for the agent to relay, or None. Said once per install.

    ⚠⚠ `_announce_surface_offer` logs the same offer at server start, and a
    user inside an MCP client never sees the log: the offer was delivered and
    read by nobody. This puts it in the answer of the first successful
    `resolve_repo` call the install makes.

    ⚠ Its own marker, not the log line's: every install that has started a
    server already holds that one, and those are the installs this is for.

    ⚠ A process prices the offer at most once (`_build_tools_list` twice), and
    only on an answer that can carry it: another tool or an error answer
    first does not use it up.

    ⚠ Known limits, each in the repeat-or-skip direction and none silent in the
    log: two servers answering their first call at the same moment both say
    it; and a `response_max_bytes` set below the size of this one answer
    refuses the answer after the marker is written (review, 2026-10-13).

    ⚠ Fail-safe: a pricing failure says nothing. An unwritable marker still
    says it, once in this process, and again next session; repeating an
    advisory is recoverable and suppressing it for good is not.
    """
    if name != _SURFACE_NOTICE_TOOL or not isinstance(result, dict) or "error" in result:
        return None
    from .surface_offer import NOTICE_STATE

    if NOTICE_STATE["checked"]:
        return None
    NOTICE_STATE["checked"] = True
    import json as _json
    from datetime import datetime, timezone

    try:
        path = _surface_notice_state_path()
        if path.is_file():
            return None
        offer = _tool_surface_stats().get("surface_offer")
        if not offer:
            return None
        from .surface_offer import SURFACE_ENV_VAR, render_offer_notice

        notice = render_offer_notice(
            offer, surface_from_env=bool((os.environ.get(SURFACE_ENV_VAR) or "").strip())
        )
    except Exception:
        logger.debug("surface notice skipped", exc_info=True)
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            _json.dumps(
                {
                    "shown_at": datetime.now(timezone.utc).isoformat(),
                    "tool": name,
                    "surface": offer.get("current_surface"),
                    "version": __version__,
                }
            ),
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError:
        logger.debug("surface notice marker not written", exc_info=True)
    return notice


def _tool_surface_stats(top_n: int = 15) -> dict:
    """Schema token weight of the currently visible tool surface vs the raw catalog.

    Estimator matches the meter's scale (bytes/4) over the same serialization
    the schema-budget baseline uses ({name, description, inputSchema}, compact
    separators). Advisory receipt only — never blocks, nothing persisted.

    ⚠⚠ Every token figure here carries `schema_tokens_basis`. A bare
    "tokens avoided" count has no time basis and a reader supplies the wrong
    one — PER REQUEST — which is the framing `benchmarks/codex_surface/`
    forbids in our own words after measuring 86% of baseline input cached.
    The counts are payload size; they are not per-request savings.
    """
    from .tier_switch_cost import SCHEMA_TOKENS_BASIS, SCHEMA_TOKENS_BASIS_NOTE

    visible = {t.name: _schema_weight(t) for t in _build_tools_list()}
    catalog = {t.name: _schema_weight(t) for t in _raw_catalog_tools()}
    visible_total = sum(visible.values())
    catalog_total = sum(catalog.values())
    heaviest = dict(sorted(visible.items(), key=lambda kv: -kv[1])[:top_n])
    _surface, _requested, _recognized = _surface_resolution()
    out = {
        "surface": _surface,
        "profile": _effective_profile(),
        "visible_tools": len(visible),
        "catalog_tools": len(catalog),
        "schema_tokens_visible": visible_total,
        "schema_tokens_catalog": catalog_total,
        "schema_tokens_avoided": max(0, catalog_total - visible_total),
        "schema_tokens_basis": SCHEMA_TOKENS_BASIS,
        "schema_tokens_basis_note": SCHEMA_TOKENS_BASIS_NOTE,
        "heaviest_tools": heaviest,
        "estimator": "bytes/4",
    }
    # Omit-when-clean: a correct setting pays nothing. An unrecognized one is
    # named, because resolving to "full" without saying so hides the typo in the
    # other direction.
    if not _recognized:
        out["surface_requested"] = _requested
        out["surface_unrecognized"] = True
        out["surface_note"] = (
            f"tool_surface {_requested!r} is not recognized and was ignored; "
            f"'full' is in force. Valid values: {', '.join(VALID_TOOL_SURFACES)}."
        )
    offer = _surface_offer(
        current_surface=_surface,
        current_tools=len(visible),
        current_schema_tokens=visible_total,
        catalog_tools=len(catalog),
    )
    if offer is not None:
        out["surface_offer"] = offer
    return out


def _surface_offer(
    *,
    current_surface: str,
    current_tools: int,
    current_schema_tokens: int,
    catalog_tools: int,
) -> "dict | None":
    """Price the move to today's default surface, or return None.

    ⚠⚠ The cheap gates run FIRST and the second tool-list build runs only if
    they pass. `_build_tools_list` constructs the whole catalog, and this is
    reached from `get_session_stats` -- paying that to compute an offer we are
    about to discard is a cost with no reader.

    ⚠ Best-effort by construction: a status command must never fail because an
    advisory row could not be computed.
    """
    from .surface_offer import CURRENT_DEFAULT_SURFACE, build_offer

    try:
        if (current_surface or "").strip().lower() == CURRENT_DEFAULT_SURFACE:
            return None
        if config_module.get("surface_offer_seen", False):
            return None
        offer_tools = _build_tools_list(surface_override=CURRENT_DEFAULT_SURFACE)
        return build_offer(
            current_surface=current_surface,
            current_tools=current_tools,
            current_schema_tokens=current_schema_tokens,
            offer_tools=len(offer_tools),
            offer_schema_tokens=sum(_schema_weight(t) for t in offer_tools),
            catalog_tools=catalog_tools,
            seen=False,
        )
    except Exception:
        logger.debug("surface offer computation failed", exc_info=True)
        return None


# --- Runtime session tier state -------------------------------------------- #
import contextvars
import hashlib
import threading
import uuid
import weakref
from typing import Hashable

# Tier overrides are keyed by MCP session identity so concurrent HTTP clients
# don't clobber each other. Stdio and tests have no active session; they land
# on the "__default__" sentinel, preserving pre-v1.61 single-session semantics.
#
# Earlier versions used an LRU-capped OrderedDict keyed by id(session). That
# had two bugs (audit findings F2 + F3):
#   F2: id() is reused after GC, so a freed session's tier could be inherited
#       by a freshly-allocated replacement at the same address.
#   F3: LRU eviction silently reset a live session's tier to config default.
# Both are fixed by keying on a per-session UUID tracked in a WeakKeyDict;
# entries disappear exactly when the session object is collected, and there
# is no cap to evict from.
_SESSION_TIER_DEFAULT_KEY: Hashable = "__default__"
_session_tier_overrides: dict[Hashable, str] = {}
_session_tier_lock = threading.Lock()

# Auth-principal fallback for stateless HTTP (MCP spec 2026-07-28 removes
# protocol sessions). Set ONLY by the streamable-http handler at session
# creation, before the session task is spawned — asyncio.create_task copies the
# request's context, so every handler in that session sees the value. Never set
# for SSE: concurrent SSE clients share the single JCODEMUNCH_HTTP_TOKEN, and
# keying them by principal would merge their per-session state.
_HTTP_PRINCIPAL: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "jcodemunch_http_principal", default=None
)

# (#1491) The streamable-http transport's own session id, set by the handler
# beside the principal and read from the transport, so it is None exactly when
# the transport issues no id (stateless). The MCP library's `ServerSession` has
# no `session_id` (1.30.0), so without this every client sending the same
# Authorization header, i.e. every client of a single-token server, keyed to one
# principal and shared one tier.
_HTTP_TRANSPORT_SESSION: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "jcodemunch_http_transport_session", default=None
)


def _principal_from_authorization(auth_header: Optional[str]) -> Optional[str]:
    """Derive a stable, non-reversible state key from an Authorization header.

    Never stores or logs the raw credential. None when no header was sent.
    """
    if not auth_header:
        return None
    digest = hashlib.sha256(auth_header.encode("utf-8", "surrogatepass")).hexdigest()
    return f"principal-{digest[:16]}"


_no_principal_logged = False


def _note_no_principal_session() -> None:
    # Demand signal for a session-handle contract under stateless MCP; once per
    # process so a chatty client can't spam the log.
    global _no_principal_logged
    if _no_principal_logged:
        return
    _no_principal_logged = True
    logger.info(
        "HTTP session created with no Authorization header; once MCP transports "
        "go stateless, per-session state (tool tiers, budgets, session stats) "
        "will not persist for unauthenticated callers."
    )

# Maps a live session object → a stable uuid used as the dict key above.
# WeakKeyDictionary drops entries automatically when the session is freed,
# and the matching override entry is purged lazily via the finalizer below.
_session_uuid: "weakref.WeakKeyDictionary[Any, str]" = weakref.WeakKeyDictionary()


def _session_key() -> Hashable:
    """Return a stable hashable key for the active MCP session.

    Priority:
      1. `session.session_id` if the MCP library exposes one. It does not in
         1.30.0, so this branch is kept for a library that adds it.
      2. The streamable-http transport's session id, captured by the handler
         (#1491). Two clients sending the same Authorization header are two
         sessions, and a reconnect is a new session with the default tier.
         The handler drops the session's override when the session ends.
      3. The hashed auth principal captured by the streamable-http handler —
         fires only when the transport issues no session id (stateless MCP,
         spec 2026-07-28), so authed callers keep durable state there.
      4. A per-process UUID tracked in a WeakKeyDictionary keyed by the
         session object. Survives for the lifetime of the session and
         disappears with it — no id() reuse after GC (F2), no LRU eviction
         required (F3).
      5. The default sentinel when there is no active session (stdio/tests).
    """
    session = _get_mcp_session()
    sid = getattr(session, "session_id", None) if session is not None else None
    if isinstance(sid, str) and sid:
        return sid
    transport_sid = _HTTP_TRANSPORT_SESSION.get()
    if transport_sid:
        return transport_sid
    principal = _HTTP_PRINCIPAL.get()
    if principal is not None:
        return principal
    if session is None:
        return _SESSION_TIER_DEFAULT_KEY
    try:
        existing = _session_uuid.get(session)
        if existing is not None:
            return existing
        new_uuid = uuid.uuid4().hex
        _session_uuid[session] = new_uuid
        # When the session is GC'd, remove its override entry too so the
        # dict doesn't grow unbounded with stale keys.
        weakref.finalize(session, _drop_override, new_uuid)
        return new_uuid
    except TypeError:
        # Session object isn't weakref-able — fall back to id(). Known to
        # be risky after GC but there's no safer hashable available here.
        return id(session)


def _drop_override(key: Hashable) -> None:
    with _session_tier_lock:
        _session_tier_overrides.pop(key, None)


def _forget_http_session(sid: str) -> None:
    """Drop what a streamable-http session kept under its transport id (#1491).

    A session keyed by its transport id has no weakref finalizer to clean up
    after it, so the handler calls this when the session ends; without it every
    session that set a tier would leave an entry for the life of the process.
    """
    _drop_override(sid)


def _set_session_tier(tier: str | None) -> None:
    """Atomically set (or clear, when tier is None) the active session's override."""
    key = _session_key()
    with _session_tier_lock:
        if tier is None:
            _session_tier_overrides.pop(key, None)
            return
        _session_tier_overrides[key] = tier


def _reset_session_tiers() -> None:
    """Clear every session's tier override. Test helper."""
    with _session_tier_lock:
        _session_tier_overrides.clear()
    _session_uuid.clear()


def _effective_profile() -> str:
    """Return the active tier, preferring the session override over config."""
    key = _session_key()
    with _session_tier_lock:
        override = _session_tier_overrides.get(key)
    if override is not None:
        return override
    return config_module.get("tool_profile", "full") or "full"


def _resolve_tier_bundle(profile: str) -> frozenset[str] | None:
    """Return the set of tool names allowed for the given profile.

    Reads from config['tool_tier_bundles'] first, falls back to baked-in
    _TOOL_TIER_CORE / _TOOL_TIER_STANDARD constants if the config key is
    missing or malformed. 'full' returns None (no filter).
    """
    if profile == "full":
        return None
    bundles = config_module.get("tool_tier_bundles") or {}
    if isinstance(bundles, dict) and isinstance(bundles.get(profile), list):
        return frozenset(bundles[profile])
    # Fallback to constants.
    return _PROFILE_TIERS.get(profile)


def _price_tier_switch(src: str, dst: str) -> dict:
    """Price a src -> dst tier switch against the cache it invalidates.

    ⚠⚠ A mid-session tool-list change is not free and is not merely "fewer
    tokens". `tools` is serialised AHEAD of system and messages, so the switch
    invalidates the schema block AND every turn accumulated behind it, and the
    new block must be cache-WRITTEN before it reads cheaply again. Measured on
    this catalog: `full` -> `standard` drops 6.7% of the payload and needs 174
    requests to repay itself, before any history is counted.

    ⚠ `history_tokens` is deliberately 0 here. The server cannot see the
    client's conversation length, and history only ever RAISES the break-even,
    so pricing without it understates the cost -- the conservative direction.
    Reported as `history_tokens_assumed` so the floor is never read as a total.
    """
    from .tier_switch_cost import classify

    src_tokens = _schema_tokens_for_profile(src)
    dst_tokens = _schema_tokens_for_profile(dst)
    verdict, breakeven = classify(src_tokens, dst_tokens)
    out = {
        "from": src,
        "to": dst,
        "from_schema_tokens": src_tokens,
        "to_schema_tokens": dst_tokens,
        "verdict": verdict,
        "history_tokens_assumed": 0,
    }
    if breakeven is not None:
        out["breakeven_requests"] = round(breakeven, 1)
    return out


async def _emit_tools_list_changed() -> None:
    """Send notifications/tools/list_changed to the client, best-effort.

    No-op if the transport / SDK does not support it.
    """
    session = _get_mcp_session(server)
    if session is None:
        logger.debug("tools/list_changed skipped: no active MCP session")
        return

    send_fn = getattr(session, "send_tool_list_changed", None)
    if send_fn is None:
        logger.warning("tools/list_changed skipped: session has no send_tool_list_changed()")
        return

    try:
        maybe_awaitable = send_fn()
        if asyncio.iscoroutine(maybe_awaitable):
            await maybe_awaitable
    except (RuntimeError, TypeError, AttributeError) as exc:
        logger.warning("tools/list_changed notification failed: %s", exc, exc_info=True)


def _index_or_none(repo: str, storage_path: str | None) -> Any | None:
    """The project's index, or None when it will not load: the tool says why."""
    from .tools._utils import load_repo_index_or_error

    return load_repo_index_or_error(repo, storage_path)[0]


def _get_mcp_session(mcp_server: Server | None = None) -> Any | None:
    """Best-effort session lookup from an MCP server instance.

    Returns None when no request context/session is available.
    """
    srv = mcp_server if mcp_server is not None else globals().get("server")
    if srv is None:
        return None
    try:
        request_context = srv.request_context
    except (LookupError, AttributeError):
        return None
    if request_context is None:
        return None
    return getattr(request_context, "session", None)


def _note_adaptive_tiering_transport(transport: str) -> None:
    """Log an INFO line when adaptive_tiering is active under an HTTP transport.

    As of v1.61, tier overrides are session-keyed, so HTTP transports handle
    concurrent clients safely. The v1.60.1 refuse-to-start guard was removed.
    This hook stays as an observability breadcrumb.
    """
    if not config_module.get("adaptive_tiering", False):
        return
    logger.info(
        "adaptive_tiering active under transport=%s; tier overrides are session-keyed.",
        transport,
    )


def _log_startup_validation_warnings() -> None:
    """Emit WARNING logs for any bundle/disabled_tools overlap at startup."""
    from .tier_resolver import validate_bundle_disabled_overlap
    try:
        cfg = {
            "tool_tier_bundles": config_module.get("tool_tier_bundles") or {},
            "disabled_tools": config_module.get("disabled_tools") or [],
        }
        for msg in validate_bundle_disabled_overlap(cfg):
            logger.warning(msg)
    except Exception as exc:  # noqa: BLE001
        logger.debug("startup validation failed: %s", exc, exc_info=True)


async def _apply_model_announcement(model: str) -> dict:
    """Resolve model → tier, switch if changed, emit list_changed if changed.

    Gated by the adaptive_tiering config flag. When the flag is false
    (the default), this is a no-op: returns the current tier without
    switching. set_tool_tier is not affected by this flag because it is
    an explicit user invocation.
    """
    from .tier_resolver import resolve_model_to_tier
    adaptive = bool(config_module.get("adaptive_tiering", False))
    if not adaptive:
        return {
            "ok": True,
            "tier": _effective_profile(),
            "changed": False,
            "adaptive_tiering": False,
            "_meta": {
                "hint": (
                    "adaptive_tiering is disabled in config.jsonc — "
                    "model self-report accepted but tier was not "
                    "switched. Set adaptive_tiering: true to enable."
                )
            },
        }

    mp = config_module.get("model_tier_map") or {}
    tier, match_reason = resolve_model_to_tier(model, mp)
    prev = _effective_profile()
    changed = tier != prev
    res = {
        "ok": True,
        "tier": tier,
        "changed": changed,
        "match_reason": match_reason,
        "adaptive_tiering": True,
    }
    if match_reason == "unmatched_fallback":
        res.setdefault("_meta", {})["warning"] = (
            f"model {model!r} did not match any entry in model_tier_map; "
            f"falling back to 'full'. Add a pattern to model_tier_map to "
            f"route this model explicitly."
        )
    if changed:
        price = _price_tier_switch(prev, tier)
        res["switch_cost"] = price
        # ⚠⚠ A narrowing that cannot repay its own cache invalidation is
        # refused, because it advertises a saving and delivers a loss for the
        # whole life of the session. Widening is NEVER refused -- escalating
        # after a capability-gated failure buys a capability, and trading a
        # correct answer for a cheap one is the worse error.
        if price["verdict"] == "does_not_pay":
            res["tier"] = prev
            res["changed"] = False
            res["refused"] = "switch_does_not_pay"
            # ⚠⚠ BODY, not `_meta`: `meta_fields` defaults to `[]` and the
            # dispatcher strips `_meta` on a default install.
            res["reason"] = (
                f"model {model!r} maps to {tier!r}, but switching {prev!r} -> "
                f"{tier!r} mid-session invalidates the cached tool block and "
                f"needs {price['breakeven_requests']:,.0f} further requests to "
                f"repay itself. Tier left at {prev!r}. Set tool_profile="
                f"{tier!r} at startup instead, where there is no switch to pay "
                f"for."
            )
            return res
        _set_session_tier(tier)
        await _emit_tools_list_changed()
    return res

# Parameters stripped from tool schemas when compact_schemas is enabled.
# These are advanced/rarely-used params that cost tokens every session but
# are used <5% of the time.  The underlying handler still accepts them.
#
# `receipt` (v1.108.183) is stripped from all four evidence producers for the
# same reason and with the same guarantee: the core_compact ceiling is 4000
# tokens and it sits at 3996, so a param declared on four core tools does not
# fit there at any description length. The dispatcher honors it regardless, and
# `_DECLARED_ARG_KEYS` is snapshotted before this strip runs, so a hidden-but-
# honored param is never reported as an ignored argument.
_COMPACT_STRIP_PARAMS: dict[str, set[str]] = {
    "search_symbols": {
        "debug", "fusion", "semantic", "semantic_only", "semantic_weight",
        "fuzzy", "fuzzy_threshold", "max_edit_distance", "sort_by", "fqn",
        "decorator", "token_budget", "receipt",
    },
    # Bounded-source mode is an advanced opt-in; the tool still accepts these
    # params under compact, they're just hidden from the schema to protect the
    # core_compact budget (the body is always callable with them).
    "get_symbol_source": {
        "source_start_line", "source_end_line",
        "max_source_bytes", "max_total_source_bytes", "receipt",
        # v1.108.227: `verify_against` joins them, same rule and same reason.
        # Externally-attested verification is an audit workflow, not a core
        # retrieval path — `verify` alone stays visible, and the tool still
        # honours `verify_against` when passed.
        #
        # ⚠ Measured while adding #402's `git_sha_rev`: core_compact had **4
        # tokens** of headroom, so ANY core-tier description gaining a clause
        # broke the ceiling. Shaving words to fit is the wrong instinct — it
        # makes the next person shave again. Removing an advanced param from
        # the minimal surface is the fix the budget was designed to take.
        "verify_against",
        # `class_body="full"` is the escape hatch from the class outline, the
        # same shape as the bounds above; the handler honours it when passed.
        "class_body",
    },
    # v1.108.231: `degeneracy_cutoff` is an escape hatch for callers who want the
    # pre-.231 volume back, not a core retrieval control. get_dead_code_v2 is a
    # core-tier tool and core_compact sits at 3996 of 4000, so a new property on
    # its schema does not fit there at any description length — the same
    # measurement that moved `verify_against` here for #402. The handler honours
    # it regardless, and `_DECLARED_ARG_KEYS` is snapshotted before this strip
    # runs, so a hidden-but-honoured param is never reported as an ignored arg.
    "get_dead_code_v2": {"degeneracy_cutoff"},
    "get_context_bundle": {"budget_strategy"},
    "get_ranked_context": {"detail_level", "compress", "receipt"},
    "search_text": {"receipt"},
    "get_blast_radius": {"cross_repo", "max_depth"},
    "get_endpoint_impact": {"include_infra"},
    "index_dependency": {"ecosystem", "max_files"},
    "find_importers": {"cross_repo"},
    "get_dependency_graph": {"cross_repo"},
    # v1.108.269 (#429): `max_size` joins them on the same rule. It is an escape
    # hatch for a repo with one oversize file, not a routine indexing control —
    # and the response now NAMES the withheld files in `warnings`, so a caller
    # who needs it is told the param exists at the moment it becomes relevant.
    # Honoured under compact all the same; only the schema property is hidden.
    "index_repo": {"extra_ignore_patterns", "incremental", "max_size"},
    "index_folder": {"extra_ignore_patterns", "incremental", "max_size"},
}

# Params that stay in the compact schema as name and type, with the description
# stripped. `max_source_lines` is the hidden parameter agents reached for when
# compact schemas were measured before the default flipped (2026-11-20). With
# its description core_compact came to 4,027 (capture_schema_baseline.measure()
# with this table emptied), over the 4,000 ceiling; with name and type alone it
# fits. The full schema keeps the description.
# tests/test_compact_schemas_default_on.py pins it.
_COMPACT_STRIP_DESCRIPTIONS: dict[str, set[str]] = {
    "get_symbol_source": {"max_source_lines"},
}

# Params whose enum is demoted to a plain string filter under compact_schemas.
# The `language` enum is the full LANGUAGE_REGISTRY (~76 values) — ~200 tokens
# of mechanical names an agent already knows. Dropping the enum keeps the param
# fully usable as a free-string filter (the tool tolerates any language string)
# while reclaiming the tokens. Keyed by param name so every tool that exposes a
# `language` enum (search_symbols, search_ast, ...) benefits across all tiers.
#
# `kind` joins it for the same reason and with the same safety: the values are
# short mechanical names, and an unknown one is REFUSED server-side against
# VALID_KINDS with the valid list in the error, so demoting the schema enum
# costs a caller nothing it cannot recover at the point of failure.
# ⚠ It is here because the SQL object kinds pushed core_compact to 4002 against
# the <=4000 ceiling. Demoting is the lever that test names; regenerating the
# baseline would have papered over it, which that test says in as many words.
_COMPACT_DEMOTE_ENUM_PARAMS: frozenset[str] = frozenset({"language", "kind"})

# Tools eligible for Agent Selector complexity scoring
_AGENT_SELECTOR_TOOLS = frozenset({
    "get_ranked_context", "get_context_bundle", "search_symbols",
    "search_text", "get_symbol_source", "plan_turn",
    "get_blast_radius", "get_impact_preview", "get_dependency_graph",
})

# Tools excluded from strict freshness mode (don't wait for reindex)
_EXCLUDED_FROM_STRICT = frozenset({
    "list_repos",
    "resolve_repo",
    "get_session_stats",
    "get_session_context",
    "get_session_snapshot",
    "test_summarizer",
    "index_repo",
    "index_folder",
    "index_file",
    "invalidate_cache",
    "analyze_perf",
    "tune_weights",
    "check_embedding_drift",
})


logger = logging.getLogger(__name__)


def _default_use_ai_summaries() -> bool:
    """Return whether AI summarization is enabled, as a bool.

    Collapses the tri-state config value ("auto", True, "true" → True;
    "false", False, "0", "no", "off" → False) into a simple gate.
    Note: _create_summarizer() reads the config directly to resolve
    the "auto" vs. explicit-provider distinction at summarization time.
    """
    raw = config_module.get("use_ai_summaries", "auto")
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in ("false", "0", "no", "off")


_INDEX_TARGET_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+://|git@[^/\\:]+:")


def _index_target_is_local(target: str) -> bool:
    """Is the `index` CLI target a local folder rather than a GitHub repo?

    A directory that exists is local however it is spelled (`proj/`,
    `proj/sub`, `~/proj`, `work/../proj`); the spelling rule alone sent each
    of those to the GitHub indexer (review of #1017). Otherwise local paths
    start with /, ., or a Windows drive letter, or hold no slash at all, and
    everything else (owner/repo, github.com/owner/repo, https://...,
    git@...) is a GitHub target that `parse_github_url` normalises.

    So `owner/repo` and `github.com/owner/repo` name the local directory when
    one of that name exists under the working directory, as `git clone` reads
    an existing path. A target that STARTS with a URL scheme or `git@host:`
    skips the probe and nothing else: on POSIX `https://host/o/r` is also a
    relative path that could exist, and a URL always means the remote. The
    scheme needs two characters, so `C://proj` is a drive path and is probed.
    """
    if not _INDEX_TARGET_URL_RE.match(target):
        try:
            if Path(target).expanduser().is_dir():
                return True
        except (OSError, RuntimeError, ValueError):
            logger.debug("index target %r could not be probed as a path", target, exc_info=True)
    return (
        "/" not in target
        or target.startswith("/")
        or target.startswith(".")
        or (len(target) > 1 and target[1] == ":")
    )


def _warn_capped_index(
    result: object, *, local: bool, cap_key: Optional[str] = None
) -> None:
    """Tell the person at the terminal, on stderr, that the file cap dropped files.

    The result JSON already says so, but a capped index still reports success
    and exits 0, so the flag was easy to miss. Stdout and the exit code stay
    as they are: a capped index works, it just lacks files.
    """
    if not isinstance(result, dict):
        return
    try:
        skipped = int(result.get("files_skipped_cap") or 0)
    except (TypeError, ValueError):
        return
    if skipped <= 0:
        return
    # A local `index` names the key that bound its cap (`cap_key`, from
    # get_cli_folder_cap). cli_max_folder_files has no env var, and raising
    # max_folder_files when it did not bind would only raise the agent's cap.
    from .security import cap_raise_advice

    if not local:
        key = "max_index_files"
    elif cap_key == "cli_max_folder_files":
        key = cap_key
    else:
        key = "max_folder_files"
    raise_it = cap_raise_advice(key)
    print(
        f"jcodemunch-mcp: warning: the index holds {result.get('files_indexed')} of "
        f"{result.get('files_discovered')} files; {skipped} were left out by the "
        f"{key} cap. {raise_it} and index again.",
        file=sys.stderr,
    )


def _load_index_paths_from_arg(paths_from: str) -> tuple[Optional[list], Optional[str]]:
    """Read explicit paths from a file or stdin for `jcodemunch-mcp index --paths-from`.

    Returns ``(paths, None)`` on success or ``(None, error_message)`` on failure.
    Filters out empty lines and ``# …`` comments. An empty list is treated as
    an error so the command doesn't silently fall through to a full-tree index.
    """
    from pathlib import Path as _Path
    try:
        if paths_from == "-":
            raw = sys.stdin.read()
        else:
            raw = _Path(paths_from).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return None, f"Cannot read --paths-from {paths_from!r}: {e}"
    out = [
        ln.strip()
        for ln in raw.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    if not out:
        return None, f"--paths-from {paths_from!r} contained no usable paths"
    return out, None


# ---------------------------------------------------------------------------
# Session state persistence (Feature 10: Session-Aware Routing)
# ---------------------------------------------------------------------------

_session_state_restored = False


def _restore_session_state() -> None:
    """Load and restore session state on server startup.
    
    Called from run_stdio_server / run_sse_server / run_streamable_http_server.
    Restores journal entries and search cache from previous session.
    """
    global _session_state_restored
    if _session_state_restored:
        return
    
    if not config_module.get("session_resume", False):
        return
    
    try:
        from .tools.session_state import get_session_state
        from .tools.session_journal import get_journal
        from .tools.search_symbols import _result_cache, _result_cache_lock
        from .storage import SQLiteIndexStore
        
        state = get_session_state()
        max_age = config_module.get("session_max_age_minutes", 30)
        
        loaded = state.load(max_age_minutes=max_age)
        if not loaded:
            logger.debug("No session state to restore")
            return
        
        # Restore journal
        journal = get_journal()
        count = state.restore_journal(journal, loaded)
        logger.info("Restored %d session journal entries", count)
        
        # Build current_indexes for cache restoration
        storage_path = os.environ.get("CODE_INDEX_PATH", "")
        store = SQLiteIndexStore(base_path=storage_path)
        current_indexes = {}
        try:
            repos = store.list_repos()
            for r in repos:
                # list_repos already returns indexed_at — no need to load full index
                repo_id = r.get("repo", f"{r.get('owner', '')}/{r.get('name', '')}")
                indexed_at = r.get("indexed_at", "")
                if indexed_at:
                    current_indexes[repo_id] = indexed_at
        except Exception:
            pass
        
        # Restore search cache
        with _result_cache_lock:
            count = state.restore_search_cache(_result_cache, loaded, current_indexes)
        logger.info("Restored %d search cache entries", count)
        
        _session_state_restored = True
        
    except Exception as e:
        logger.warning("Failed to restore session state: %s", e)


def _save_session_state() -> None:
    """Save session state on server shutdown.
    
    Registered with atexit for clean shutdown.
    """
    if not config_module.get("session_resume", False):
        return
    
    try:
        from .tools.session_state import get_session_state
        from .tools.session_journal import get_journal
        from .tools.search_symbols import _result_cache, _result_cache_lock
        
        state = get_session_state()
        journal = get_journal()
        max_queries = config_module.get("session_max_queries", 50)
        
        neg_log = journal.get_negative_evidence_log()
        with _result_cache_lock:
            state.save(journal, _result_cache, max_queries=max_queries,
                       negative_evidence_log=neg_log)
        
        logger.info("Saved session state")
        
    except Exception as e:
        logger.warning("Failed to save session state: %s", e)


# Register atexit handler for session state persistence
atexit.register(_save_session_state)


# ---------------------------------------------------------------------------
# Live journal persistence (#334) — feeds the out-of-process PreCompact hook.
#
# The hook (`jcodemunch-mcp hook-sessionstart`) runs in a separate process from
# this server, so it sees a fresh, empty SessionJournal. We persist a compact
# snapshot of the live journal to a small file the hook reads back. Writes are
# throttled (not every tool call) and best-effort. Disable with
# JCODEMUNCH_LIVE_JOURNAL=0. Only a stdio server writes it: an HTTP server's
# journal mixes the calls of all its clients, and the process that started it is
# not one of them.
# ---------------------------------------------------------------------------

_live_journal_lock = threading.Lock()
_live_journal_last_flush = 0.0
_LIVE_JOURNAL_MIN_INTERVAL_S = 2.0
_serves_one_client = False  # set by run_stdio_server


def _live_journal_enabled() -> bool:
    val = os.environ.get("JCODEMUNCH_LIVE_JOURNAL", "").strip().lower()
    return val not in {"0", "false", "no", "off"}


def _maybe_flush_live_journal(journal) -> None:
    """Throttled, best-effort flush of the live journal to disk (#334)."""
    if not _serves_one_client or not _live_journal_enabled():
        return
    global _live_journal_last_flush
    now = time.monotonic()
    with _live_journal_lock:
        if now - _live_journal_last_flush < _LIVE_JOURNAL_MIN_INTERVAL_S:
            return
        _live_journal_last_flush = now
    try:
        from .tools.session_state import save_live_journal
        save_live_journal(journal, base_path=os.environ.get("CODE_INDEX_PATH") or None)
    except Exception:
        logger.debug("live journal flush failed", exc_info=True)


def _cleanup_mermaid_temp_startup() -> None:
    """Clean stale mermaid viewer temp files from previous sessions."""
    if not config_module.get("render_diagram_viewer_enabled", False):
        return
    try:
        from .tools.mermaid_viewer import cleanup_temp_dir
        cleanup_temp_dir()
    except Exception as e:
        logger.debug("Mermaid temp startup cleanup failed: %s", e, exc_info=True)


def _cleanup_mermaid_temp_shutdown() -> None:
    """Clean mermaid viewer temp files only if viewer was used this session."""
    if not config_module.get("render_diagram_viewer_enabled", False):
        return
    try:
        from .tools.mermaid_viewer import cleanup_temp_dir, was_viewer_used
        if not was_viewer_used():
            return
        cleanup_temp_dir()
    except Exception as e:
        logger.debug("Mermaid temp shutdown cleanup failed: %s", e, exc_info=True)


# Startup: clean stale files from previous sessions.
_cleanup_mermaid_temp_startup()
# Shutdown: clean only if viewer was actually used this session.
atexit.register(_cleanup_mermaid_temp_shutdown)


def _parse_watcher_flag(value: Optional[str]) -> bool:
    """Parse the --watcher flag value.

    None = not provided (disabled).
    'true'/'1'/'yes' = enabled (const from nargs='?').
    'false'/'0'/'no' = explicitly disabled.
    """
    if value is None:
        return False
    return value.lower() not in ("0", "no", "false")


def _get_watcher_enabled(args) -> bool:
    """Determine if the watcher should be enabled for the serve subcommand.

    Precedence (highest to lowest):
      1. --watcher CLI flag
      2. config file "watch" key  (JCODEMUNCH_WATCH env var is a fallback for this key
         when it is absent from config.jsonc — handled by config._apply_env_var_fallback)
    """
    flag = getattr(args, "watcher", None)
    if flag is not None:
        return _parse_watcher_flag(flag)
    return config_module.get("watch", False)


_BOOL_TRUE = frozenset(("true", "1", "yes", "on"))
_BOOL_FALSE = frozenset(("false", "0", "no", "off"))


def _coerce_arguments(arguments: dict, schema: dict) -> dict:
    """Coerce stringified values to their expected types per JSON schema.

    Handles boolean ("true"/"false"), integer ("5"), and number ("3.14")
    without eval. Unknown or already-correct types are passed through unchanged.
    """
    props = schema.get("properties", {})
    if not props:
        return arguments
    result = {}
    for k, v in arguments.items():
        if k in props and isinstance(v, str):
            expected = props[k].get("type")
            if expected == "boolean":
                if v.lower() in _BOOL_TRUE:
                    v = True
                elif v.lower() in _BOOL_FALSE:
                    v = False
            elif expected == "integer":
                try:
                    v = int(v)
                except (ValueError, TypeError):
                    pass
            elif expected == "number":
                try:
                    v = float(v)
                except (ValueError, TypeError):
                    pass
        result[k] = v
    return result


_TOOL_SCHEMAS: dict[str, dict] | None = None

# The declared schema of each parameter `compact_schemas` hides, by tool. The
# published schema no longer carries their types, and type coercion read only
# the published schema, so a hidden boolean sent as the string "false" reached
# its handler as a string. Coercion reads these too (since compact became the
# default). Validation still runs against the published schema.
_COMPACT_HIDDEN_PROPS: dict[str, dict[str, dict]] = {}


def _coercion_schema(name: str, schema: dict) -> dict:
    """`schema` with the declared types of the params compact schemas hid."""
    hidden = _COMPACT_HIDDEN_PROPS.get(name)
    if not hidden:
        return schema
    return {**schema, "properties": {**hidden, **(schema.get("properties") or {})}}


def _build_language_enum() -> list[str]:
    """Build language enum from config, falling back to all registry languages."""
    languages = config_module.get("languages")
    if languages is None:
        from .parser.languages import LANGUAGE_REGISTRY
        return sorted(LANGUAGE_REGISTRY.keys())
    return languages


async def _ensure_tool_schemas() -> dict[str, dict]:
    """Lazy-initialize the tool name → inputSchema lookup for type coercion.

    Uses our own list_tools() — no coupling to private MCP SDK internals.
    Populated once on the first tool call, then cached for the process lifetime.
    """
    global _TOOL_SCHEMAS
    if _TOOL_SCHEMAS is None:
        tools = await list_tools()
        _TOOL_SCHEMAS = {t.name: t.inputSchema for t in tools if t.inputSchema}
    return _TOOL_SCHEMAS


# Create server.
# ⚠ `version` is not optional in practice: omit it and the SDK reports ITS OWN
# version in `serverInfo`, so every host that shows a server version showed the
# mcp package number (1.26.0) while we shipped 1.108.x. Nothing errors, nothing
# logs, and the field is wrong on every handshake. Pinned by
# tests/test_mcp_instructions.py.
server = Server("jcodemunch-mcp", version=__version__)


# Handshake watchdog: a stderr diagnostic that fires when the client never
# completes an MCP handshake / never calls a handler. Reproduces the
# Codex-CLI hang described in the v1.81.3 client report — under that bug,
# `uvx` chatter on stdout corrupted the first frame and the client sat
# silent for 5h+. This event is set on the first call into any MCP
# handler (list_tools / list_resources / list_prompts / get_prompt /
# call_tool); the watchdog in run_stdio_server prints a one-line hint to
# stderr if it stays unset past JCODEMUNCH_HANDSHAKE_TIMEOUT (default 5s).
_handshake_event: Optional[asyncio.Event] = None


def _signal_handshake() -> None:
    """Mark the handshake watchdog as satisfied. Idempotent and cheap."""
    ev = _handshake_event
    if ev is not None and not ev.is_set():
        ev.set()


@server.list_tools()
async def list_tools() -> list[Tool]:
    """List all available tools."""
    _signal_handshake()
    return _build_tools_list()


# --- MCP read-only annotations --------------------------------------------- #
# readOnlyHint tells a client which tools only read. jcm is read-only by
# charter, so each query tool is marked readOnlyHint=True and the handful that
# change index, session or config state are marked False. What a client does
# with the hint is its own: Codex's `writes` approval mode documents skipping
# the prompt for read-only tools, and Claude Code documents running them in
# parallel. Claude Code's docs do not say plan mode skips its prompt for an
# annotated MCP tool, and that is not tested here.
#
# The write-set is derived from the authoritative counter.STATE_CHANGING_ACTIONS
# so it can't drift from source. Two things are added on top:
#   * order / route — the front door can dispatch a state-changing action, so
#     they are not read-only. (menu stays read-only.)
#   * _ANNOTATION_ONLY_WRITERS — dual-mode tools whose DEFAULT path is a pure read
#     but which can mutate under a specific argument. They must be readOnlyHint=
#     False (conservative — mislabeling a writer read-only is the harmful
#     direction, and this matches jdoc/jdata's write-set), yet they are
#     deliberately NOT in counter.STATE_CHANGING_ACTIONS: that set gates the
#     order() dispatcher's allow_state_change opt-in, and forcing it on the common
#     read path would break e.g. order("check_embedding_drift") drift reports. So
#     the annotation write-set and the order-gate write-set diverge by exactly
#     these dual-mode tools.
# (index_dependency lives in STATE_CHANGING_ACTIONS itself as of v1.108.104, so
# it no longer needs a special case here — the counter's order gate and these
# annotations otherwise derive from one list.)
_ANNOTATION_ONLY_WRITERS: frozenset[str] = frozenset({
    "check_embedding_drift",  # reports by default; force=true re-pins the canary
})

_NON_READONLY_TOOLS: frozenset[str] = _counter.STATE_CHANGING_ACTIONS | {
    "order",
    "route",
} | _ANNOTATION_ONLY_WRITERS

# Tools that CAN reach the network (all user-invoked, all README-disclosed):
# GitHub fetch, cloud summarizer (opt-in), or a cloud embedding provider.
# Everything else is annotated openWorldHint=False — a gating client can prove
# the suite's no-network claim per tool instead of taking the README's word.
# order/route can dispatch any catalog action, so they inherit True.
_OPEN_WORLD_TOOLS: frozenset[str] = frozenset({
    "index_repo",         # GitHub API fetch
    "index_folder",       # cloud summarizer when configured + opted in
    "index_file",         # cloud summarizer when configured + opted in
    "summarize_repo",     # cloud summarizer when configured + opted in
    "embed_repo",         # cloud embedding provider when configured
    "check_embedding_drift",  # re-embeds canaries via the provider
    "test_summarizer",    # probes the configured provider
    "install_pack",       # starter-pack download
    "order",              # front door — can dispatch the above
    "route",              # front door — can dispatch the above
})


def _apply_readonly_annotations(tools: list[Tool]) -> list[Tool]:
    """Attach ToolAnnotations(readOnlyHint=...) to any tool lacking annotations.

    Read tools get readOnlyHint=True and the write-set (_NON_READONLY_TOOLS)
    readOnlyHint=False, for clients that act on the hint (see the comment
    above). Tools that already carry annotations are left untouched. Returns a
    new list; input Tool objects are copied (model_copy) rather than mutated.
    """
    annotated: list[Tool] = []
    for tool in tools:
        if tool.annotations is None:
            tool = tool.model_copy(
                update={
                    "annotations": ToolAnnotations(
                        readOnlyHint=tool.name not in _NON_READONLY_TOOLS,
                        openWorldHint=tool.name in _OPEN_WORLD_TOOLS,
                    )
                }
            )
        annotated.append(tool)
    return annotated


# Claude Code's documented per-tool switch: a tool whose `_meta` carries this
# key loads up front instead of waiting behind tool search (the user can still
# override per server with `"alwaysLoad": false`). Other clients ignore it.
_ALWAYS_LOAD_META_KEY = "anthropic/alwaysLoad"


def _apply_always_load(tools: list[Tool], surface: str) -> list[Tool]:
    """Mark the front door's tools as always-loaded on the `counter` surface.

    A deferring client sends the model only tool names and our `instructions`,
    so an agent that already has Grep rarely pays the ToolSearch call a
    deferred tool needs. On `counter` the set marked is
    `_instruction_tool_names("counter")`, the same list the instructions tell
    the agent to start with, so the text and the loaded tools cannot disagree.
    Marks only tools already published: it never re-adds one a filter or
    `disabled_tools` removed. Returns copies.

    ⚠ `full` marks nothing. Its six core schemas rode in every request of a
    deferring client, and a benchmark measured the full arm costing more
    than a session without jCodeMunch while no jCodeMunch call was made
    (CHANGELOG, "the full tool surface no longer loads six schemas"). The
    full instructions carry the one-call ToolSearch line instead, so an agent
    that wants a core tool pays one lookup rather than every request paying
    for all six.
    """
    if surface != "counter":
        return list(tools)
    wanted = set(_instruction_tool_names(surface))
    out: list[Tool] = []
    for tool in tools:
        if tool.name in wanted:
            meta = dict(tool.meta or {})
            meta[_ALWAYS_LOAD_META_KEY] = True
            tool = tool.model_copy(update={"meta": meta})
        out.append(tool)
    return out


def _build_tools_list(
    profile_override: "str | None" = None,
    surface_override: "str | None" = None,
) -> list[Tool]:
    """Build the full tool list, applying config-driven filtering and overrides.

    ⚠ `profile_override` asks what a DIFFERENT tier would publish without
    switching to it, for `_schema_tokens_for_profile`. It exists so the pricing
    path runs THIS function rather than a second, simpler copy of the visibility
    rules -- a reimplementation would miss the force-included tier controls, the
    `disabled_tools` filter and the counter collapse, and would price a surface
    no client ever receives. It changes nothing when omitted.

    ⚠⚠ `surface_override` is the same idea one axis over, for the surface OFFER
    (`surface_offer.py`). Pricing `counter` by hand is the more tempting error
    of the two, because the counter branch below deliberately BYPASSES tier
    filtering and `disabled_tools` -- a hand-rolled count would apply them and
    under-report what the client actually receives.
    """
    all_tools = [
        Tool(
            name="index_repo",
            description="Index a GitHub repository's source code. Fetches files, parses ASTs, extracts symbols, and saves to local storage. Set JCODEMUNCH_USE_AI_SUMMARIES=false to disable AI summaries globally. github.com URLs only.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "GitHub repository URL or owner/repo string"
                    },
                    "use_ai_summaries": {
                        "type": "boolean",
                        "description": "Use AI to generate symbol summaries. Supports Anthropic, Gemini, OpenAI-compatible endpoints, MiniMax, and GLM-5 via env vars. When false, uses docstrings or signature fallback.",
                        "default": True
                    },
                    "extra_ignore_patterns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Additional gitignore-style patterns to exclude from indexing (merged with JCODEMUNCH_EXTRA_IGNORE_PATTERNS env var)"
                    },
                    "incremental": {
                        "type": "boolean",
                        "description": "When true and an existing index exists, only re-index changed files.",
                        "default": True
                    },
                    "max_size": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Per-file byte cap for this run, overriding config and the 512000-byte default. Files over the cap are skipped entirely and their symbols never enter the index; the response names them in `warnings`. Omit to use config / JCODEMUNCH_MAX_FILE_SIZE."
                    }
                },
                "required": ["url"]
            }
        ),
        Tool(
            name="index_folder",
            description="Index a local folder of source code. Response surfaces `discovery_skip_counts` and `no_symbols_files` for diagnosing missing files. Skips .gitignore and extra_ignore_patterns matches.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path to local folder (absolute or relative; ~ expands)."
                    },
                    "use_ai_summaries": {
                        "type": "boolean",
                        "description": "Generate symbol summaries via AI. When false, falls back to docstrings or signature.",
                        "default": True
                    },
                    "extra_ignore_patterns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Additional gitignore-style exclude patterns."
                    },
                    "follow_symlinks": {
                        "type": "boolean",
                        "description": "Include symlinked files. Symlinked directories are never followed.",
                        "default": False
                    },
                    "incremental": {
                        "type": "boolean",
                        "description": "When an existing index exists, only re-index changed files.",
                        "default": True
                    },
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional explicit paths (absolute or relative to `path`). When set, skips the directory walk; directories in the list are recursed. Walk-path validation applies."
                    },
                    "identity_mode": {
                        "type": "string",
                        "enum": ["config", "local", "git"],
                        "description": "Repo-identity strategy. `config` (default): respect existing index. `local`: path-keyed. `git`: git-root-keyed (monorepo subdir merging).",
                        "default": "config"
                    },
                    "max_size": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Per-file byte cap for this run, overriding config and the 512000-byte default. Files over the cap are skipped entirely and their symbols never enter the index; the response names them in `warnings`. Per-call only — for a repo with a permanently oversize file, set `max_file_size` in its .jcodemunch.jsonc instead. Omit to use config / JCODEMUNCH_MAX_FILE_SIZE."
                    }
                },
                "required": ["path"]
            }
        ),
        Tool(
            name="summarize_repo",
            description=(
                "Summaries missing after indexing? Re-runs AI summarization on all symbols in an existing index. "
                "Use this when index_folder completed but AI summaries are missing — "
                "e.g., the background summarization thread was interrupted, AI was disabled "
                "at index time, or the summarizer provider wasn't configured yet. "
                "With force=true (recommended), clears all existing summaries and re-runs "
                "the full 3-tier pipeline (docstring → AI → signature fallback)."
            
                " Requires a configured summarizer provider; without one the pipeline falls back to docstrings and signatures."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or local/hash)"
                    },
                    "force": {
                        "type": "boolean",
                        "description": (
                            "If true, clear all existing summaries and re-summarize every symbol. "
                            "Required when index_folder already applied signature fallbacks. "
                            "If false, only process symbols with no summary at all."
                        ),
                        "default": False
                    }
                },
                "required": ["repo"]
            }
        ),
        Tool(
            name="index_file",
            description="Index a single file within an existing index. Surgical update after edits. The file must be under an already-indexed folder's source_root. Can also add new files.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path to the file to index."
                    },
                    "use_ai_summaries": {
                        "type": "boolean",
                        "description": "Generate symbol summaries via AI. When false, falls back to docstrings or signature.",
                        "default": True
                    },
                    "context_providers": {
                        "type": "boolean",
                        "description": "Whether to run context providers",
                        "default": True
                    }
                },
                "required": ["path"]
            }
        ),
        Tool(
            name="index_dependency",
            description=(
                "Resolve and index an INSTALLED third-party dependency of an "
                "already-indexed local repo — the version actually in "
                "node_modules or the repo's virtualenv site-packages, read "
                "from package metadata (no registry lookup, fully local). "
                "Copies a filtered snapshot into the index store and indexes "
                "it as its own queryable repo (version visible in the repo "
                "id), then reports what docs the package ships. Use when the "
                "agent needs ground truth for a library API instead of "
                "guessing from training data."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Host repository identifier (must be locally indexed).",
                    },
                    "package": {
                        "type": "string",
                        "description": (
                            "npm package (supports @scope/name) or PyPI "
                            "distribution/import name, as installed."
                        ),
                    },
                    "ecosystem": {
                        "type": "string",
                        "enum": ["auto", "npm", "pypi"],
                        "description": (
                            "Where to resolve: 'auto' tries node_modules then "
                            "repo-local virtualenvs (.venv/venv/env)."
                        ),
                        "default": "auto",
                    },
                    "max_files": {
                        "type": "integer",
                        "description": "Cap on code files copied into the snapshot (truncation is reported).",
                        "default": 2000,
                    },
                },
                "required": ["repo", "package"],
            },
        ),
        Tool(
            name="import_runtime_signal",
            description=(
                "Ingest a runtime trace file into the runtime_* tables for the target "
                "repo. source='otel' takes OTel JSON / JSON-Lines / .gz and maps spans "
                "via (file_path, line_no, function_name); source='sql_log' takes "
                "pg_stat_statements CSV or a generic SQL JSON-Lines log and maps queries "
                "via referenced tables (file-stem match) and dbt/SQLMesh column metadata; "
                "source='stack_log' takes a plain-text application log or JSON-Lines "
                "record set with Python / JVM / Node.js tracebacks and writes to both "
                "runtime_calls (severity-agnostic rollup) and runtime_stack_events "
                "(per-severity counts: error/warn/info). Returns {records, mapped, "
                "unmapped, redactions_fired, unmapped_reasons, evicted} plus source-"
                "specific fields (columns_recorded for sql_log; severity_counts and "
                "frames for stack_log). source='diagnostics' takes a type checker's or "
                "linter's OWN output file (mypy --output json, pyright --outputjson, "
                "tsc --pretty false, ruff --output-format json, or generic JSON-Lines "
                "{file,line,severity,message}), auto-detected by content, and maps each "
                "finding to the innermost enclosing symbol in the `diagnostics` SNAPSHOT "
                "table, REPLACED per tool so a fixed error disappears; no checker is "
                "executed by the server. PII is redacted at the chokepoint by default. "
                "apm is reserved."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "enum": ["otel", "sql_log", "stack_log", "diagnostics", "apm"],
                        "description": "Trace source format: 'otel', 'sql_log', 'stack_log', or 'diagnostics' (checker output).",
                        "default": "otel",
                    },
                    "format": {
                        "type": "string",
                        "enum": ["mypy", "pyright", "tsc", "ruff", "generic"],
                        "description": "source='diagnostics' only: name the tool instead of auto-detecting from content. Required for an EMPTY file (a clean run is a valid snapshot only when the tool is named).",
                    },
                    "path": {
                        "type": "string",
                        "description": "Absolute filesystem path to the trace file",
                    },
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/name) — defaults to the current directory's resolved repo",
                    },
                    "redact_enabled": {
                        "type": "boolean",
                        "description": "Override the runtime_redact_enabled config key. Disable ONLY for offline debugging on synthetic data.",
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="get_runtime_coverage",
            description=(
                "Runtime coverage histogram for a repo or a single file: count of "
                "indexed symbols with vs without runtime evidence, plus the diagnostic "
                "list of unmapped runtime spans (likely reflective dispatch the AST "
                "missed). Pairs with Phase 2's per-result _runtime_confidence stamping. "
                "Returns coverage_pct=0 with sources=[] when no traces have been ingested."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/name)"},
                    "file_path": {
                        "type": "string",
                        "description": "Optional repo-relative file path. When set, scopes the histogram to this file.",
                    },
                    "unmapped_limit": {
                        "type": "integer",
                        "description": "Cap on the unmapped_runtime list (default 50)",
                        "default": 50,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="find_hot_paths",
            description=(
                "Top-N symbols ranked by total runtime hit count across ingested traces, "
                "with per-symbol p50/p95 latency, sources contributing, and last_seen. "
                "Optionally filtered by a name substring. Pairs with get_blast_radius to "
                "answer 'is this PR touching code that runs 4M times/day?' Returns an "
                "empty results list when no traces have been ingested."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/name)"},
                    "query": {
                        "type": "string",
                        "description": "Optional case-insensitive substring filter on symbol name",
                    },
                    "top_n": {
                        "type": "integer",
                        "description": "Cap on returned rows (default 20, max 200)",
                        "default": 20,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="find_unused_paths",
            description=(
                "Symbols with zero (or stale) runtime hits over the look-back window. "
                "Distinct from find_dead_code: this surfaces code that's reachable on "
                "paper but never executed — only possible to detect with runtime data. "
                "Excludes test files and entry-point filenames by default. Returns an "
                "empty results list when no traces have been ingested (refuses to flag "
                "every symbol as 'unused' against an empty runtime baseline)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/name)"},
                    "since_days": {
                        "type": "integer",
                        "description": "Look-back window in days (default 90)",
                        "default": 90,
                    },
                    "include_tests": {
                        "type": "boolean",
                        "description": "Include symbols in test files",
                        "default": False,
                    },
                    "include_entry_points": {
                        "type": "boolean",
                        "description": "Include symbols in entry-point filenames (main.py, wsgi.py, etc.)",
                        "default": False,
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Cap on returned rows (default 200, max 1000)",
                        "default": 200,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_redaction_log",
            description=(
                "Per-pattern PII redaction counts from runtime_redaction_log. "
                "Operators run this to verify the redaction chokepoint is firing on "
                "production traffic — covers the OTel / SQL / stack ingest paths "
                "(file-based or HTTP live-ingest, Phase 6). Returns "
                "{patterns: [{source, pattern, count, last_redacted}], "
                "total_redactions, sources}. Empty patterns list = either no traffic "
                "yet, or JCODEMUNCH_RUNTIME_REDACT was disabled."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/name)"},
                    "source": {
                        "type": "string",
                        "enum": ["otel", "sql_log", "stack_log", "apm"],
                        "description": "Optional filter to a single source label",
                    },
                    "since_days": {
                        "type": "integer",
                        "description": "Lookback window for last_redacted filter (default 30)",
                        "default": 30,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="list_repos",
            description=(
                "List all indexed repositories. "
                "START HERE before using Grep/Read/search tools — check if the project is "
                "already indexed, then use search_symbols / get_symbol_source instead of "
                "native file reads. If jcodemunch tools appear as deferred in your tool list, "
                "call ToolSearch to load their schemas first."
                if config_module.get("discovery_hint", True)
                else "List all indexed repositories."
            
                " Lists only indexes under the active storage_path."
            ),
            inputSchema={
                "type": "object",
                "properties": {}
            }
        ),
        Tool(
            name="get_watch_status",
            description=(
                "Report watch-all daemon coverage: every locally-indexed repo, "
                "each repo's staleness / reindex-in-progress state, and the "
                "OS-level service status. Call before relying on index freshness "
                "when you suspect files may have changed since the last index."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="resolve_repo",
            description="Resolve a filesystem path to its indexed repo identifier. O(1) lookup — faster than list_repos for finding a single repo. Accepts repo root, worktree, subdirectory, or file path. Pass an absolute path; a relative one resolves against the server's working directory.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute filesystem path (repo root, worktree, subdirectory, or file)"
                    }
                },
                "required": ["path"]
            }
        ),
        Tool(
            name="get_file_tree",
            description="Get the file tree of an indexed repository, optionally filtered by path prefix. Results are capped at max_files (default 500) to prevent token overflow; use path_prefix to scope large trees.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "path_prefix": {
                        "type": "string",
                        "description": "Optional path prefix to filter (e.g., 'src/utils')",
                        "default": ""
                    },
                    "include_summaries": {
                        "type": "boolean",
                        "description": "Include file-level summaries in the tree nodes",
                        "default": False
                    },
                    "max_files": {
                        "type": "integer",
                        "description": "Maximum number of files to return (default 500). When truncated, response includes total_file_count and a hint to use path_prefix.",
                        "default": 500
                    }
                },
                "required": ["repo"]
            }
        ),
        Tool(
            name="get_file_outline",
            description="Get all symbols (functions, classes, methods) in a file with full signatures (including parameter names) and summaries. Use signatures to review naming at parameter granularity without reading the full file. Pass repo and file_path (e.g. 'src/main.py'). Indexed symbols only, so an unparsed file returns empty.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "file_path": {
                        "type": "string",
                        "description": "Path to the file within the repository (e.g., 'src/main.py')"
                    },
                    "file_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of file paths to query in batch mode. Returns a grouped results array."
                    }
                },
                "required": ["repo"]
            }
        ),
        Tool(
            name="get_symbol_source",
            description="Read or show the source code of a function, class or method: one symbol (symbol_id → flat object) or many (symbol_ids[] → {symbols, errors}); a class comes back as a method outline. Supports verify, context_lines, fqn (PHP FQN via PSR-4), and a bounded mode for large symbols/batches.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "symbol_id": {
                        "type": "string",
                        "description": "Single symbol ID — returns flat symbol object"
                    },
                    "symbol_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Multiple symbol IDs — returns {symbols, errors}"
                    },
                    "verify": {
                        "type": "boolean",
                        "description": "Verify content hash matches stored hash (detects source drift)",
                        "default": False
                    },
                    "verify_against": {
                        "type": "string",
                        "enum": ["cache", "git_sha"],
                        "description": "Where to source the comparison target when verify=True. 'cache' (default) compares against the content_hash stored in the index — self-referential, only catches incoherent tamper of ~/.code-index/. 'git_sha' additionally compares the cached source against the file slice at the commit the index was built at — externally attested, catches divergence between the cache and the upstream source. Adds git_sha_verification and git_sha_rev fields to the response.",
                        "default": "cache"
                    },
                    "context_lines": {
                        "type": "integer",
                        "description": "Number of lines before/after symbol to include for context",
                        "default": 0
                    },
                    "fqn": {
                        "type": "string",
                        "description": "PHP fully-qualified class name (e.g. 'App\\Models\\User'). Resolves to symbol_id via PSR-4. Alternative to symbol_id."
                    },
                    "source_start_line": {
                        "type": "integer",
                        "description": "Bounded mode: absolute file line (1-based, same frame as `line`/`end_line`) to start the returned source slice; clamped to the symbol body."
                    },
                    "source_end_line": {
                        "type": "integer",
                        "description": "Bounded mode: absolute file line (1-based, inclusive) to end the returned source slice; clamped to the symbol body."
                    },
                    "max_source_lines": {
                        "type": "integer",
                        "description": "Bounded mode: keep at most the first N lines of the (ranged) slice. Sets source_truncated + metadata when it shortens the body."
                    },
                    "max_source_bytes": {
                        "type": "integer",
                        "description": "Bounded mode: UTF-8-safe per-symbol byte cap on the returned source. Verify still hashes the full body."
                    },
                    "class_body": {
                        "type": "string",
                        "enum": ["outline", "full"],
                        "description": "A class: 'outline' (default) collapses each method to its signature (source_outline: true); 'full' returns the whole body.",
                        "default": "outline"
                    },
                    "max_total_source_bytes": {
                        "type": "integer",
                        "description": "Bounded mode (batch): cap on total returned source bytes across all symbols. Oversized symbols come back partial (source_truncated) rather than dropped, preventing an N×per-symbol blowup."
                    },
                    "receipt": {
                        "type": "boolean",
                        "description": _RECEIPT_ARG_DESCRIPTION,
                        "default": False
                    }
                },
                "required": ["repo"]
            }
        ),
        Tool(
            name="get_file_content",
            description="Read lines of a file: its cached source, optionally a line range. Reads the indexed copy, not the working tree.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "file_path": {
                        "type": "string",
                        "description": "Path to the file within the repository (e.g., 'src/main.py')"
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "Optional 1-based start line (inclusive)"
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "Optional 1-based end line (inclusive)"
                    }
                },
                "required": ["repo", "file_path"]
            }
        ),
        Tool(
            name="search_symbols",
            description="Find where a function, class or method is defined (locate its definition): search the symbols of the entire indexed repository by name, signature or summary. Returns matches with signatures and summaries. Searches the index, not the working tree.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "query": {
                        "type": "string",
                        "description": "Search query (matches symbol names, signatures, summaries, docstrings)"
                    },
                    "kind": {
                        "type": "string",
                        "description": "Optional filter by symbol kind",
                        # ⚠⚠ DERIVED, never a literal (@devtomnl, #571). This list
                        # was a second copy of `KIND_ORDER` and had drifted from it:
                        # `field` was emitted by the parser, accepted by nothing, and
                        # the divergence was invisible because each side looked
                        # internally consistent. `tests/test_kind_enum_is_derived.py`
                        # fails if a literal returns here.
                        "enum": list(KIND_ORDER)
                    },
                    "file_pattern": {
                        "type": "string",
                        "description": "Optional glob pattern to filter files (e.g., 'src/**/*.py')"
                    },
                    "language": {
                        "type": "string",
                        "description": "Optional filter by language",
                        "enum": _build_language_enum()
                    },
                    "decorator": {
                        "type": "string",
                        "description": "Optional filter: only return symbols with this decorator (case-insensitive substring match, e.g. 'route', 'property', 'Deprecated')"
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum number of results to return (ignored when token_budget is set)",
                        "default": 10
                    },
                    "token_budget": {
                        "type": "integer",
                        "description": "Token budget cap. When set, results are sorted by score and greedily packed until the budget is exhausted, charging each row's actual payload size (compact rows ~15 tokens, so a budget can admit many rows). Overrides max_results — pass max_results without token_budget when row count matters. Reports token_budget, tokens_used, and tokens_remaining in _meta."
                    },
                    "detail_level": {
                        "type": "string",
                        "description": "Controls result verbosity. 'compact' returns id/name/kind/file/line only (~15 tokens each, best for broad discovery). 'standard' returns signatures and summaries (default). 'full' inlines source code, docstring, and end_line — equivalent to search + get_symbol in one call.",
                        "enum": ["compact", "standard", "full"],
                        "default": "standard"
                    },
                    "debug": {
                        "type": "boolean",
                        "description": "When true, each result includes a score_breakdown showing per-field scoring contributions (name_exact, name_contains, name_word_overlap, signature_phrase, signature_word_overlap, summary_phrase, summary_word_overlap, keywords, docstring_word_overlap). Also adds candidates_scored to _meta.",
                        "default": False
                    },
                    "fuzzy": {
                        "type": "boolean",
                        "description": "Enable fuzzy matching. When true, uses trigram overlap + Levenshtein distance as fallback when BM25 scores are low. Fuzzy results include match_type, fuzzy_similarity, and edit_distance fields.",
                        "default": False
                    },
                    "fuzzy_threshold": {
                        "type": "number",
                        "description": "Minimum Jaccard trigram similarity (0.0–1.0) for fuzzy candidates. Lower values surface more candidates. Default 0.4.",
                        "default": 0.4
                    },
                    "max_edit_distance": {
                        "type": "integer",
                        "description": "Maximum Levenshtein distance for direct name matching (catches typos). Default 2.",
                        "default": 2
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["relevance", "centrality", "combined"],
                        "description": "Ranking strategy. 'relevance' (default) = BM25 text match. 'centrality' = filter by query, rank by PageRank. 'combined' = BM25 + PageRank weighted.",
                        "default": "relevance"
                    },
                    "semantic": {
                        "type": "boolean",
                        "description": "Enable semantic (embedding-based) search. " + _PROVIDER_HINT + " When false (default) there is zero performance impact.",
                        "default": False
                    },
                    "semantic_weight": {
                        "type": "number",
                        "description": "Weight for semantic score in hybrid BM25+embedding ranking (0.0–1.0). BM25 receives 1-weight. Default 0.5. Set to 0.0 for identical results to pure BM25; set to 1.0 for pure semantic.",
                        "default": 0.5
                    },
                    "semantic_only": {
                        "type": "boolean",
                        "description": "Skip BM25 entirely and rank solely by embedding cosine similarity. Implies semantic=true.",
                        "default": False
                    },
                    "fusion": {
                        "type": "boolean",
                        "description": "Enable multi-signal fusion (Weighted Reciprocal Rank) across lexical, structural, similarity, and identity channels. Produces higher-quality ranking than linear score addition. When True, sort_by is ignored.",
                        "default": False
                    },
                    "fqn": {
                        "type": "string",
                        "description": "PHP fully-qualified class name (e.g. 'App\\Models\\User'). Resolves via PSR-4 and uses the class name as query. Alternative to query."
                    },
                    "receipt": {
                        "type": "boolean",
                        "description": _RECEIPT_ARG_DESCRIPTION,
                        "default": False
                    }
                },
                "required": ["repo", "query"]
            }
        ),
        Tool(
            name="invalidate_cache",
            description="Delete the index and cached files for a repository. Forces a full re-index on next index_repo or index_folder call.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    }
                },
                "required": ["repo"]
            }
        ),
        Tool(
            name="search_text",
            description="Full-text search across indexed file contents. Useful when symbol search misses (e.g., string literals, comments, config values). Supports regex (is_regex=true) and context lines around matches (context_lines=N, like grep -C). Searches the indexed copy, not the working tree.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "query": {
                        "type": "string",
                        "description": "Text to search for. Case-insensitive substring by default. Set is_regex=true for full regex (e.g. 'estimateToken|tokenEstimat|\\.length.*0\\.25'). Limits: 500 chars plain, 200 chars when is_regex=true. Split longer alternations into multiple calls."
                    },
                    "is_regex": {
                        "type": "boolean",
                        "description": "When true, treat query as a Python regex (re.search, case-insensitive). Supports alternation (|), character classes, lookaheads, etc. Max 200 chars; nested quantifiers (e.g. '(a+)+') are rejected to prevent catastrophic backtracking.",
                        "default": False
                    },
                    "file_pattern": {
                        "type": "string",
                        "description": "Optional glob pattern to filter files (e.g., '*.py')"
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum number of matching lines to return",
                        "default": 20
                    },
                    "context_lines": {
                        "type": "integer",
                        "description": "Lines of context to include before and after each match (like grep -C N). Essential for understanding code around matches.",
                        "default": 0
                    },
                    "receipt": {
                        "type": "boolean",
                        "description": _RECEIPT_ARG_DESCRIPTION,
                        "default": False
                    }
                },
                "required": ["repo", "query"]
            }
        ),
        Tool(
            name="get_repo_outline",
            description="Get a high-level overview of an indexed repository: directories, file counts, language breakdown, symbol counts. Lighter than get_file_tree. Directories only, not files.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    }
                },
                "required": ["repo"]
            }
        ),
        Tool(
            name="find_importers",
            description="Find all files that import a given file. Answers 'what uses this file?'. has_importers=false on a result means that importer is itself unreachable (dead code chain). Supports dbt {{ ref() }} edges. Use file_paths for batch queries. Set cross_repo=true to also find importers in other indexed repos. Import edges only; textual uses are not reported.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier"},
                    "file_path": {"type": "string", "description": "Target file path within the repo (e.g. 'src/features/intake/IntakeService.js'). Use for single-file queries. Cannot be used together with file_paths."},
                    "file_paths": {"type": "array", "items": {"type": "string"}, "description": "List of target file paths for batch queries. Returns a results array. Cannot be used together with file_path."},
                    "max_results": {"type": "integer", "default": 50, "description": "Maximum results per file"},
                    "cross_repo": {"type": "boolean", "default": False, "description": "When true, also search other indexed repos for cross-repo importers (package-level scope). Default: false (or JCODEMUNCH_CROSS_REPO_DEFAULT env var). Only valid with singular file_path or a single-element file_paths batch; combined with a multi-file file_paths batch it returns an error (use singular calls for cross-repo evidence)."},
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="find_references",
            description="Find the files that import or re-export an identifier, via the import graph. Answers 'who imports this?'. SCOPE: import sites + dbt `{{ ref() }}` edges + (when `include_call_chain=true`) symbols whose bodies mention it. NOT the tool for 'where is this used': call sites are invisible to the import graph (a single-file library reports 0), so ask check_references or search_text. Use `identifiers` for batch queries.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier"},
                    "identifier": {"type": "string", "description": "Symbol or module name to search for (e.g. 'bulkImport', 'IntakeService'). Use for single-identifier queries. Cannot be used together with identifiers."},
                    "identifiers": {"type": "array", "items": {"type": "string"}, "description": "List of symbol or module names to search for (batch mode). Returns a results array. Cannot be used together with identifier."},
                    "max_results": {"type": "integer", "default": 50, "description": "Maximum results"},
                    "include_call_chain": {
                        "type": "boolean",
                        "default": False,
                        "description": "When true (singular mode only), each reference entry includes calling_symbols: symbols in that file whose bodies mention the identifier. Default false.",
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="check_references",
            description="Where is a function, class or other identifier used: import sites plus every file whose content mentions it, in one call (find_references + search_text). Answers 'where is X used / referenced' and returns is_referenced (bool) for quick dead-code detection. Accepts multiple identifiers in one call via identifiers param. Content matches are capped at max_content_results (default 20) and importing files at max_import_results (default 50, 0 = all), disclosed by import_references_total and import_references_truncated; a match inside a comment or string still counts as referenced.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier"},
                    "identifier": {"type": "string", "description": "Single identifier to check"},
                    "identifiers": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Multiple identifiers to check in one call. Returns grouped results.",
                    },
                    "search_content": {
                        "type": "boolean", "default": True,
                        "description": "Also search file contents (not just imports). Set false for fast import-only check.",
                    },
                    "max_content_results": {
                        "type": "integer", "default": 20,
                        "description": "Max files to return per identifier for content search.",
                    },
                    "max_import_results": {
                        "type": "integer", "default": 50,
                        "description": "Max importing files to list per identifier; 0 lists all. import_count stays the total.",
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="search_columns",
            description="Search column metadata across indexed models. Works with any ecosystem provider that emits column data (dbt, SQLMesh, database catalogs, etc.). Returns model name, file path, column name, and description. Use instead of grep/search_text for column discovery — 77% fewer tokens. Covers only providers that emit column metadata into the index, and returns at most max_results (default 20).",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "query": {
                        "type": "string",
                        "description": "Search query (matches column names and descriptions)"
                    },
                    "model_pattern": {
                        "type": "string",
                        "description": "Optional glob to filter by model name (e.g., 'fact_*', 'dim_provider')"
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum number of results to return",
                        "default": 20
                    }
                },
                "required": ["repo", "query"]
            }
        ),
        Tool(
            name="get_context_bundle",
            description=(
                "Get full source + imports for one or more symbols in one call. "
                "Multi-symbol bundles deduplicate shared imports. "
                "Set token_budget to pack the symbols that fit; use budget_strategy to control what's kept. "
                "Supports fqn (PHP FQN via PSR-4) as alternative to symbol_id."
            
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "symbol_id": {
                        "type": "string",
                        "description": "Single symbol ID (backward-compatible). Use symbol_ids for multi-symbol bundles."
                    },
                    "symbol_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of symbol IDs for a multi-symbol bundle. Imports are deduplicated across symbols that share a file."
                    },
                    "include_callers": {
                        "type": "boolean",
                        "description": "When true, each symbol entry includes a 'callers' list of files that directly import its defining file.",
                        "default": False
                    },
                    "output_format": {
                        "type": "string",
                        "description": "'json' (default) or 'markdown' — markdown renders a paste-ready document with imports, docstrings, and source blocks.",
                        "enum": ["json", "markdown"],
                        "default": "json"
                    },
                    "token_budget": {
                        "type": "integer",
                        "description": "Token budget for the returned symbols' source, signatures and imports. Symbols are ranked and added whole while they fit; one that doesn't fit is left out. Names, paths and docstrings come on top, and with several symbols each file's import list too. budget_strategy sets the ranking; 'compact' returns every symbol without source, whatever the budget."
                    },
                    "budget_strategy": {
                        "type": "string",
                        "enum": ["most_relevant", "core_first", "compact"],
                        "description": (
                            "'most_relevant' (default) ranks by file centrality (import in-degree). "
                            "'core_first' keeps the primary symbol first, ranks rest by centrality. "
                            "'compact' strips source bodies — returns signatures only."
                        ),
                        "default": "most_relevant"
                    },
                    "include_budget_report": {
                        "type": "boolean",
                        "description": "When true, include a 'budget_report' field showing tokens used, symbols included/excluded, and strategy applied.",
                        "default": False
                    },
                    "fqn": {
                        "type": "string",
                        "description": "PHP fully-qualified class name (e.g. 'App\\Models\\User'). Resolves to symbol_id via PSR-4. Alternative to symbol_id."
                    }
                },
                "required": ["repo"]
            }
        ),
        Tool(
            name="get_session_stats",
            description="Get token savings stats for the current MCP session. Returns tokens saved and cost avoided (this session and all-time), per-tool breakdown, session duration, and cumulative totals. Use to see how much jCodeMunch has saved you. Savings are modelled estimates from the committed benchmark artifacts (cited in savings_provenance), not per-call measurements.",
            inputSchema={
                "type": "object",
                "properties": {},
            }
        ),
        Tool(
            name="analyze_perf",
            description="Per-tool latency telemetry: p50/p95/max in ms, error rate, plus cache hit-rate by tool. Two rankings, and they answer different questions: slowest_by_p95 is per-call latency, heaviest_by_total_ms is the wall-clock each tool actually consumed (count x latency), with shares over totals. Defaults to the in-memory session ring; pass window=1h|24h|7d|all to query persisted telemetry.db (requires perf_telemetry_enabled). Useful for finding slow tools, cold caches, and regressions.",
            inputSchema={
                "type": "object",
                "properties": {
                    "window": {
                        "type": "string",
                        "enum": ["session", "1h", "24h", "7d", "all"],
                        "default": "session",
                        "description": "session = in-memory ring; others read telemetry.db.",
                    },
                    "top": {
                        "type": "integer",
                        "default": 20,
                        "description": "Cap on slowest tools to return.",
                    },
                    "tool": {
                        "type": "string",
                        "description": "Restrict the analysis to a single tool name.",
                    },
                    "compare_release": {
                        "type": "string",
                        "description": "Compare current session against a saved baseline at benchmarks/token_baselines/v{version}.json (e.g. \"1.74.0\"). Adds baseline_diff to the response with per-tool deltas in tokens_saved and latency. A field the baseline never recorded comes back null with a not_comparable reason, never as a delta against zero.",
                    },
                    "ledger": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include ranking_ledger summary (per-repo and per-tool event counts, average confidence, identity hits, semantic usage). Reads telemetry.db ranking_events table populated since v1.78.0; requires perf_telemetry_enabled.",
                    },
                },
            }
        ),
        Tool(
            name="check_embedding_drift",
            description="Did the embedding model change? Pins (or re-checks) a 16-string canary against the active embedding provider. On first run with capture=True (or force=True), embeds CANARY_STRINGS and persists the vectors to ~/.code-index/embed_canary.json. Subsequent calls re-embed those strings and report cosine drift; alarm fires when max drift exceeds threshold (default 0.05 = cos sim < 0.95). Use after upgrading providers, when retrieval quality drops unexpectedly, or as a periodic background check. Requires an active embedding provider. The first run only captures the baseline; drift is reported from the second run onward.",
            inputSchema={
                "type": "object",
                "properties": {
                    "capture": {
                        "type": "boolean",
                        "default": False,
                        "description": "Pin a fresh canary instead of running the drift check. No-ops when a canary already exists unless force=True.",
                    },
                    "force": {
                        "type": "boolean",
                        "default": False,
                        "description": "Re-pin the canary before checking. Use after intentional provider/model upgrades.",
                    },
                    "threshold": {
                        "type": "number",
                        "default": 0.05,
                        "description": "Cosine-distance threshold above which the alarm fires (per-canary maximum, not mean).",
                    },
                },
            }
        ),
        Tool(
            name="tune_weights",
            description="Tune the search ranking weights for this repo: learn per-repo retrieval weights from the v1.78.0 ranking ledger. Computes confidence correlations for the semantic and identity-match channels and writes overrides to ~/.code-index/tuning.jsonc. search_symbols reads those overrides at query time when the caller doesn't pass an explicit semantic_weight. Learns from a recency window of the ledger (default 90 days) so stale events can't anchor the weights. Safe to re-run; idempotent for stable signal. Requires perf_telemetry_enabled and the ranking ledger it writes; without that history there is nothing to learn from.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Limit tuning to a single repo. Default: every repo present in the ledger.",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": False,
                        "description": "Compute proposed deltas without writing tuning.jsonc.",
                    },
                    "min_events": {
                        "type": "integer",
                        "default": 50,
                        "description": "Skip repos with fewer ledger events than this (defends against overfitting on small samples).",
                    },
                    "explain": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include per-signal correlations (mean confidence with/without semantic and identity channels) in the response.",
                    },
                    "max_age_days": {
                        "type": "integer",
                        "default": 90,
                        "description": "Only learn from ledger events newer than this many days. Keeps stale events from anchoring weights to an outdated query distribution. 0 = lifetime ledger.",
                    },
                },
            }
        ),
        Tool(
            name="get_session_context",
            description="Get the current session context — files accessed, searches performed, and edits registered during this MCP session. Use to avoid re-reading the same files. Truncated to max_files (default 50) and max_queries (default 20), and covers this server process only.",
            inputSchema={
                "type": "object",
                "properties": {
                    "max_files": {
                        "type": "integer",
                        "description": "Maximum number of files to return in files_accessed.",
                        "default": 50,
                    },
                    "max_queries": {
                        "type": "integer",
                        "description": "Maximum number of queries to return in recent_searches.",
                        "default": 20,
                    },
                },
            }
        ),
        Tool(
            name="get_session_snapshot",
            description="Get a compact session snapshot for context continuity. Returns a ~200 token markdown summary of files explored, edits made, searches performed, and dead ends. Designed for injection after context compaction to restore session orientation. Truncated to max_files (10), max_searches (5) and max_edits (10); it is a summary, not a full session log.",
            inputSchema={
                "type": "object",
                "properties": {
                    "max_files": {
                        "type": "integer",
                        "default": 10,
                        "description": "Maximum focus files to include.",
                    },
                    "max_searches": {
                        "type": "integer",
                        "default": 5,
                        "description": "Maximum key searches to include.",
                    },
                    "max_edits": {
                        "type": "integer",
                        "default": 10,
                        "description": "Maximum edited files to include.",
                    },
                    "include_negative_evidence": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include dead-end searches (negative evidence) in snapshot.",
                    },
                },
            },
        ),
        Tool(
            name="get_file_risk",
            description=(
                "Per-symbol composite risk for one file. For each function or "
                "method, returns a 0-100 composite score (higher = healthier; "
                "lower = riskier) plus per-axis sub-scores (complexity, exposure, "
                "churn, test_gap). Powers the VS Code risk-density gutter. "
                "complexity is per-symbol (cyclomatic from the index); the other "
                "three axes are file-level (shared across all symbols in the file) "
                "because per-symbol caller-count needs find_references per symbol "
                "and would be too slow for save-time refresh."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repo identifier (owner/name, full id, or bare display name).",
                    },
                    "file_path": {
                        "type": "string",
                        "description": "Path to the file within the indexed repo.",
                    },
                },
                "required": ["repo", "file_path"],
            },
        ),
        Tool(
            name="diff_health_radar",
            description=(
                "Compare two health-radar payloads (from get_repo_health.radar) "
                "and return axis-by-axis deltas, composite delta, grade movement, "
                "and a one-line verdict. Pure data transform — no index access, "
                "no I/O. Designed for PR-time diff-grade reports: run "
                "get_repo_health on the base branch, run it on the PR branch, "
                "pass both radar payloads here. Returns regressions/improvements "
                "lists for axes that moved more than 3 points."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "baseline": {
                        "type": "object",
                        "description": "Radar payload from baseline (e.g. base branch). The `radar` field of a get_repo_health response.",
                    },
                    "current": {
                        "type": "object",
                        "description": "Radar payload from current (e.g. PR branch). The `radar` field of a get_repo_health response.",
                    },
                },
                "required": ["baseline", "current"],
            },
        ),
        Tool(
            name="finalize_handoff",
            description=(
                "Finalize one canonical Markdown handoff for a completed repository "
                "audit/analysis (jcodemunch.handoff/v1). The server assembles YOUR "
                "sections deterministically, validates every evidence_refs entry "
                "against what this session actually retrieved (symbol ids or file "
                "paths served by search_symbols / get_ranked_context — unknown refs "
                "fail closed), persists the result session-scoped, and returns a "
                "compact receipt {handoff_id, resource_uri, sha256, length, "
                "canonical:true}. Read the immutable body via the "
                "munch://handoff/<id> resource; repeated reads are byte-identical. "
                "Appendices are included exactly once; no character limit; never "
                "writes to the repository."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier the handoff is about.",
                    },
                    "task": {
                        "type": "string",
                        "description": "The task/question this handoff answers (becomes the title).",
                    },
                    "sections": {
                        "type": "array",
                        "description": "Ordered report sections, each {heading, content} (markdown). The caller authors these; the server only assembles. Optional per-section claims[] bind evidence to an individual claim instead of one global list (handoff/v2).",
                        "items": {
                            "type": "object",
                            "properties": {
                                "heading": {"type": "string"},
                                "content": {"type": "string"},
                                "claims": {
                                    "type": "array",
                                    "description": "Optional caller-authored claims, each {id, statement, evidence_refs, classification?}. Ids must be unique across the handoff; each claim's refs are attested separately and rendered beside the claim.",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "statement": {"type": "string"},
                                            "evidence_refs": {
                                                "type": "array",
                                                "items": {"type": "string"},
                                            },
                                            "classification": {"type": "string"},
                                        },
                                        "required": ["id", "statement", "evidence_refs"],
                                    },
                                },
                            },
                            "required": ["heading"],
                        },
                    },
                    "evidence_refs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Symbol ids or file paths retrieved this session; validated against the session retrieval record.",
                    },
                    "profile": {
                        "type": "string",
                        "default": "general",
                        "description": "Handoff profile label (e.g. source_audit).",
                    },
                    "appendices": {
                        "type": "array",
                        "description": "Optional named appendices, each {name, content, content_type?}; names must be unique.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "content": {"type": "string"},
                                "content_type": {"type": "string"},
                            },
                            "required": ["name", "content"],
                        },
                    },
                },
                "required": ["repo", "task", "sections", "evidence_refs"],
            },
        ),
        Tool(
            name="digest",
            description=(
                "Brief me on what changed in this repo: a stand-up briefing. Returns a tight (~200 token) "
                "markdown digest of (a) what changed since the agent's last session "
                "(by tracking git HEAD between calls), (b) the current risk surface "
                "(top hotspots by complexity × churn), and (c) dead-code candidates. "
                "Each item references symbol_ids the agent can immediately query "
                "with get_symbol_source / get_call_hierarchy / check_references. "
                "Designed for session-start context injection: call once when you "
                "open a repo, get oriented to the load-bearing changes without cold "
                "exploration."
            
                " Truncated to max_changed_files (5), max_hotspots (3) and max_dead_code (3), and the change section needs local git history."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repo identifier (owner/name, full id, or bare display name).",
                    },
                    "since_sha": {
                        "type": "string",
                        "description": "Override the last-seen SHA (for re-running a delta).",
                    },
                    "max_changed_files": {
                        "type": "integer",
                        "default": 5,
                        "description": "Cap on changed-files list (default 5).",
                    },
                    "max_hotspots": {
                        "type": "integer",
                        "default": 3,
                        "description": "Cap on hotspot list (default 3).",
                    },
                    "max_dead_code": {
                        "type": "integer",
                        "default": 3,
                        "description": "Cap on dead-code candidates (default 3).",
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="plan_turn",
            description="Plan the next turn by analyzing query against the codebase. Returns confidence level (high/medium/low), recommended symbols/files, and guidance. Use as opening move for any task. Recommends at most max_recommended symbols (default 5) and ranks only what the index holds.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier.",
                    },
                    "query": {
                        "type": "string",
                        "description": "What you're looking for (task description or symbol name).",
                    },
                    "max_recommended": {
                        "type": "integer",
                        "description": "Maximum number of symbols to recommend.",
                        "default": 5,
                    },
                    "model": {
                        "type": "string",
                        "description": (
                            "Optional. Your active model identifier (e.g. 'claude-haiku-4-5'). "
                            "When supplied and adaptive_tiering is enabled, plan_turn invokes "
                            "the tier-switch logic as a side effect — the exposed tool list is "
                            "narrowed to the tier mapped to this model via config.jsonc:"
                            "model_tier_map. Prefer this form over calling announce_model "
                            "separately — it adds zero extra requests."
                        ),
                    },
                },
                "required": ["repo", "query"],
            }
        ),
        Tool(
            name="register_edit",
            description="Register file edits to invalidate caches. Call after editing files to clear BM25 cache and search result cache for the repo. Clears caches only. It does not re-index unless reindex=true, so search results stay stale until you do.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier.",
                    },
                    "file_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of file paths that were edited.",
                    },
                    "reindex": {
                        "type": "boolean",
                        "description": "If True, also reindex the files.",
                        "default": False,
                    },
                },
                "required": ["repo", "file_paths"],
            }
        ),
        Tool(
            name="test_summarizer",
            description=(
                "Diagnostic probe: send one request to the configured AI summarizer and report status, provider, timing, and any error detail. Call it to confirm summarization is wired up before indexing a large repo. It checks connectivity only; a healthy probe says nothing about summary quality. Disabled in the shipped default config, so enable it before calling."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "timeout_ms": {
                        "type": "integer",
                        "description": "Slow-response threshold in ms.",
                        "default": 15000,
                    },
                },
            },
        ),
        Tool(
            name="audit_agent_config",
            description=(
                "Audit agent configuration files (CLAUDE.md, .cursorrules, copilot-instructions.md, etc.) "
                "for token waste. Reports per-file token cost, stale symbol references, dead file paths, "
                "redundancy between global and project configs, bloat patterns, and scope leaks. "
                "Cross-references against the jcodemunch index to catch references to renamed or deleted "
                "symbols and files that no other linter can detect."
            
                " Reports findings only; it never edits a config file. Stale-reference detection needs the repo indexed."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": (
                            "Repository identifier for cross-referencing symbols and files. "
                            "If omitted, skips stale-reference and dead-path checks."
                        ),
                    },
                    "project_path": {
                        "type": "string",
                        "description": "Project directory to scan for config files. Defaults to cwd.",
                    },
                },
            },
        ),
        Tool(
            name="suggest_corrections",
            description=(
                "Why do searches keep missing? Mines the ranking telemetry ledger for retrieval regret (re-query churn, "
                "low confidence, thin/ambiguous results, stale-at-query, vocabulary gaps) "
                "and return a prioritized, explainable set of SUGGESTED corrections: "
                "CLAUDE.md routing/glossary lines (as unified-diff previews), index-freshness "
                "hints, stale-config findings, and a dry-run ranking-weight proposal. "
                "Read-only by charter — it never writes a user file; applying a patch is your "
                "keystroke. Requires perf_telemetry_enabled; returns an honest hint when off."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository whose retrieval ledger to analyze.",
                    },
                    "project_path": {
                        "type": "string",
                        "description": "Project directory holding the config files to target. Defaults to cwd.",
                    },
                    "window_days": {
                        "type": "integer",
                        "description": "Rolling window of ledger history to mine (default 30).",
                        "default": 30,
                    },
                    "all_time": {
                        "type": "boolean",
                        "description": "Analyze the whole ledger instead of only the last window_days days.",
                        "default": False,
                    },
                    "apply_weights": {
                        "type": "boolean",
                        "description": "Persist the ranking-weight proposal to the tuning.jsonc sidecar (NOT user source). User files are never written regardless.",
                        "default": False,
                    },
                },
            },
        ),
        Tool(
            name="get_dependency_graph",
            description="Get the file-level dependency graph for a given file. Traverses import relationships up to 3 hops. Use to understand what a file depends on ('imports'), what depends on it ('importers'), or both. Prerequisite for blast radius analysis. Set cross_repo=true to include cross-repository edges.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "file": {
                        "type": "string",
                        "description": "File path within the repo (e.g. 'src/server.py')"
                    },
                    "direction": {
                        "type": "string",
                        "description": "'imports' (files this file depends on), 'importers' (files that depend on this file), or 'both'",
                        "enum": ["imports", "importers", "both"],
                        "default": "imports"
                    },
                    "depth": {
                        "type": "integer",
                        "description": "Number of hops to traverse (1–3)",
                        "default": 1
                    },
                    "cross_repo": {
                        "type": "boolean",
                        "description": "When true, include cross-repo edges (imports that resolve to packages in other indexed repos). Default: false.",
                        "default": False,
                    },
                },
                "required": ["repo", "file"]
            }
        ),
        Tool(
            name="get_symbol_diff",
            description="Diff symbol sets between two indexed snapshots. Shows added, removed, and changed symbols. Branch workflow: index branch A as repo-main, index branch B as repo-feature, then diff. Compares by (name, kind), so a renamed symbol appears as one removal plus one addition, not a rename.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo_a": {"type": "string", "description": "First repo identifier (the 'before' snapshot)"},
                    "repo_b": {"type": "string", "description": "Second repo identifier (the 'after' snapshot)"},
                },
                "required": ["repo_a", "repo_b"],
            },
        ),
        Tool(
            name="get_class_hierarchy",
            description="Get the full inheritance hierarchy for a class: ancestors (base classes via extends/implements) and descendants (subclasses/implementors). Works across Python, Java, TypeScript, C#, and any language where class signatures contain 'extends' or 'implements'. Bases are resolved from indexed signature text, so a dynamically assigned or generated base class is not found.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/repo or just repo name)"},
                    "class_name": {"type": "string", "description": "Name of the class to analyse"},
                },
                "required": ["repo", "class_name"],
            },
        ),
        Tool(
            name="get_related_symbols",
            description="Find symbols related to a given symbol using heuristic clustering: same-file co-location (weight 3), shared importers (weight 1.5), and name-token overlap (weight 0.5/token). Useful for discovering what else to read when exploring an unfamiliar codebase.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/repo or just repo name)"},
                    "symbol_id": {"type": "string", "description": "ID of the symbol to find relatives for"},
                    "max_results": {"type": "integer", "description": "Maximum results (default 10, max 50)", "default": 10},
                },
                "required": ["repo", "symbol_id"],
            },
        ),
        Tool(
            name="suggest_queries",
            description="Suggest search queries, entry-point files, and index stats. Good first call on an unfamiliar repo — surfaces most-imported files, top keywords, and ready-to-run example queries. Suggestions come from index statistics rather than your task, so treat them as starting points.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/repo or just repo name)"},
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_blast_radius",
            description="Find all files affected by changing a symbol. Returns confirmed files (import + name match) and potential files (import only, e.g. wildcard). Use before renaming or deleting a symbol. Set cross_repo=true to also find consumers in other indexed repos. Set include_source=true to get source snippets at each reference site (fix-ready context in one call). For automated edit plans, use plan_refactoring instead.",
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "symbol": {
                        "type": "string",
                        "description": "Symbol name or ID to analyse (e.g. 'calculateScore' or a full symbol ID)"
                    },
                    "depth": {
                        "type": "integer",
                        "description": "Import hops to traverse (1 = direct importers only, max 3). Default 1.",
                        "default": 1
                    },
                    "include_depth_scores": {
                        "type": "boolean",
                        "description": "When true, adds impact_by_depth (files grouped by hop distance) and per-depth risk scores. overall_risk_score and direct_dependents_count are always included. Default false.",
                        "default": False
                    },
                    "cross_repo": {
                        "type": "boolean",
                        "description": "When true, also find files in other indexed repos that consume this repo's package. Default: false.",
                        "default": False,
                    },
                    "call_depth": {
                        "type": "integer",
                        "description": "When > 0, also find symbols that *call* this symbol (call-level analysis). Returns a callers list alongside the import-level confirmed/potential. Max 3. Default 0 (disabled).",
                        "default": 0,
                    },
                    "max_results": {
                        "type": "integer", "default": 100,
                        "description": "Max rows in the call_depth callers list, nearest first; 0 lists all. caller_count stays the total; callers_truncated says when rows were cut.",
                    },
                    "fqn": {
                        "type": "string",
                        "description": "PHP fully-qualified class name (e.g. 'App\\Models\\User'). Resolves to symbol via PSR-4. Alternative to symbol."
                    },
                    "decorator_filter": {
                        "type": "string",
                        "description": "Optional: filter confirmed results to only those containing symbols with this decorator (case-insensitive substring match)"
                    },
                    "include_source": {
                        "type": "boolean",
                        "description": "When true, each confirmed file includes source_snippets (lines referencing the symbol) and symbols_in_file (nearby symbol signatures). Use for fix-ready context without extra tool calls. Default false.",
                        "default": False,
                    },
                    "source_budget": {
                        "type": "integer",
                        "description": "Max tokens for source snippets across all files (default 8000). Files are prioritized by reference count.",
                        "default": 8000,
                    },
                    "include_decisions": {
                        "type": "boolean",
                        "description": "When true, attach a read-only 'decisions' block: decision-bearing commits (revert/perf/refactor/rename/bugfix) mined from the git history of the focal symbol's file and the confirmed affected files, plus a volatility read ('3 reverts + 2 perf rewrites in 180d — review before changing'). Surfaced from the commit record; nothing is persisted. Default false (spends a few git-log calls).",
                        "default": False,
                    },
                },
                "required": ["repo", "symbol"]
            }
        ),
        Tool(
            name="get_call_hierarchy",
            description=(
                "Who calls this function or method, and what does it call: incoming callers and outgoing callees for a symbol, N levels deep. "
                "Uses AST-derived call detection: callers = symbols in importing files that "
                "mention this name; callees = imported symbols mentioned in this symbol's body. "
                "Useful for understanding how a symbol fits into the call graph before refactoring."
                " Detection is name-based, so same-name symbols in different modules can merge and dynamic dispatch is missed."
                " Only depth-1 rows are direct callers; on a deeper row, `via` names the row it is reached from. `caller_count` counts every depth, `direct_caller_count` depth 1."
                " Each list holds at most max_results rows, nearest first; the counts stay totals and `callers_truncated` / `callees_truncated` say when rows were cut."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "symbol_id": {
                        "type": "string",
                        "description": "Symbol name or full ID to analyse. Use search_symbols to find IDs."
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["callers", "callees", "both"],
                        "description": "'callers' = who calls this symbol; 'callees' = what this symbol calls; 'both' (default).",
                        "default": "both",
                    },
                    "depth": {
                        "type": "integer",
                        "description": "Maximum hops to traverse (1–5). Default 1: the direct callers and callees.",
                        "default": 1,
                    },
                    "max_results": {
                        "type": "integer", "default": 100,
                        "description": "Max rows in each of callers and callees; 0 lists all.",
                    },
                },
                "required": ["repo", "symbol_id"],
            },
        ),
        Tool(
            name="get_impact_preview",
            description=(
                "Show what breaks if a symbol is removed or renamed. "
                "Walks the call graph transitively to find every symbol that calls this one, "
                "returning affected symbols grouped by file with call-chain paths. "
                "Use this before deleting or renaming a symbol to understand full impact. "
                "For a structured caller/callee tree, use get_call_hierarchy instead."
            
                " Walks the same name-matched call graph, so a caller reached only by dynamic dispatch or reflection is missing."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "symbol_id": {
                        "type": "string",
                        "description": "Symbol name or full ID to analyse. Use search_symbols to find IDs."
                    },
                    "include_decisions": {
                        "type": "boolean",
                        "description": "When true, attach a read-only 'decisions' block: decision-bearing commits (revert/perf/refactor/rename/bugfix) mined from the git history of the focal symbol's file and the impacted files, plus a volatility read. Surfaced from the commit record; nothing is persisted. Default false (spends a few git-log calls).",
                        "default": False,
                    },
                },
                "required": ["repo", "symbol_id"],
            },
        ),
        Tool(
            name="get_symbol_provenance",
            description=(
                "Trace a bounded authorship lineage and evolution narrative of a symbol "
                "through available git history. Returns commits touching the symbol (or its file), "
                "classified into semantic categories (creation, bugfix, refactor, feature, perf, "
                "rename, revert, etc.) with extracted commit intent. Includes a human-readable "
                "narrative describing who contributed to its observed evolution. history_coverage reports the selected "
                "query's count cap only; origin is unknown when truncated. Author counts and "
                "evolution statistics describe returned lineage, not complete Git history. "
                "Use before refactoring unfamiliar code to understand the 'why' behind it. "
                "Requires a locally indexed repo (index_folder)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "symbol": {
                        "type": "string",
                        "description": "Symbol name or full ID as returned by search_symbols.",
                    },
                    "max_commits": {
                        "type": "integer",
                        "description": "Maximum commits to analyse (default 25, max 100).",
                        "default": 25,
                    },
                },
                "required": ["repo", "symbol"],
            },
        ),
        Tool(
            name="get_pr_risk_profile",
            description=(
                "How risky is this pull request? A unified risk assessment for all changes between two git refs (branch, PR, "
                "or SHA range). Fuses five signals — blast radius, complexity, churn, test gaps, "
                "and change volume — into a single composite risk_score (0.0–1.0) with actionable "
                "recommendations. Returns the top-5 riskiest changed symbols, untested symbols, "
                "and per-signal breakdowns. Designed for CI gating and code review workflows. "
                "risk_score is null, with unmeasurable_axes, when the blast axis could not be measured; "
                "a CI gate must treat null as a failure, not a pass. "
                "Requires a locally indexed repo (index_folder)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "base_ref": {
                        "type": "string",
                        "description": "Base SHA/ref to compare from. Defaults to the SHA stored at index time.",
                    },
                    "head_ref": {
                        "type": "string",
                        "description": "Head SHA/ref to compare to (default 'HEAD').",
                        "default": "HEAD",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Churn look-back window in days (default 90).",
                        "default": 90,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_dependency_cycles",
            description=(
                "Detect circular import chains in a repository. "
                "Returns every strongly-connected component (set of files that mutually import "
                "each other, directly or transitively). Run this to identify architectural "
                "problems before a refactor, or to understand why a module is hard to test in isolation."
            
                " Detects cycles in the file-level import graph only; it says nothing about call-level or runtime cycles."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_coupling_metrics",
            description=(
                "How coupled is this module: afferent coupling (Ca), efferent coupling (Ce), and instability score "
                "for a file/module. Ca = files that import this module (dependents). "
                "Ce = files this module imports (dependencies). "
                "Instability I = Ce/(Ca+Ce): 0 = stable, 1 = unstable. "
                "Use to identify fragile modules and guide refactoring priorities."
            
                " Counts import edges only, so a module coupled through configuration, strings, or dependency injection reads as stable."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "module_path": {
                        "type": "string",
                        "description": "File path within the repo (e.g. 'src/utils.py')"
                    },
                },
                "required": ["repo", "module_path"],
            },
        ),
        Tool(
            name="get_layer_violations",
            description=(
                "Check whether imports respect declared architectural layer boundaries. "
                "Reports every import that crosses a forbidden layer boundary. "
                "Layer rules can be passed directly or defined in .jcodemunch.jsonc under "
                "'architecture.layers'. Use to enforce clean architecture and detect "
                "dependency-direction violations (e.g. API layer importing DB layer directly)."
            
                " Files that match no declared layer are skipped, so coverage depends on your layer rules."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)"
                    },
                    "rules": {
                        "type": "array",
                        "description": (
                            "Layer definitions. Each entry: {name, paths: [...], may_not_import: [...]}. "
                            "If omitted, reads from .jcodemunch.jsonc architecture.layers."
                        ),
                        "items": {"type": "object"},
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="check_rename_safe",
            description=(
                "Check whether renaming a symbol to a new name would cause name collisions. "
                "Scans the symbol's own file and every file that imports it, "
                "looking for an existing symbol with the proposed new name. "
                "Returns safe=true when no collisions are found, and safe=null with `unresolvable` "
                "when the import graph could not reach the symbol's file, so its users went unchecked. "
                "Run this before any rename/refactor to avoid silent breakage. "
                "For a full rename plan with edits, use plan_refactoring."
            
                " Scoped to the symbol's own file and its importers; a collision in a file that uses the name without importing it is not detected."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "symbol_id": {
                        "type": "string",
                        "description": (
                            "Symbol ID to rename (e.g. 'src/utils.py::helper#function'). "
                            "Bare name accepted when unambiguous."
                        ),
                    },
                    "new_name": {
                        "type": "string",
                        "description": "Proposed new symbol name (not a full ID, just the name).",
                    },
                },
                "required": ["repo", "symbol_id", "new_name"],
            },
        ),
        Tool(
            name="check_delete_safe",
            description=(
                "Is it safe to delete this function, class or symbol? Combines find_importers "
                "(cross-repo), check_references, find_dead_code confidence, runtime evidence "
                "(Phase 7 traces when available), and entry-point heuristics into a single verdict + "
                "one-line recommended_action. Verdict tiers: safe_to_delete / test_coverage_only / "
                "internal_only / internal_uses_blocking / external_uses_blocking / file_import_only / cross_repo_blocking "
                "/ runtime_observed / scip_referenced / entry_point / corpus_inadequate / "
                "name_not_searchable / dynamic_import_boundary. Top-5 blockers ranked by severity. Read-only — "
                "never mutates the codebase. "
                "ALREADY CONSULTED, do not re-run to confirm this verdict: find_dead_code, "
                "find_importers, check_references. "
                "Response carries `stop_rule.terminal`: true means no further jcodemunch call "
                "changes this verdict, so stop checking and decide. It does NOT mean safe — a "
                "blocking verdict is terminal too. When false, `stop_rule.would_change_verdict` "
                "names the specific action that would move it."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier"},
                    "symbol": {
                        "type": "string",
                        "description": "Symbol ID or name to evaluate for deletion safety.",
                    },
                    "cross_repo": {
                        "type": "boolean",
                        "description": "Include other indexed repos in the analysis (default true).",
                        "default": True,
                    },
                    "include_runtime": {
                        "type": "boolean",
                        "description": "Consult runtime_calls for production evidence (default true).",
                        "default": True,
                    },
                },
                "required": ["repo", "symbol"],
            },
        ),
        Tool(
            name="check_edit_safe",
            description=(
                "Is it safe to edit or change this function, class or symbol? Where check_delete_safe asks "
                "who breaks if it disappears, this asks what your regression risk is if you modify it "
                "and what you must preserve. Fuses signature impact (external/cross-repo importers), "
                "cyclomatic complexity, test-coverage presence, and runtime traffic into a single "
                "verdict + one-line recommended_action. Verdict tiers: safe_to_edit / untested / "
                "complexity_risk / signature_impact / runtime_critical / dynamic_import_boundary / file_import_only. "
                "Top-5 blockers ranked by "
                "severity. Read-only — never mutates the codebase. "
                "ALREADY CONSULTED, do not re-run to confirm this verdict: find_importers, "
                "check_references. "
                "Response carries `stop_rule.terminal`: true means no further jcodemunch call "
                "changes this verdict, so stop checking and decide. It does NOT mean safe — a "
                "blocking verdict is terminal too. When false, `stop_rule.would_change_verdict` "
                "names the specific action that would move it."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier"},
                    "symbol": {
                        "type": "string",
                        "description": "Symbol ID or name to evaluate for edit safety.",
                    },
                    "cross_repo": {
                        "type": "boolean",
                        "description": "Include other indexed repos in the analysis (default true).",
                        "default": True,
                    },
                    "include_runtime": {
                        "type": "boolean",
                        "description": "Consult runtime_calls for production evidence (default true).",
                        "default": True,
                    },
                },
                "required": ["repo", "symbol"],
            },
        ),
        Tool(
            name="find_implementations",
            description=(
                "Find concrete implementations of an interface, abstract class, or method. "
                "Multi-source resolution with confidence scoring: SCIP/LSP evidence (1.0), AST class "
                "hierarchy (0.85), duck-typed name match (0.65), decorator handler (0.45) — declared "
                "priors; _meta.confidence_provenance states each channel's basis and measured "
                "precision/recall. "
                "Classifies each impl (subclass_override / interface_impl / duck_typed / "
                "decorator_handler / subclass), ranks by PageRank × byte_length, attaches "
                "differs_by breakdown. Optional cross_repo=true surfaces impls in other indexed "
                "repos via the package registry."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier"},
                    "symbol": {
                        "type": "string",
                        "description": "Symbol ID or name of the interface/abstract/method to analyse.",
                    },
                    "relationship_kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional whitelist: subclass_override, interface_impl, duck_typed, "
                            "decorator_handler, subclass. Defaults to all."
                        ),
                    },
                    "include_subclasses": {
                        "type": "boolean",
                        "description": "Walk class hierarchy for class-kind targets (default true).",
                        "default": True,
                    },
                    "cross_repo": {
                        "type": "boolean",
                        "description": "Also search other indexed repos via the package registry (default false).",
                        "default": False,
                    },
                    "rank_by_importance": {
                        "type": "boolean",
                        "description": "Sort by confidence then PageRank × byte_length (default true).",
                        "default": True,
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Cap on returned implementations (default 50).",
                        "default": 50,
                    },
                    "token_budget": {
                        "type": "integer",
                        "description": "Token budget, counted at a flat 50 tokens per implementation (default 4000). Full replies measured about 2x that count.",
                        "default": 4000,
                    },
                },
                "required": ["repo", "symbol"],
            },
        ),
        Tool(
            name="plan_refactoring",
            description=(
                "Generate edit-ready refactoring instructions for renaming, moving, extracting, or "
                "changing the signature of a symbol. Returns {old_text, new_text} blocks for every "
                "affected file — directly compatible with Edit tool. Handles import rewrites, "
                "collision detection, new file generation, and multi-file coordination. "
                "Use BEFORE executing any multi-file refactoring to get a complete edit plan in one call."
            
                " Returns a plan only and never writes a file. Apply the returned blocks yourself, then re-index."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "symbol": {
                        "type": "string",
                        "description": (
                            "Symbol name or ID to refactor. For extract, comma-separated list "
                            "(e.g. 'helper,process_data')."
                        ),
                    },
                    "refactor_type": {
                        "type": "string",
                        "enum": ["rename", "move", "extract", "signature"],
                        "description": "Type of refactoring to plan.",
                    },
                    "new_name": {
                        "type": "string",
                        "description": "New name for rename operations.",
                    },
                    "new_file": {
                        "type": "string",
                        "description": "Destination file path for move/extract operations.",
                    },
                    "new_signature": {
                        "type": "string",
                        "description": "New function signature (e.g. 'foo(x, y, z=0)').",
                    },
                    "depth": {
                        "type": "integer",
                        "description": "Import hops to traverse (1-3, default 2).",
                        "default": 2,
                    },
                },
                "required": ["repo", "symbol", "refactor_type"],
            },
        ),
        Tool(
            name="get_dead_code_v2",
            description=(
                "Find likely-dead functions and methods using three independent evidence signals: "
                "(1) the symbol's file is not reachable from any entry point via the import graph "
                "(filename heuristic + package.json main/module/exports/bin), "
                "(2) no indexed symbol calls this symbol in the call graph, "
                "(3) the symbol name is not re-exported from any __init__ or barrel file "
                "(recursively follows CJS `module.exports = require(...)` and ES `export * from`). "
                "Each result includes a confidence score (0.33 = 1 signal, 0.67 = 2 signals, 1.0 = all 3). "
                "More reliable than single-signal dead-code detection. "
                "Use min_confidence=0.67 for high-confidence results only. "
                "v1.80.7+ — `max_results` (default 100) caps response size; "
                "`file_pattern` scopes analysis to a glob like `src/**`."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "min_confidence": {
                        "type": "number",
                        "description": "Minimum confidence threshold 0.0–1.0 (default 0.5 = at least 2/3 signals).",
                        "default": 0.5,
                    },
                    "include_tests": {
                        "type": "boolean",
                        "description": "Include test files in analysis (default false).",
                        "default": False,
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Cap on returned dead symbols (default 100, 0 = unlimited). _meta.truncated + _meta.total_matches flag when capped.",
                        "default": 100,
                        "minimum": 0,
                    },
                    "file_pattern": {
                        "type": "string",
                        "description": "Optional glob (e.g. `src/**`, `*.py`) — only scopes the RESULTS, not the population the signals are measured over.",
                    },
                    "degeneracy_cutoff": {
                        "type": "number",
                        "description": "Advanced. Fire rate at or above which a signal is treated as a constant and gets no vote (default 0.90; must be >0.5 and <=1.0). Pass 1.0 for pre-1.108.231 volume.",
                        "default": 0.90,
                        "exclusiveMinimum": 0.5,
                        "maximum": 1.0,
                    },
                    "entry_point_patterns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Glob patterns for files to treat as live roots, for frameworks the filename heuristic cannot see (e.g. 'handlers/*.py' for AWS Lambda, 'route.ts' for Next.js App Router). Matched with fnmatch against the repo-relative path AND against the bare filename, so 'route.ts' catches the file at any depth. NOTE: '**' is NOT recursive here — 'handlers/**/*.py' will not match 'handlers/h.py'. Use 'handlers/*.py' for one level, or a bare filename to match anywhere. Same matcher as find_dead_code.",
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_extraction_candidates",
            description=(
                "Identify functions in a file that are good candidates for extraction to a shared module. "
                "A candidate must have high cyclomatic complexity (doing a lot) AND "
                "be called from multiple other files (already implicitly shared). "
                "Results are ranked by score = complexity × caller_file_count. "
                "Requires re-indexing with jcodemunch-mcp >= 1.16 to populate complexity data."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "file_path": {
                        "type": "string",
                        "description": "Relative file path within the repo (e.g. 'src/utils.py').",
                    },
                    "min_complexity": {
                        "type": "integer",
                        "description": "Minimum cyclomatic complexity threshold (default 5).",
                        "default": 5,
                    },
                    "min_callers": {
                        "type": "integer",
                        "description": "Minimum number of distinct caller files (default 2).",
                        "default": 2,
                    },
                },
                "required": ["repo", "file_path"],
            },
        ),
        Tool(
            name="get_symbol_complexity",
            description=(
                "Return cyclomatic complexity, nesting depth, and parameter count for a single symbol. "
                "Complexity data is stored at index time (requires jcodemunch-mcp >= 1.16 / INDEX_VERSION 7). "
                "assessment field: 'low' (1-4), 'medium' (5-10), 'high' (11+). "
                "Re-index the repo if all metrics show 0 (pre-1.16 index)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "symbol_id": {
                        "type": "string",
                        "description": "Full symbol ID as returned by search_symbols or get_file_outline.",
                    },
                },
                "required": ["repo", "symbol_id"],
            },
        ),
        Tool(
            name="get_churn_rate",
            description=(
                "Return git churn metrics for a file or symbol: commit count, unique authors, "
                "first_seen date, last_modified date, and churn_per_week over a configurable window. "
                "assessment: 'stable' (<=1/week), 'active' (<=3/week), 'volatile' (>3/week). "
                "Incomplete or unknown windows include body-level git_history; counts are lower bounds. "
                "Requires a locally indexed repo (index_folder); GitHub-indexed repos are not supported."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "target": {
                        "type": "string",
                        "description": "Relative file path (e.g. 'src/utils.py') or a full symbol ID.",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Look-back window in days (default 90).",
                        "default": 90,
                    },
                },
                "required": ["repo", "target"],
            },
        ),
        Tool(
            name="get_delivery_metrics",
            description=(
                "How much change stuck (was not reverted or reworked)? A cost-per-outcome read on a codebase — how much "
                "AI spend produced durable change over a window, not raw commit or token "
                "volume. "
                "Quantify durable-change delivery over a window: of the non-merge commits "
                "in the last window_days, how many landed and stuck (commits_durable) vs were "
                "reverted or re-touched within rework_horizon_days (churn-back). commits_durable "
                "is the honest numerator for a cost-per-outcome ratio — divide AI spend over the "
                "same window by it to show how much got done for how little, instead of rewarding "
                "raw activity. Hub files co-touched by most commits (CHANGELOG, version, a "
                "monolithic dispatch module) are excluded from the rework signal (auditable via "
                "_meta.hub_files_excluded). Durability is trailing: commits inside the horizon are "
                "flagged commits_provisional (not yet settled). Diagnostic trend, not a score to "
                "chase. Requires a locally indexed repo (index_folder); GitHub-indexed repos are "
                "not supported."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "window_days": {
                        "type": "integer",
                        "description": "Look-back window in days (default 30).",
                        "default": 30,
                    },
                    "rework_horizon_days": {
                        "type": "integer",
                        "description": "Days within which a re-touch counts as churn-back; also "
                                       "defines the provisional tail (default 14).",
                        "default": 14,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_parity_map",
            description=(
                "Use when migrating or porting code from one tree or repo to another and "
                "you need to know what's already moved, what silently diverged, and what's "
                "still unported. "
                "Map migration/port parity between a SOURCE symbol tree and a TARGET tree "
                "(two subpaths of one repo, or two repos). For each source function/method/class "
                "it reports: ported (equivalent counterpart exists), ported_diverged (counterpart "
                "exists but its signature/body drifted — the failure a name-only check reports as "
                "done), unported (no counterpart), orphaned (unported and no migrated caller — a "
                "possible intentional drop), or added (target-only surface). Rename-aware: a "
                "ported-and-renamed symbol is matched by structural+behavioral similarity, not a "
                "false unported+added pair. When include_port_plan is set, the unported symbols are "
                "ordered by the source dependency graph (leaves first) with cycles grouped, each "
                "carrying unblocked + blocking_deps. Read-only and plan-only: it never edits or "
                "ports anything. parity_pct is a labelled estimate."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "source_repo": {
                        "type": "string",
                        "description": "Repo id of the tree being ported FROM.",
                    },
                    "target_repo": {
                        "type": "string",
                        "description": "Repo id of the tree being ported TO (may equal source_repo).",
                    },
                    "source_path": {
                        "type": "string",
                        "description": "Optional subtree within source_repo (file-path prefix).",
                    },
                    "target_path": {
                        "type": "string",
                        "description": "Optional subtree within target_repo (file-path prefix).",
                    },
                    "match_threshold": {
                        "type": "number",
                        "description": "Similarity floor (0-1) for rename matching (default 0.75).",
                        "default": 0.75,
                    },
                    "divergence": {
                        "type": "string",
                        "description": "Divergence policy: 'signature' (default), 'signature+body', "
                                       "or 'name_only' (presence only, no divergence check).",
                        "enum": ["signature", "signature+body", "name_only"],
                        "default": "signature",
                    },
                    "rename": {
                        "type": "boolean",
                        "description": "Match renamed symbols by similarity (default true). "
                                       "Auto-disabled past the pair budget on very large scopes.",
                        "default": True,
                    },
                    "include_port_plan": {
                        "type": "boolean",
                        "description": "Emit the dependency-ordered plan over unported symbols.",
                        "default": True,
                    },
                },
                "required": ["source_repo", "target_repo"],
            },
        ),
        Tool(
            name="get_decorator_census",
            description=(
                "Where is every decorator? A repo-wide census of decorators / annotations / attributes: '"
                "@app.route / @Injectable / @pytest.fixture / [Serializable], and how many?' in one "
                "read-only call. Cross-language by construction (aggregates the decorators the index "
                "stored on each symbol). Forms are NORMALIZED (leading @, call-arguments, and [] "
                "brackets stripped) so @app.route('/a') and @app.route('/b') count under one bucket "
                "instead of scattering; each bucket keeps the distinct raw_forms it collapsed, a "
                "per-decorator symbol-kind breakdown, and a file count. Filter by name_filter "
                "(substring on the normalized name), scope_path (subtree), or kind; include_sites "
                "lists the exact decorated symbols. Pairs with get_signal_chains / get_endpoint_impact "
                "(this surfaces the decorator surface; those resolve what it wires together)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "name_filter": {
                        "type": "string",
                        "description": "Case-insensitive substring on the normalized decorator "
                                       "name (e.g. 'route', 'fixture', 'inject').",
                    },
                    "scope_path": {
                        "type": "string",
                        "description": "Optional subtree prefix (file-path) to restrict the census.",
                    },
                    "kind": {
                        "type": "string",
                        "description": "Optional symbol-kind filter (function/method/class/...).",
                    },
                    "include_sites": {
                        "type": "boolean",
                        "description": "List the decorated symbols per bucket (capped at max_sites_per).",
                        "default": False,
                    },
                    "max_decorators": {
                        "type": "integer",
                        "description": "Cap on histogram rows (default 100).",
                        "default": 100,
                    },
                    "max_sites_per": {
                        "type": "integer",
                        "description": "Cap on sites listed per decorator when include_sites (default 50).",
                        "default": 50,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_architecture_metrics",
            description=(
                "How modular is this codebase: structural concentration, dependency depth, and modularity in one read-only "
                "call, over the file import graph. concentration: Gini coefficient (0 even -> 1 "
                "hoarded) over per-file symbol count, size, fan-in (importers), and fan-out "
                "(imports) + the top concentrators — answers 'is complexity/coupling piling up in "
                "a few files?' which a hotspot list (the peaks) can't. depth: longest dependency "
                "chain + level distribution (Lakos levelization) over the cycle-condensed DAG. "
                "modularity: cluster count + the hidden coupling a Design Structure Matrix "
                "highlights (back-edges = cycle-participating import edges) without the NxN matrix. "
                "Does not duplicate get_layer_violations (specific violations) or "
                "get_dependency_cycles (the cycles); does not touch the health-radar composite."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "top_n": {
                        "type": "integer",
                        "description": "Number of top concentrators to list per Gini metric (default 10).",
                        "default": 10,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_hotspots",
            description=(
                "Where is the riskiest code: the top-N highest-risk symbols ranked by hotspot score = "
                "cyclomatic_complexity x log(1 + commits_last_N_days). "
                "Identifies code that is both complex and frequently changed — the highest "
                "bug-introduction risk in the codebase. Methodology matches CodeScene/Adam Tornhill. "
                "Requires jcodemunch-mcp >= 1.16 for complexity data and a locally indexed repo for churn."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "top_n": {
                        "type": "integer",
                        "description": "Number of results to return (default 20).",
                        "default": 20,
                    },
                    "days": {
                        "type": "integer",
                        "description": "Churn look-back window in days (default 90).",
                        "default": 90,
                    },
                    "min_complexity": {
                        "type": "integer",
                        "description": "Minimum cyclomatic complexity to include (default 2).",
                        "default": 2,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_repo_health",
            description=(
                "Return a one-call triage snapshot of the entire repository: symbol counts, "
                "dead code %, average cyclomatic complexity, top 5 hotspots, dependency cycle count, "
                "and unstable module count. "
                "Designed to be the first tool called in any new session — one call gives a complete "
                "picture to guide follow-up analysis."
            
                " The dead-code percentage is a heuristic estimate, and the hotspot ranking needs local git history."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Churn look-back window for hotspot calculation (default 90).",
                        "default": 90,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_untested_symbols",
            description=(
                "Find functions and methods with no evidence of being exercised by any test file. "
                "Uses import-graph reachability + name matching (AST call_references first, "
                "then a read of the test file that skips imports, and in Python comments and strings "
                "too; where a file's imports cannot be read, every mention counts). "
                "Returns symbols classified as 'unreached' "
                "(no test file imports the source file) or 'imported_not_called' (test imports the "
                "module but no test references this specific function). "
                "This is heuristic reachability, NOT runtime coverage — it answers 'does any test "
                "reference this symbol?' rather than 'what % of lines are covered.' "
                "Use after get_repo_health for a deeper quality picture."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "file_pattern": {
                        "type": "string",
                        "description": "Optional glob to narrow which source files are analysed (e.g. 'src/**/*.py').",
                    },
                    "min_confidence": {
                        "type": "number",
                        "description": "Minimum confidence to include (0.0–1.0, default 0.5).",
                        "default": 0.5,
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Cap on returned symbols (default 100).",
                        "default": 100,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="search_ast",
            description=(
                "Cross-language AST pattern matching. Finds structural code patterns "
                "across all 70+ indexed languages using a single query — no need to know "
                "language-specific AST node types. Two modes: (1) preset anti-patterns "
                "(empty_catch, bare_except, deeply_nested, nested_loops, god_function, "
                "eval_exec, hardcoded_secret, todo_fixme, magic_number, reassigned_param), "
                "or (2) custom mini-DSL (call:*.unwrap, string:/password/i, comment:/TODO/i, "
                "nesting:5+, loops:3+, lines:80+). Use category='all' to run every preset "
                "at once, or category='security'/'error_handling'/'complexity'/'performance'/"
                "'maintenance' for a focused scan. Every match is attributed to its enclosing "
                "indexed symbol with complexity metadata. Requires a locally indexed repo."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "pattern": {
                        "type": "string",
                        "description": (
                            "Preset name (empty_catch, bare_except, deeply_nested, nested_loops, "
                            "god_function, eval_exec, hardcoded_secret, todo_fixme, magic_number, "
                            "reassigned_param) or custom query (call:NAME, string:/REGEX/i, "
                            "comment:/REGEX/i, nesting:N+, loops:N+, lines:N+). "
                            "Mutually exclusive with category."
                        ),
                    },
                    "category": {
                        "type": "string",
                        "description": (
                            "Run all presets in a category: security, error_handling, "
                            "complexity, performance, maintenance, or all."
                        ),
                    },
                    "language": {
                        "type": "string",
                        "description": "Restrict scan to one language (e.g. 'python', 'typescript').",
                    },
                    "file_pattern": {
                        "type": "string",
                        "description": "Glob filter on file paths (e.g. 'src/**/*.py').",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Cap on total matches returned (default 50).",
                        "default": 50,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_symbol_importance",
            description=(
                "Return the most architecturally important symbols in a repo, ranked by "
                "PageRank or in-degree centrality on the import graph. Useful for "
                "orientation: surfaces the symbols that most of the codebase depends on. "
                "New tool: use after indexing to understand repo architecture at a glance."
            
                " Ranks at most top_n symbols (default 20) over the import graph, so a symbol reached only dynamically scores zero."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/repo or just repo name)"},
                    "top_n": {"type": "integer", "description": "Number of top symbols to return (default 20, max 200)", "default": 20},
                    "algorithm": {
                        "type": "string",
                        "enum": ["pagerank", "degree"],
                        "description": "'pagerank' (default) = full PageRank on import graph; 'degree' = simple in-degree count (faster).",
                        "default": "pagerank",
                    },
                    "scope": {"type": "string", "description": "Limit to a subdirectory prefix (e.g. 'src/core')"},
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="find_similar_symbols",
            description=(
                "Find clusters of similar functions/methods/classes — consolidation candidates. "
                "Blends three signals: semantic (embedding cosine when embed_repo has run), "
                "structural (signature-token Jaccard + size ratio), and behavioral (callee-set Jaccard). "
                "Runs union-find clustering, classifies each cluster (near_duplicate / similar_logic / "
                "parallel_implementation), picks a canonical symbol per cluster (highest PageRank), "
                "and surfaces 'differs_by' breakdowns so an agent can recommend keep-this/replace-those. "
                "Pre-filters via BM25 inverted index — sub-N^2 on large repos. Degrades gracefully "
                "without embeddings (mode='structural'). Skip tests/dunders/generated files by default."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/repo or just repo name)"},
                    "threshold": {
                        "type": "number",
                        "description": "Minimum combined similarity to form a cluster edge (0.0–1.0). Default 0.80.",
                        "default": 0.80,
                    },
                    "min_size": {
                        "type": "integer",
                        "description": "Minimum byte_length per symbol (default 30; filters out getters/wrappers).",
                        "default": 30,
                    },
                    "max_clusters": {
                        "type": "integer",
                        "description": "Cap on clusters returned (default 25).",
                        "default": 25,
                    },
                    "include_tests": {
                        "type": "boolean",
                        "description": "When False (default), test files are skipped — tests intentionally share shapes.",
                        "default": False,
                    },
                    "scope": {
                        "type": "string",
                        "description": "Optional glob to limit to a subdirectory (e.g. 'src/core/*').",
                    },
                    "include_kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Symbol kind whitelist. Defaults to ['function', 'method', 'class'].",
                    },
                    "semantic_weight": {
                        "type": "number",
                        "description": "Embedding weight when embeddings are present (0.0–1.0). Default 0.6.",
                        "default": 0.6,
                    },
                    "token_budget": {
                        "type": "integer",
                        "description": "Token budget for each cluster's signature and member ids (default 4000). Verdicts, scores and locations come on top and are not counted.",
                        "default": 4000,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_repo_map",
            description=(
                "Query-less, token-budgeted, signature-level overview of a repository. "
                "Groups symbols by file, ranks files by PageRank on the import graph, and "
                "greedy-packs signatures (not bodies) under token_budget. Designed for "
                "cold-start orientation — 'I just cloned this repo, what matters here?'. "
                "Pair with get_tectonic_map (module topology) "
                "and get_ranked_context (query-driven) once you know what to ask for."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/repo or just repo name)"},
                    "token_budget": {
                        "type": "integer",
                        "description": "Token budget for the signatures in the map (default 2048). Names, paths and ranks come on top; full replies measured about 3x to 5x the budget.",
                        "default": 2048,
                    },
                    "scope": {
                        "type": "string",
                        "description": "Optional glob to limit to a subdirectory (e.g. 'src/core/*').",
                    },
                    "max_per_file": {
                        "type": "integer",
                        "description": "Max signatures emitted per file (default 5, capped at 50).",
                        "default": 5,
                    },
                    "include_kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of symbol kinds to restrict results (e.g. ['class', 'function']).",
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="find_dead_code",
            description=(
                "Find dead code — files and symbols with zero importers and no entry-point role. "
                "Uses the import graph to identify unreachable code. Returns confidence scores "
                "(1.0 = provably unreachable, 0.7 = all importers are themselves dead). "
                "Set granularity='file' for file-level results only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/repo or just repo name)"},
                    "granularity": {
                        "type": "string",
                        "enum": ["symbol", "file"],
                        "description": "'symbol' (default) returns dead symbols; 'file' returns dead files only.",
                        "default": "symbol",
                    },
                    "min_confidence": {
                        "type": "number",
                        "description": "Minimum confidence threshold 0.0–1.0. Default 0.8. Use 1.0 for provably unreachable only.",
                        "default": 0.8,
                    },
                    "include_tests": {
                        "type": "boolean",
                        "description": "Treat test files as live roots (default false — test files are excluded from dead code candidates).",
                        "default": False,
                    },
                    "entry_point_patterns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Additional glob patterns to treat as live roots (e.g. 'cli/*.py', 'scripts/*').",
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_ranked_context",
            description=(
                # ⚠ Trimmed 2026-09-02 to recover core_compact headroom (103
                # tokens -> 77, ceiling 4,000 standing at 3,998).
                # ⚠⚠ Chosen because it is NOT one of the six byte-pinned
                # counter-surface tools. The three fattest core descriptions --
                # jcodemunch_guide, announce_model, set_tool_tier -- are all in
                # that set, so trimming any of them moves the counter prefix
                # too, and that surface is the default for new installs. One
                # prefix moving is the cost; two was avoidable.
                # What went: "Truncates at token_budget", which restated "packs
                # greedily until token_budget is exhausted" in the same
                # paragraph; the algorithm names, which no caller chooses on
                # (`sort_by`'s own description carries them); and the casing
                # list, which the pinning rule implies.
                "Assemble the best-fit context for a query within a token budget: ranks "
                "symbols by relevance and/or centrality, loads source for the top "
                "candidates, and packs greedily until the budget is exhausted. Exact "
                "symbol names in the query are pinned ahead of the ranking, so include "
                "identifiers verbatim. Use when you want the best N tokens of context "
                "for a task without naming exact symbols."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier (owner/repo or just repo name)"},
                    "query": {"type": "string", "description": "Natural language or identifier describing the task (max 500 chars)"},
                    "token_budget": {
                        "type": "integer",
                        "description": "Token budget for the source text of the returned symbols (default 4000). Names, paths and scores come on top; full replies measured about 2x to 3x the budget.",
                        "default": 4000,
                    },
                    "strategy": {
                        "type": "string",
                        "enum": ["combined", "bm25", "centrality"],
                        "description": (
                            "'combined' (default) = BM25 + PageRank weighted sum. "
                            "'bm25' = pure text relevance. "
                            "'centrality' = PageRank only, filtered to query-matching symbols."
                        ),
                        "default": "combined",
                    },
                    "include_kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of symbol kinds to restrict results (e.g. ['class', 'function']).",
                    },
                    "scope": {
                        "type": "string",
                        "description": "Optional glob pattern to limit search to a subdirectory (e.g. 'src/core/*').",
                    },
                    "fusion": {
                        "type": "boolean",
                        "description": "Enable multi-signal fusion (Weighted Reciprocal Rank) for ranking. Combines lexical, structural, and identity channels.",
                        "default": False,
                    },
                    "compress": {
                        "type": "boolean",
                        "description": "Keystone-protected structural compression: prune low-signal lines from oversized bodies so more relevant symbols fit the budget (control-flow/returns/signatures always kept). Model-free; pruned items carry source_pruned + line counts. Default False.",
                        "default": False,
                    },
                    "receipt": {
                        "type": "boolean",
                        "description": _RECEIPT_ARG_DESCRIPTION,
                        "default": False,
                    },
                },
                "required": ["repo", "query"],
            },
        ),
        Tool(
            name="assemble_task_context",
            description=(
                "Gather the context for a task in one call. Classifies it as "
                "explore/debug/refactor/extend/audit/review intent, runs the right sub-tools, "
                "returns one source-attributed capsule, its entries packed to fit token_budget; "
                "see intent_detected."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier"},
                    "task": {
                        "type": "string",
                        "description": "Natural-language task description. Anchors auto-extracted from task text.",
                    },
                    "symbols": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional anchor symbol IDs or names; auto-extracted from task when omitted.",
                    },
                    "intent": {
                        "type": "string",
                        "enum": ["explore", "debug", "refactor", "extend", "audit", "review"],
                        "description": "Optional override; auto-detected from task when omitted.",
                    },
                    "token_budget": {
                        "type": "integer",
                        "description": "Token budget for the capsule's entries (default 8000). Intent, stage lists and totals come on top; full replies measured about 1.2x to 1.7x the counted tokens.",
                        "default": 8000,
                    },
                    "include": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional whitelist of stages to run (e.g. ['anchor', 'blast', 'runtime']).",
                    },
                    "cross_repo": {
                        "type": "boolean",
                        "description": "When True, layer cross-repo signals (default false).",
                        "default": False,
                    },
                },
                "required": ["repo", "task"],
            },
        ),
        Tool(
            name="get_changed_symbols",
            description=(
                "Map a git diff to affected symbols: given two commits, returns which symbols "
                "were added, removed, modified, or renamed. Useful after merging a PR to answer "
                "'what actually changed?' for code review or regression triage. "
                "Requires a locally indexed repo (index_folder). "
                "Defaults to comparing current HEAD against the SHA stored at index time."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository identifier — must be locally indexed with index_folder"},
                    "since_sha": {
                        "type": "string",
                        "description": "Compare from this git SHA or ref. Defaults to the SHA stored at index time.",
                    },
                    "until_sha": {
                        "type": "string",
                        "description": "Compare to this git SHA or ref (default 'HEAD').",
                        "default": "HEAD",
                    },
                    "include_blast_radius": {
                        "type": "boolean",
                        "description": "Also return downstream importers (blast radius) for each changed symbol (default false).",
                        "default": False,
                    },
                    "max_blast_depth": {
                        "type": "integer",
                        "description": "Hop limit when include_blast_radius=true (default 3, max 5).",
                        "default": 3,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="embed_repo",
            description=(
                "Precompute and cache symbol embeddings for semantic search. "
                "Optional warm-up: search_symbols with semantic=true lazily embeds missing "
                "symbols on first use, but embed_repo warms the cache upfront so the first "
                "semantic query returns immediately. "
                + _PROVIDER_HINT
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "batch_size": {
                        "type": "integer",
                        "description": "Symbols per embedding batch (default 50).",
                        "default": 50,
                    },
                    "force": {
                        "type": "boolean",
                        "description": "Recompute all embeddings even if they already exist (default false).",
                        "default": False,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_cross_repo_map",
            description=(
                "Return which indexed repos depend on which other indexed repos at the package level. "
                "Shows the full cross-repository dependency map based on package names extracted from "
                "manifest files (pyproject.toml, package.json, go.mod, Cargo.toml, etc.). "
                "Use to visualize how your indexed repos are interconnected. "
                "Pass repo to filter to a single repo's perspective."
            
                " Edges come from package names in manifest files, so a path or git dependency with no manifest entry is invisible."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Optional repo ID to filter. If omitted, returns the full cross-repo map.",
                    },
                },
            },
        ),
        Tool(
            name="get_group_contracts",
            description=(
                "Which APIs do these repos share? Surfaces the de-facto API contracts across a group of indexed repos. Walks each "
                "member's named imports, resolves them to symbols in other members via the package "
                "registry, and classifies each shared symbol into one of four verdict tiers: "
                "'de_facto_api' (used by ≥min_importers external repos), 'leaky_internal' (underscore-"
                "prefixed or in _internal/ but imported externally — architecture violation), "
                "'dead_contract' (declared public but unused externally; opt-in), 'version_skew' "
                "(same name imported via multiple specifier roots — coordination risk). Attaches "
                "stability score (churn-weighted), runtime hits (when traces have been ingested), and optional "
                "last_breaking_change: a best-effort commit-subject heuristic selecting the first dated "
                "refactor/rename/revert/feature row in returned newest-first get_symbol_provenance lineage. "
                "Omitted when none qualifies; single-line symbols may include file-level context. Pairs with get_cross_repo_map: "
                "that gives the repo-level edge graph; this zooms in to the symbol-level surface."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repos": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of indexed repo IDs (owner/name or bare names). Must be ≥2.",
                    },
                    "min_importers": {
                        "type": "integer",
                        "description": "Minimum distinct external repo importers to surface a contract (default 2).",
                        "default": 2,
                    },
                    "include_internal": {
                        "type": "boolean",
                        "description": "Surface leaky_internal contracts (architecture violations). Default true.",
                        "default": True,
                    },
                    "include_dead_contracts": {
                        "type": "boolean",
                        "description": "Surface public symbols with zero external importers. Default false.",
                        "default": False,
                    },
                    "classify": {
                        "type": "boolean",
                        "description": "Attach verdict tier per contract. Default true.",
                        "default": True,
                    },
                    "churn_days": {
                        "type": "integer",
                        "description": "Window for stability scoring (default 90).",
                        "default": 90,
                    },
                    "max_contracts": {
                        "type": "integer",
                        "description": "Cap on returned contracts (default 50).",
                        "default": 50,
                    },
                    "token_budget": {
                        "type": "integer",
                        "description": "Token budget, counted at a flat 70 tokens per contract (default 4000). Full replies measured about 1.2x to 2.4x that count.",
                        "default": 4000,
                    },
                },
                "required": ["repos"],
            },
        ),
        Tool(
            name="get_tectonic_map",
            description=(
                "What are the real modules of this codebase? Discovers the logical module topology by fusing three coupling signals: "
                "structural (import edges), behavioral (shared lowercased imported names and import-specifier stems), and temporal "
                "(git co-churn). Returns tectonic plates (auto-detected file clusters), each with "
                "an anchor file, cohesion score, inter-plate coupling, and drifters (files whose "
                "directory doesn't match their logical module). Detects nexus plates (god-module risk: "
                "coupled to ≥4 other plates). No k parameter; plate count emerges from the topology. "
                "Use to find hidden module boundaries, misplaced files, and architectural drift."
            
                " Reports evidence_filtering with size caps, largest groups, and upper-cap exclusion counts "
                "for successfully evaluated channels. Unavailable temporal evidence omits its numeric facts. "
                "The temporal signal needs local git history; without it plates use structure and behavior only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Git co-churn look-back window in days (default 90)",
                        "default": 90,
                    },
                    "min_plate_size": {
                        "type": "integer",
                        "description": "Minimum files per plate to include; smaller groups go to isolated_files (default 2)",
                        "default": 2,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_signal_chains",
            description=(
                "Discover how external signals (HTTP requests, CLI commands, scheduled tasks, events) "
                "propagate through the codebase via the call graph. Each signal chain traces a path "
                "from a gateway (entry point) through its callees to leaf symbols. "
                "Two modes: (1) Discovery — omit symbol to map all chains with orphan detection; "
                "(2) Lookup — pass a symbol name/ID to find which user-facing chains it participates in "
                "(e.g. 'validate_email sits on POST /api/users and cli:import-users'). "
                "Detects gateways from route decorators (Flask/FastAPI/Spring/NestJS/ASP.NET), "
                "CLI commands (@click, @app.command), task queues (@celery, @dramatiq), event handlers, "
                "and standard entry points (main.py, __main__.py). "
                "Use before refactoring to understand which user-facing behaviors depend on a symbol."
            
                " Traces at most max_depth hops (default 5) and recognises only the listed gateway patterns, so a custom framework's entry points are missed."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "symbol": {
                        "type": "string",
                        "description": "Symbol name or ID for lookup mode. When provided, returns only chains containing that symbol. Omit for discovery mode (all chains).",
                    },
                    "kind": {
                        "type": "string",
                        "description": "Filter gateways by kind: http, cli, event, task, main, test.",
                        "enum": ["http", "cli", "event", "task", "main", "test"],
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "BFS depth limit per chain (1–8, default 5).",
                        "default": 5,
                    },
                    "include_tests": {
                        "type": "boolean",
                        "description": "Include test_* functions as gateways (default false).",
                        "default": False,
                    },
                    "include_flow_edges": {
                        "type": "boolean",
                        "description": (
                            "Resolve framework flow edges the call graph is blind to (default true). "
                            "String-dispatched handlers (Django path()/re_path(), Express "
                            "router.get(path, handler), Flask add_url_rule, Rails to:) surface as http "
                            "gateways even with no route decorator, and templates a chain renders "
                            "(render/render_template/res.render/view) attach as a per-chain 'views' list. "
                            "Set false for pure call-graph behavior."
                        ),
                        "default": True,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="get_endpoint_impact",
            description=(
                "Endpoint-centric impact analysis: 'what breaks if I change this HTTP endpoint?' "
                "Given an endpoint (method + URL, e.g. 'GET /users') or a handler symbol, returns "
                "the handler plus what changing it affects — importing files + callers (blast radius) "
                "and any templates it renders. Read-only. Resolves string-dispatch routes "
                "(Django/Express/Flask/Rails) and decorator routes (Flask/FastAPI/Spring) by their "
                "local path; for prefix-composed FastAPI (APIRouter prefix) or Spring class-level "
                "mappings whose full URL isn't resolved yet, pass handler_symbol_id instead."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "endpoint": {
                        "type": "string",
                        "description": "HTTP endpoint to analyse, e.g. 'GET /users' or '/users' (verb optional). One of endpoint / handler_symbol_id is required.",
                    },
                    "handler_symbol_id": {
                        "type": "string",
                        "description": "Analyse a handler symbol directly instead of by URL (use for prefixed routes whose full path isn't resolved).",
                    },
                    "depth": {
                        "type": "integer",
                        "description": "Import hops for blast radius (1 = direct importers; max 3).",
                        "default": 1,
                    },
                    "call_depth": {
                        "type": "integer",
                        "description": "Call-graph hops for caller detection (0 disables; max 3).",
                        "default": 2,
                    },
                    "max_results": {
                        "type": "integer", "default": 100,
                        "description": "Max rows in each impact's callers list, nearest first; 0 lists all. caller_count stays the total; callers_truncated says when rows were cut.",
                    },
                    "include_infra": {
                        "type": "boolean",
                        "description": "Attach per-impact infra links: env vars / compose services / Dockerfiles / CI jobs / scripts whose project-intel cross-references land in the endpoint's blast-radius files (downstream), plus what exposes the app (compose ports, K8s Service/Ingress; precision host_port unless an Ingress path rule names the route). File-granular evidence.",
                        "default": False,
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="render_diagram",
            description=(
                "Render any graph-producing tool's output as rich, annotated Mermaid markup. "
                "Pass the raw output dict from get_call_hierarchy, get_signal_chains, "
                "get_tectonic_map, get_dependency_cycles, get_impact_preview, "
                "get_blast_radius, or get_dependency_graph. Auto-detects the source tool "
                "and picks the optimal diagram type: flowchart TD (call hierarchy, blast radius), "
                "flowchart BT (impact preview), flowchart LR (tectonic plates, dependency graph, "
                "cycles), or sequenceDiagram (signal chains). Encodes metadata as visual signals: "
                "edge colors for resolution confidence, node shapes for symbol kind, subgraph "
                "grouping by file/plate/depth, risk heat coloring. Themes: 'flow' (blue/purple "
                "depth gradient), 'risk' (red/yellow/green heat), 'minimal' (monochrome). "
                "Smart pruning keeps output under max_nodes."
            
                " Prunes to max_nodes (default 80), so a large graph renders partially. It reads the dict you pass and never queries the index."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "source": {
                        "type": "object",
                        "description": "Raw output dict from any supported graph-producing tool.",
                    },
                    "theme": {
                        "type": "string",
                        "enum": ["flow", "risk", "minimal"],
                        "description": "Visual theme: 'flow' (architecture), 'risk' (impact), 'minimal' (docs). Default: flow.",
                        "default": "flow",
                    },
                    "max_nodes": {
                        "type": "integer",
                        "description": "Maximum nodes before smart pruning (default 80, range 10–200).",
                        "default": 80,
                    },
                    **({
                        "open_in_viewer": {
                            "type": "boolean",
                            "description": (
                                "When true, also open the rendered mermaid in the local mmd-viewer. "
                                "The HTML file is written under <index_storage>/temp/mermaid/. "
                                "Non-fatal: if the viewer is missing, mermaid is returned anyway."
                            ),
                            "default": False,
                        },
                    } if config_module.get("render_diagram_viewer_enabled", False) else {}),
                },
                "required": ["source"],
            },
        ),
        Tool(
            name="get_project_intel",
            description=(
                "Auto-discover and parse non-code knowledge files (Dockerfiles, CI configs, "
                "docker-compose, K8s manifests, .env templates, Makefiles, package.json scripts) "
                "and cross-reference them to indexed code symbols. Returns structured intelligence "
                "grouped by category: infra, ci, config, deps, api, data. "
                "For categories already in the index (OpenAPI, Terraform, GraphQL, Protobuf, dbt), "
                "pulls from the index directly. Requires a local index (index_folder)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or display name).",
                    },
                    "category": {
                        "type": "string",
                        "description": "Category to return: all, infra, ci, config, deps, api, data.",
                        "default": "all",
                        "enum": ["all", "infra", "ci", "config", "deps", "api", "data"],
                    },
                    "scope_path": {
                        "type": "string",
                        "description": "Optional subpath (relative to source_root) to restrict intel discovery to a single workspace member — e.g. 'packages/api'. When omitted, the whole repo is scanned. Use `list_workspaces` to enumerate the available members. Cross-references still consult the global index so a package's container still resolves against repo-level code.",
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="list_workspaces",
            description=(
                "Enumerate monorepo workspace members for an indexed repo. Detects "
                "pnpm (pnpm-workspace.yaml), yarn/npm (package.json workspaces), "
                "turborepo (turbo.json), lerna (lerna.json), rush (rush.json), "
                "Go (go.work), and Cargo ([workspace] members). Returns "
                "[{path, package_name, manager}, ...] plus an `is_monorepo` flag "
                "and the list of managers that contributed. Use the returned "
                "`path` values as the `scope_path` argument on get_project_intel "
                "to retrieve per-package intel (Dockerfile / CI / deps) instead of "
                "the repo-wide aggregate."
            
                " Detects only the listed layouts; any other workspace arrangement returns is_monorepo=false."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or display name).",
                    },
                },
                "required": ["repo"],
            },
        ),
        Tool(
            name="winnow_symbols",
            description=(
                "Run a multi-axis constraint query against the index in a single round trip. "
                "Accepts an ordered list of criteria (AND) intersecting signals no other tool "
                "composes: kind, language, name (regex), file glob, cyclomatic complexity, "
                "decorator, direct call references, summary/docstring text, and git churn. "
                "Survivors are ranked by importance (PageRank, default), complexity, churn, "
                "or name. When churn is requested, returned churn counts and churn ranking use the largest effective "
                "churn-criterion window, or 90 days without churn criteria. "
                "Use for questions like 'complex untested functions that call db.Exec' "
                "or 'deprecated methods still churning in the last 30 days' — cases that would "
                "otherwise require 4-5 separate calls and client-side merging."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository identifier (owner/repo or just repo name)",
                    },
                    "criteria": {
                        "type": "array",
                        "description": (
                            "Ordered list of filters. Each item is {axis, op, value}. "
                            "Supported axes: kind (in/eq), language (in/eq), name (eq/matches), "
                            "file (matches - glob), complexity (>,<,>=,<=,==), decorator (contains), "
                            "calls (contains - matches call_references), summary (contains), "
                            "churn (>,<,>=,<=,== with optional window_days, default 90). "
                            "All criteria must match (AND)."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "axis": {"type": "string"},
                                "op": {"type": "string"},
                                "value": {},
                                "window_days": {
                                    "type": "integer",
                                    "description": "Only used when axis='churn'. This criterion's days of git history to scan (default 90).",
                                },
                            },
                            "required": ["axis", "op", "value"],
                        },
                    },
                    "rank_by": {
                        "type": "string",
                        "enum": ["importance", "complexity", "churn", "name"],
                        "default": "importance",
                        "description": "Ranking axis for survivors.",
                    },
                    "order": {
                        "type": "string",
                        "enum": ["asc", "desc"],
                        "default": "desc",
                    },
                    "max_results": {
                        "type": "integer",
                        "default": 20,
                        "description": "Hard cap on returned results.",
                    },
                },
                "required": ["repo", "criteria"],
            },
        ),
        # --- Runtime tier-switch tools (always force-included below) ---------
        Tool(
            name="set_tool_tier",
            description=(
                "Explicit tier override for the current session. "
                "Narrows or widens the exposed tool list to 'core' / 'standard' / 'full'. "
                "Prefer plan_turn(model=...) for routine per-task use; use "
                "set_tool_tier only for an explicit override (e.g. escalate to "
                "'full' after a capability-gated failure). A narrowing that costs "
                "more than it saves is refused."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "tier": {
                        "type": "string",
                        "enum": ["core", "standard", "full"],
                    },
                },
                "required": ["tier"],
            },
        ),
        Tool(
            name="announce_model",
            description=(
                "Agent self-reports its active model identifier. Server resolves to a "
                "tier via model_tier_map (fuzzy: normalize → exact → glob → substring "
                "→ '*' → 'full') and narrows the exposed tool list accordingly. "
                "Idempotent: a second call with the same model is a cheap no-op. "
                "Prefer calling plan_turn(model=...) for routine per-task use; use "
                "announce_model as a fallback when plan_turn is not appropriate for "
                "the current task."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "model": {"type": "string", "description": "Your active model identifier, e.g. 'claude-haiku-4-5'."},
                },
                "required": ["model"],
            },
        ),
        Tool(
            name="jcodemunch_guide",
            description=(
                "Return the version-current CLAUDE.md / AGENT.md policy snippet for "
                "jcodemunch-mcp — the same text produced by `jcodemunch-mcp claude-md "
                "--generate`. Lets an agent keep a one-line CLAUDE.md (e.g. \"Call "
                "jcodemunch_guide and strictly follow its instructions.\") instead of "
                "pasting a static snippet that drifts from the installed version. "
                "Idempotent, no repo context required. Matches the active tool "
                "surface, tier and disabled_tools — list 'jcodemunch_guide' in "
                "disabled_tools to hide it."
            ),
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
    ]
    # --- The Counter: register the front door + capture the raw catalog ------
    all_tools = all_tools + _counter_front_door_tools()
    global _RAW_CATALOG, _DECLARED_ARG_KEYS
    _RAW_CATALOG = list(all_tools)
    # Snapshot the DECLARED argument surface here, before the compact-schemas
    # strip below. `compact_schemas` pops rarely-used params out of the published
    # schema while "the underlying handler still accepts them"
    # (_COMPACT_STRIP_PARAMS), and it pops them out of the same dicts _RAW_CATALOG
    # holds — so building the argument contract from that catalog afterwards made
    # a hidden-but-honored param look like a caller mistake, which downgrades the
    # verdict and costs a well-formed call its absence evidence. Exactly the
    # `suppress_meta` bug from v1.108.177, one layer down. Key sets are frozen
    # values, so this snapshot cannot be mutated by the strip.
    _DECLARED_ARG_KEYS = {
        t.name: frozenset(props)
        for t in all_tools
        if isinstance((props := (t.inputSchema or {}).get("properties")), dict) and props
    }
    # The declared schema of every param the compact strip can hide, taken from
    # the same pre-strip catalog, so coercion keeps their types (see
    # `_COMPACT_HIDDEN_PROPS`). Rebuilt here on every build, never accumulated.
    _COMPACT_HIDDEN_PROPS.clear()
    for t in all_tools:
        props = (t.inputSchema or {}).get("properties")
        hide = _COMPACT_STRIP_PARAMS.get(t.name)
        if isinstance(props, dict) and hide:
            kept = {p: dict(props[p]) for p in hide if isinstance(props.get(p), dict)}
            if kept:
                _COMPACT_HIDDEN_PROPS[t.name] = kept
    surface = surface_override or _effective_surface()
    if surface == "counter":
        # Collapse to the front door + always-present controls. Tier filtering
        # is intentionally bypassed: 'counter' is the surface choice itself.
        keep = _COUNTER_FRONT_DOOR | _ALWAYS_PRESENT_TOOLS
        tools = [t for t in all_tools if t.name in keep]
        _apply_description_overrides(tools)
        return _apply_always_load(_apply_readonly_annotations(tools), surface)
    # Non-counter surfaces keep existing behavior byte-for-byte: the front-door
    # tools stay hidden (still callable via call_tool), so 'full' and the
    # existing tiers are unchanged on upgrade.
    all_tools = [t for t in all_tools if t.name not in _COUNTER_FRONT_DOOR]
    # Start with a mutable copy for filtering.
    tools = list(all_tools)
    # --- Profile filtering ---------------------------------------------------
    profile = profile_override or _effective_profile()
    allowed = _resolve_tier_bundle(profile)
    if allowed is not None:
        tools = [t for t in tools if t.name in allowed]

    # Filter out disabled tools. _UNDISABLEABLE_TOOLS (runtime tier controls)
    # are never removed by default — disabling them would lock the user out of
    # switching tiers in-session. Other meta tools (jcodemunch_guide) honor
    # disabled_tools. Users who set `allow_disabling_tier_controls=true` opt
    # out of the safety net (issue #299) — useful for tool-cap budgets.
    disabled = config_module.get("disabled_tools", [])
    allow_disable_tier = config_module.get("allow_disabling_tier_controls", False)
    protected = frozenset() if allow_disable_tier else _UNDISABLEABLE_TOOLS
    if disabled:
        disabled_set = set(disabled) - protected
        if disabled_set:
            tools = [t for t in tools if t.name not in disabled_set]

    # Re-add tier-survivors that weren't disabled. Anything in
    # _ALWAYS_PRESENT_TOOLS but explicitly in disabled_tools stays hidden.
    disabled_set = set(disabled) if disabled else set()
    present_names = {t.name for t in tools}
    missing = _ALWAYS_PRESENT_TOOLS - present_names - (disabled_set - protected)
    if missing:
        tools.extend(t for t in all_tools if t.name in missing)

    # announce_model does nothing while adaptive_tiering is off (the default):
    # `_apply_model_announcement` returns the current tier unchanged. A tool
    # that is published and does nothing is paid for on every request of a
    # session that loads the tool list, so it is published only when the flag
    # is on. It stays callable, so an old instruction that calls it still gets
    # its answer. The counter surface returned above is unchanged: its six
    # tools are byte-pinned (tests/test_counter_surface_stability.py).
    if not config_module.get("adaptive_tiering", False):
        tools = [t for t in tools if t.name != "announce_model"]

    # SQL gating: auto-disable search_columns when SQL not in languages
    languages = config_module.get("languages")
    if languages is not None and "sql" not in languages:
        tools = [t for t in tools if t.name != "search_columns"]

    # --- Compact schemas: strip rarely-used params ---------------------------
    if config_module.get("compact_schemas", True):
        for tool in tools:
            if not isinstance(tool.inputSchema, dict):
                continue
            props = tool.inputSchema.get("properties")
            if not props:
                continue
            strip_set = _COMPACT_STRIP_PARAMS.get(tool.name)
            if strip_set:
                for param in strip_set:
                    props.pop(param, None)
            for param in _COMPACT_STRIP_DESCRIPTIONS.get(tool.name, ()):
                pschema = props.get(param)
                if isinstance(pschema, dict) and "description" in pschema:
                    props[param] = {k: v for k, v in pschema.items() if k != "description"}
            # Demote large mechanical enums to free-string filters (capability
            # preserved; the tool accepts any string for these params).
            for param in _COMPACT_DEMOTE_ENUM_PARAMS:
                pschema = props.get(param)
                if isinstance(pschema, dict) and "enum" in pschema:
                    props[param] = {k: v for k, v in pschema.items() if k != "enum"}

    # Merge descriptions from config (runs after disabled_tools filter)
    _apply_description_overrides(tools)

    return _apply_always_load(_apply_readonly_annotations(tools), surface)


def _apply_description_overrides(tools: list) -> None:
    """Apply description overrides from config to tool schemas."""
    descriptions = config_module.get_descriptions()
    if not descriptions:
        return

    shared = descriptions.get("_shared", {})

    for tool in tools:
        raw = descriptions.get(tool.name)
        if raw is None:
            tool_desc: dict = {}
        elif isinstance(raw, str):
            # Flat format: "tool_name": "description" → override tool description only
            tool.description = raw
            tool_desc = {}
        else:
            tool_desc = raw

        # Nested format: override tool-level description via "_tool" key
        # "_tool": "" means "use hardcoded minimal base only" (empty string override)
        if "_tool" in tool_desc:
            tool.description = tool_desc["_tool"]

        # Override parameter descriptions (applies even if only _shared is set)
        if isinstance(tool.inputSchema, dict):
            props = tool.inputSchema.get("properties", {})
            for param_name, param_schema in props.items():
                if not isinstance(param_schema, dict):
                    continue
                # Tool-specific override takes precedence over _shared
                # Empty string means "use hardcoded minimal base only"
                desc_override = tool_desc.get(param_name)
                if desc_override is None:
                    desc_override = shared.get(param_name)
                if desc_override is not None:
                    props[param_name] = {**param_schema, "description": desc_override}


@server.list_resources()
async def list_resources() -> list[Resource]:
    """Advertise the runtime identity resource (munch.runtime.identity/v1, #371)
    plus any session-finalized canonical handoffs (jcodemunch.handoff/v1, #374)."""
    _signal_handshake()
    resources = [
        Resource(
            uri=runtime_identity.IDENTITY_URI,
            name="runtime-identity",
            description=(
                "Process provenance for this server instance "
                f"({runtime_identity.IDENTITY_SCHEMA}): product, version, "
                "transport, pid, OS-derived process_start, per-process "
                "instance_id, build digest (null with a reason on a source install), "
                "optional launch_id echo. Read-only, no side effects."
            ),
            mimeType="application/json",
        )
    ]
    from . import handoff as _handoff
    for row in _handoff.list_handoff_resources():
        resources.append(
            Resource(
                uri=row["uri"],
                name=row["name"],
                description=row["description"],
                mimeType=_handoff.HANDOFF_CONTENT_TYPE,
            )
        )
    # Evidence receipts (jcodemunch.evidence/v1, #377 phase 2). A resource, not a
    # tool: the tool-schema budget is a real constraint, and a receipt is read on
    # demand by a client that wants the body rather than shipped inside every
    # response.
    from .evidence import receipts as _receipts
    for row in _receipts.list_evidence_resources():
        resources.append(
            Resource(
                uri=row["uri"],
                name=row["name"],
                description=row["description"],
                mimeType=_receipts.EVIDENCE_CONTENT_TYPE,
            )
        )
    return resources


@server.read_resource()
async def read_resource(uri) -> "list[ReadResourceContents]":
    _signal_handshake()
    if str(uri) == runtime_identity.IDENTITY_URI:
        return [
            ReadResourceContents(
                content=runtime_identity.identity_json(),
                mime_type="application/json",
            )
        ]
    from . import handoff as _handoff
    rec = _handoff.handoff_for_uri(str(uri))
    if rec is not None:
        return [
            ReadResourceContents(
                content=rec["body"],
                mime_type=_handoff.HANDOFF_CONTENT_TYPE,
            )
        ]
    from .evidence import receipts as _receipts
    if str(uri).startswith(_receipts.EVIDENCE_URI_PREFIX):
        envelope = _receipts.evidence_for_uri(str(uri))
        if envelope is not None:
            return [
                ReadResourceContents(
                    # Deterministic: repeated reads of one receipt are
                    # byte-identical. A proof that renders differently on the
                    # second read is not a proof.
                    content=_receipts.envelope_json(envelope),
                    mime_type=_receipts.EVIDENCE_CONTENT_TYPE,
                )
            ]
        # Name the failure rather than collapsing every miss into "unknown".
        _envelope, _why = _receipts.lookup(str(uri))
        raise ValueError(f"Evidence receipt not available ({_why}): {uri}")
    raise ValueError(f"Unknown resource: {uri}")


_WORKFLOW_PROMPT_TEXT = """\
# jcodemunch-mcp — Workflow Guide

Use these tools where an index is the cheaper route: relationships, impact, and
symbol lookup in a large repository. On a small repository the built-in Grep/Read/Glob
are usually cheaper for finding and reading code.

## Step-by-step

1. **list_repos** — check if the project is already indexed.
   - If not found, run **index_folder** (local) or **index_repo** (GitHub URL).

2. **search_symbols** — find functions, classes, methods by name or description.
   - Use `detail_level: "full"` to get source inline, or follow up with **get_symbol_source**.

3. **get_context_bundle** — get symbol source + its imports in one call.

4. **search_text** — fall back to full-text / regex search for string literals or comments.

5. **get_file_outline** — list all symbols in a file without reading the whole thing.

## Claude Code deferred-tool note

jcodemunch tools may appear as *deferred* in your system-reminder. Call **ToolSearch** with
a query like `"list repos"` or `"search symbols"` to load the full schema before use.
Set `discovery_hint: false` in config.jsonc to suppress the reminder in tool descriptions.
"""

_EXPLORE_PROMPT_TEXT = """\
# Explore — Build a mental model of an unfamiliar repo

Goal: Onboard to a repo you've never seen before.

1. **list_repos** → check if indexed. If not, run **index_folder** (local) or **index_repo** (GitHub).
2. **get_repo_outline** → directory structure, languages, most-imported files, most-central symbols (PageRank).
3. **get_repo_health** → dead code %, avg complexity, hotspots, dependency cycles, unstable modules.
4. **get_file_outline** on the 2–3 most-central files → understand the core.
5. **get_class_hierarchy** → inheritance structure (if OOP codebase).
6. **get_dependency_graph** on the entry point file (`direction="importers"`, `depth=2`) → what depends on the core.
7. **search_symbols** with `sort_by="centrality"` → find the most important symbols across the repo.
"""

_ASSESS_PROMPT_TEXT = """\
# Assess — Pre-merge impact analysis

Goal: Understand the blast radius of a change before merging.

**Quick path** (one call): **get_pr_risk_profile** → unified risk score fusing blast radius, \
complexity, churn, test gaps, and change volume. Includes actionable recommendations.

**Deep path** (manual drill-down):
1. **get_changed_symbols** → map the git diff to added/removed/modified/renamed symbols.
2. **get_blast_radius** on each changed file → depth-scored transitive impact + `has_test_reach` per file.
3. **get_impact_preview** on key changed symbols → "what breaks?" analysis.
4. **get_symbol_provenance** on unfamiliar symbols → understand why the code exists before changing it.
5. **check_rename_safe** if any symbols were renamed → verify no broken refs.
6. **get_untested_symbols** on affected files → flag unreached symbols in the blast radius.
7. **get_coupling_metrics** on changed files → check if the change increases coupling.
8. **get_dependency_cycles** → check if the change introduces new cycles.
9. **search_ast** with `category='security'` on changed files → catch hardcoded secrets or dynamic code execution in the diff.
"""

_TRIAGE_PROMPT_TEXT = """\
# Triage — Diagnose a repo's code quality

Goal: Get a complete health picture in one guided session.

1. **get_repo_health** → one-call snapshot (dead code %, complexity, hotspots, cycles, unstable modules).
2. **find_dead_code** with `min_confidence=0.8` → high-confidence dead code candidates for removal.
3. **get_untested_symbols** → functions with no test-file reachability.
4. **get_dependency_cycles** → full cycle list with file paths.
5. **get_hotspots** with `top_n=10`, `days=90` → highest-risk symbols by complexity × churn.
6. **get_layer_violations** → architectural boundary violations.
7. **get_extraction_candidates** → functions that should be refactored out.
8. **get_coupling_metrics** on hotspot files → instability analysis.
9. **search_ast** with `category='all'` → sweep for anti-patterns (empty catches, god functions, magic numbers, etc.).
"""

_TRACE_PROMPT_TEXT = """\
# Trace — Investigate a bug through the call graph

Goal: Follow a suspected bug from symptom to root cause.

1. **search_symbols** for the function name or error message keyword.
2. **get_symbol_source** on the suspect symbol → read the implementation.
3. **get_call_hierarchy** with `direction="callers"` → who calls this? Raise `depth` only to follow a chain further.
4. **get_call_hierarchy** with `direction="callees"` → what does it call?
5. **get_context_bundle** on the suspect symbol → full source + imports in one call.
6. **find_references** for the symbol name → all files that reference it.
7. **get_blast_radius** on the suspect file → what else could be affected?
8. **get_symbol_diff** if a recent change is suspected → compare current vs. previous version.
"""


@server.list_prompts()
async def list_prompts() -> list[Prompt]:
    """Return available workflow guidance prompts."""
    _signal_handshake()
    return [
        Prompt(
            name="workflow",
            description="Step-by-step guide for using jcodemunch-mcp tools in Claude Code.",
        ),
        Prompt(
            name="explore",
            description="Build a mental model of an unfamiliar repo.",
        ),
        Prompt(
            name="assess",
            description="Pre-merge impact analysis — blast radius, reachability, coupling.",
        ),
        Prompt(
            name="triage",
            description="Diagnose a repo's code quality — dead code, hotspots, cycles.",
        ),
        Prompt(
            name="trace",
            description="Investigate a bug through the call graph from symptom to root cause.",
        ),
    ]


_PROMPT_MAP: dict[str, tuple[str, str]] = {
    "workflow": (_WORKFLOW_PROMPT_TEXT, "jcodemunch-mcp workflow guide for Claude Code."),
    "explore": (_EXPLORE_PROMPT_TEXT, "Explore — build a mental model of an unfamiliar repo."),
    "assess": (_ASSESS_PROMPT_TEXT, "Assess — pre-merge impact analysis."),
    "triage": (_TRIAGE_PROMPT_TEXT, "Triage — diagnose a repo's code quality."),
    "trace": (_TRACE_PROMPT_TEXT, "Trace — investigate a bug through the call graph."),
}


@server.get_prompt()
async def get_prompt(name: str, arguments: dict | None = None) -> GetPromptResult:
    """Return the requested prompt content."""
    _signal_handshake()
    entry = _PROMPT_MAP.get(name)
    if entry is None:
        raise ValueError(f"Unknown prompt: {name}")
    text, description = entry
    return GetPromptResult(
        description=description,
        messages=[
            PromptMessage(
                role="user",
                content=TextContent(type="text", text=text),
            )
        ],
    )


# Tools excluded from auto-watch (no folder target, meta-only, or file-path arg)
_AUTO_WATCH_EXCLUDED = frozenset({
    "list_repos",
    "get_session_stats",
    "get_session_context",
    "get_session_snapshot",
    "index_file",  # path arg is a file path, not a folder; requires repo already indexed
    "analyze_perf",
    "tune_weights",
    "check_embedding_drift",
})

# Tools that index their own `path` argument, so the pre-dispatch hook must not
# index it too (#384, fixed v1.108.189). These are DEFERRED, not excluded: the
# folder is still registered for watching, just AFTER the tool runs and without
# a second indexing pass.
#
# Excluding them outright was the obvious alternative and was rejected — it
# silently removes auto-start-watching from the single most natural way a user
# would ask for a folder to be watched, which is a behaviour removal under the
# 1.x zero-surprise contract. Dropping only the redundant `ensure_indexed` was
# rejected too: the watch task's own initial index would then race the tool's
# index on the same `indexwrite` lock (60s waits), which is plausibly worse than
# the duplicate work it replaces. Deferring avoids both — by the time the watch
# task starts, the tool's index is on disk and there is nothing left to race.
_AUTO_WATCH_DEFERRED = frozenset({
    "index_folder",
})


def _get_source_root(repo: str, storage_path: Optional[str]) -> Optional[str]:
    """Resolve repo ID to folder path using IndexStore public API.

    Returns None if the repo is not indexed.
    """
    # Parse owner/name from repo ID (format: "owner/name" or "local/name-hash")
    parts = repo.split("/", 1)
    if len(parts) != 2:
        return None
    owner, name = parts

    try:
        from .storage import IndexStore
        store = IndexStore(base_path=storage_path)
        return store.get_source_root(owner, name)
    except Exception:
        logger.debug("Failed to resolve source_root for %s", repo, exc_info=True)
        return None


async def _auto_watch_if_needed(
    name: str, arguments: dict, storage_path: Optional[str]
) -> Optional[str]:
    """Auto-watch hook: ensure unwatched repos are indexed before tool execution.

    Hook fires BEFORE tool dispatch to ensure the tool runs against fresh data.

    Returns a folder path when the registration has been DEFERRED to after the
    tool runs (#384) — the caller must hand it to ``_auto_watch_after_tool``.
    Returns None in every other case, including every pre-v1.108.189 path.
    """
    global _watcher_manager

    # Check if watcher is running and auto-watch is enabled
    if _watcher_manager is None:
        return None

    if not config_module.get("watch", False):
        return None

    # Check if tool is excluded
    if name in _AUTO_WATCH_EXCLUDED:
        return None

    # Extract folder from arguments
    folder: Optional[str] = None

    # Path-based tools
    if "path" in arguments:
        try:
            folder = str(Path(arguments["path"]).expanduser().resolve())
        except Exception:
            pass

    # Repo-based tools
    if not folder and "repo" in arguments:
        repo = arguments["repo"]
        if repo:
            folder = _get_source_root(repo, storage_path)

    if not folder:
        return None

    # Check if already watched
    if _watcher_manager.is_watched(folder):
        return None

    # The tool about to run indexes this exact folder itself. Do nothing now;
    # register the watch afterwards, against the index the tool produces (#384).
    if name in _AUTO_WATCH_DEFERRED:
        return folder

    # Index ONCE, then adopt that index (v1.108.191).
    #
    # Both arms of this used to index twice. The takeover arm started a watch
    # task (whose own initial index runs as a concurrent asyncio task) and THEN
    # awaited ensure_indexed on the same folder, putting two writers on the
    # `indexwrite` lock where every acquire waits up to 60s. The fall-through
    # arm awaited ensure_indexed and then called add_folder, whose watch task
    # walked the same tree a second time -- serialized, so not a race, but a
    # redundant full walk on EVERY eager auto-watch, not just index_folder.
    #
    # ensure_indexed is the one to keep: it is awaited (so the tool runs against
    # fresh data, which is this hook's whole purpose) and it is race-safe via
    # the manager's _pending coordination. The watch tasks' initial index is the
    # redundant one, so it is skipped and the caller's index is adopted.
    #
    # Ordering matters: ensure_indexed must complete BEFORE any watch task
    # starts, or the task builds its hash cache from an index that is about to
    # be rewritten underneath it.
    try:
        await _watcher_manager.ensure_indexed(folder)

        # record_index_ready stays False on this path: ensure_indexed already
        # wrote the real reindex record, and the watch task must not overwrite
        # it with a synthetic one.
        maybe_takeover = getattr(_watcher_manager, "maybe_takeover", None)
        if maybe_takeover is not None:
            result = await maybe_takeover(folder, skip_initial_index=True)
            if result.get("status") in {"started", "already_watched"}:
                logger.debug("Auto-watch: indexed, took over %s", folder)
                return None

        await _watcher_manager.add_folder(folder, skip_initial_index=True)
        logger.debug("Auto-watch: indexed and watching %s", folder)
    except Exception:
        logger.debug("Auto-watch failed for %s", folder, exc_info=True)
    return None


async def _auto_watch_after_tool(folder: str) -> None:
    """Register a deferred auto-watch after the indexing tool has run (#384).

    Runs no index of its own: the tool that just completed is what made the
    index current, so a second pass here would be the exact duplication this
    deferral exists to remove.
    """
    global _watcher_manager

    if _watcher_manager is None:
        return
    if _watcher_manager.is_watched(folder):
        return

    try:
        # Standby takeover still applies — another process may hold the lock.
        # Unlike the eager path this does NOT call ensure_indexed afterwards.
        #
        # v1.108.190 (#388, @Bortlesboat): the takeover branch has to skip the
        # initial index too. v1.108.189 covered add_folder and left this path
        # doing a full pass over the tree the tool had just indexed, so the
        # double index survived for exactly the case where another process had
        # been watching the folder. Caught by their independent fix for #384.
        maybe_takeover = getattr(_watcher_manager, "maybe_takeover", None)
        if maybe_takeover is not None:
            result = await maybe_takeover(
                folder, skip_initial_index=True, record_index_ready=True,
            )
            if result.get("status") in {"started", "already_watched"}:
                logger.debug("Auto-watch (deferred): took over %s", folder)
                return

        # record_index_ready=True: the index_folder tool indexes but writes no
        # reindex record, so get_watch_status learns nothing unless the watcher
        # records readiness on its behalf.
        await _watcher_manager.add_folder(
            folder, skip_initial_index=True, record_index_ready=True,
        )
        logger.debug("Auto-watch (deferred): watching %s without reindex", folder)
    except Exception:
        logger.debug("Deferred auto-watch failed for %s", folder, exc_info=True)


# --- Turn-economy steering (v1.108.158) --------------------------------------
# Measured driver (2026-07-22 benchmark-harness run): exploration sessions hop
# search -> outline -> source 2-3x more than a raw baseline, and each MCP round
# trip re-drags the cached context. The one-call openers (get_ranked_context /
# assemble_task_context) existed but no session used them. Steering is
# ADVISORY only: terse, bounded to one nudge per session, never alters dispatch.
_STEER_HOP_TOOLS = frozenset({
    "search_symbols", "search_text", "get_file_outline", "get_symbol_source",
})
_STEER_BUNDLE_TOOLS = frozenset({
    "get_ranked_context", "assemble_task_context", "get_context_bundle", "plan_turn",
})
_STEER_NUDGE_AT = 3
_steer_state: dict = {"hops": 0, "bundles": 0, "nudged": False, "repos": []}


def _steer_note_call(name: str, arguments: dict, result) -> None:
    """Record hop/bundle traffic + resolved repo ids (process == session)."""
    if name in _STEER_HOP_TOOLS:
        _steer_state["hops"] += 1
    elif name in _STEER_BUNDLE_TOOLS:
        _steer_state["bundles"] += 1
    repo = None
    if name == "resolve_repo" and isinstance(result, dict):
        repo = result.get("repo")
    elif isinstance(arguments, dict):
        repo = arguments.get("repo")
    if isinstance(repo, str) and repo and repo not in _steer_state["repos"] and len(_steer_state["repos"]) < 5:
        _steer_state["repos"].append(repo)


def _steer_hint_due(name: str, result) -> bool:
    """One-time advisory: ≥N hop calls, zero bundle calls, on a search response."""
    return (
        name in ("search_symbols", "search_text")
        and isinstance(result, dict)
        and "error" not in result
        and not _steer_state["nudged"]
        and _steer_state["bundles"] == 0
        and _steer_state["hops"] >= _STEER_NUDGE_AT
    )


# Cap on ids listed in the _meta.already_delivered advisory (the count is exact;
# the list is a sample so a broad re-search can't flood the envelope).
_DELIVERY_ANNOTATE_MAX = 20


def _delivery_est_tokens(source) -> int:
    """Bytes/4 of a delivered body — the same scale as the savings meter."""
    return len(source) // 4 if isinstance(source, str) else 0


def _delivery_entries(name: str, result):
    """Yield ``(symbol_id, est_tokens, full_source)`` for a tool response.

    Full-source deliveries are where the bytes are; signature/summary rows are
    recorded so a repeat is still reported, but never priced as redundant
    (docs/prd-cue-anchored-delivery.md §7 Q3).

    Deliberately separate from the ``note_served`` calls above: that record is
    what the handoff contract (#374/#377) attests evidence_refs against, and
    broadening it would change what a handoff can cite.
    """
    if not isinstance(result, dict) or "error" in result:
        return

    def _entry(e: dict):
        sid = e.get("symbol_id") or e.get("id")
        if not sid:
            return None
        src = e.get("source")
        return sid, _delivery_est_tokens(src), bool(src)

    if name == "search_symbols":
        rows = result.get("results", [])
    elif name == "get_ranked_context":
        rows = result.get("context_items", [])
    elif name in ("get_symbol_source", "get_context_bundle"):
        # Both are shape-follows-input: a single id returns a flat object, a
        # batch returns {"symbols": [...]}.
        flat = _entry(result)
        if flat:
            yield flat
        rows = result.get("symbols", [])
    else:
        return

    for row in rows:
        if isinstance(row, dict):
            got = _entry(row)
            if got:
                yield got


async def _handle_counter_tool(name: str, arguments: dict) -> list[TextContent] | CallToolResult:
    """Dispatch the Counter front door (order / menu / route)."""
    if name == "order":
        return await _handle_order(arguments)
    if name == "menu":
        return _handle_menu(arguments)
    if name == "route":
        return await _handle_route(arguments)
    return _error_call_result(json.dumps({"error": f"Unknown front-door tool '{name}'"}))


# Common arg-name aliases agents reach for when ordering an action without the
# full schema in front of them (the Counter's whole point is that schemas are
# not resident). Applied only when the alias key is NOT a declared property and
# the target IS. Keep this table tight — confident mappings only.
_ORDER_ARG_ALIASES: dict[str, tuple[str, ...]] = {
    "path": ("file_path", "folder_path", "file_paths"),
    "file": ("file_path", "file_paths"),
    "files": ("file_paths",),
    "folder": ("folder_path", "path"),
    "pattern": ("file_pattern",),
    "text": ("query",),
    "search": ("query",),
    "symbol": ("symbol_id",),
    "symbols": ("symbol_ids",),
    "id": ("symbol_id",),
    "ids": ("symbol_ids",),
}


def _order_action_properties(action: str) -> dict:
    """The action's declared inputSchema properties, from the UNFILTERED catalog
    (under tool_surface=counter, list_tools only carries the front door)."""
    for t in _raw_catalog_tools():
        if t.name == action:
            schema = t.inputSchema or {}
            props = schema.get("properties")
            return props if isinstance(props, dict) else {}
    return {}


def _normalize_order_args(action: str, args: dict) -> dict:
    """Map near-miss arg names onto the action's declared schema.

    Agents calling order() work without resident schemas, so they guess arg
    names ('path' for 'file_path') and the downstream tool blows up with an
    internal error — one wasted turn per session (measured in the codebench
    arm run, 2026-07-22). Rules, applied only when the given key is absent
    from the schema and the target is not already provided:
      1. alias table  2. pluralize  3. singularize  4. unique '_<key>' suffix.
    Then coerce scalar<->single-item-list to match the target's declared type.
    Unmappable keys pass through untouched (permissive tools stay permissive).
    """
    props = _order_action_properties(action)
    if not props:
        return args
    out = dict(args)
    for key in list(out):
        if key in props:
            continue
        target = None
        satisfied = False
        for cand in _ORDER_ARG_ALIASES.get(key, ()):
            if cand not in props:
                continue
            if cand in out:
                # The intended arg is already explicitly provided — mapping the
                # alias to a LATER candidate would hand the tool both forms
                # (e.g. file_path + file_paths). Leave the stray key untouched.
                satisfied = True
                break
            target = cand
            break
        if satisfied:
            continue
        if target is None and key + "s" in props and key + "s" not in out:
            target = key + "s"
        if target is None and key.endswith("s") and key[:-1] in props and key[:-1] not in out:
            target = key[:-1]
        if target is None:
            suffix_hits = [p for p in props if p.endswith("_" + key) and p not in out]
            if len(suffix_hits) == 1:
                target = suffix_hits[0]
        if target is not None:
            out[target] = out.pop(key)
    for k, v in list(out.items()):
        prop = props.get(k)
        if not isinstance(prop, dict):
            continue
        if (
            prop.get("type") == "string"
            and isinstance(v, list)
            and len(v) > 1
            and isinstance(props.get(k + "s"), dict)
            and props[k + "s"].get("type") == "array"
            and k + "s" not in out
        ):
            # A multi-item list handed to a singular prop whose plural sibling
            # exists — order("get_symbol_source", {"symbol_id": [a, b, c]}) —
            # belongs on the plural (was: TypeError unhashable-list downstream).
            out[k + "s"] = out.pop(k)
        elif prop.get("type") == "array" and isinstance(v, str):
            out[k] = [v]
        elif prop.get("type") == "string" and isinstance(v, list) and len(v) == 1 and isinstance(v[0], str):
            out[k] = v[0]
    return out


def _refused_as_disabled(name: str, repo: Optional[str]) -> bool:
    """Would ``call_tool`` refuse ``name`` for ``repo`` because it is turned off?

    The call-time rule and the suggestion pool both ask this, so ``order``
    never suggests what it would refuse, and keeps suggesting a tier control a
    user listed but that still runs (issue #299's safety net).
    """
    allow_disable_tier = config_module.get("allow_disabling_tier_controls", False, repo=repo)
    protected = frozenset() if allow_disable_tier else _UNDISABLEABLE_TOOLS
    return name not in protected and config_module.is_tool_disabled(name, repo=repo)


async def _handle_order(arguments: dict) -> list[TextContent] | CallToolResult:
    """order(action, args): validate against the catalog + charter gate, then
    re-enter the normal pipeline for the resolved action."""
    action = arguments.get("action")
    args = arguments.get("args") or {}
    if not isinstance(args, dict):
        return _error_call_result(json.dumps({"error": "order 'args' must be an object."}, indent=2))
    allow = bool(arguments.get("allow_state_change", False))
    names = _catalog_names()
    repo = args.get("repo") if isinstance(args.get("repo"), str) else None
    suggest = {n for n in names if not _refused_as_disabled(n, repo)}
    err = _counter.order_gate(action, names, allow, suggest_from=suggest)
    if err is not None:
        return _error_call_result(json.dumps({"error": err, "tool": "order"}, indent=2))
    return await call_tool(action, _normalize_order_args(action, dict(args)))


def _handle_menu(arguments: dict) -> list[TextContent]:
    """menu(query?, limit?): search/browse the action catalog."""
    query = arguments.get("query")
    try:
        limit = int(arguments.get("limit", 25))
    except (TypeError, ValueError):
        limit = 25
    limit = max(1, min(limit, 200))
    rows = _counter.search_catalog(_catalog_rows(), query, limit)
    clean = [{k: v for k, v in r.items() if k != "_description"} for r in rows]
    payload = {
        "tool": "menu",
        "query": query or None,
        "count": len(clean),
        "total_actions": len(_catalog_names()),
        "actions": clean,
        "hint": "Dispatch with order(action, args). Get a task->action pick with route(task).",
    }
    return [TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))]


async def _handle_route(arguments: dict) -> list[TextContent] | CallToolResult:
    """route(task, repo?, execute?, model?): intent -> recommended action(s),
    optionally dispatching the top one in the same call."""
    task = arguments.get("task")
    if not task or not isinstance(task, str):
        return _error_call_result(json.dumps({"error": "route requires a 'task' string."}, indent=2))
    repo = arguments.get("repo")
    execute = bool(arguments.get("execute", False))
    names = _catalog_names()
    recs = _counter.classify_intent(task, names)
    if not recs:  # fall back to catalog search when no curated rule matched
        for r in _counter.search_catalog(_catalog_rows(), task, 3):
            recs.append({"action": r["action"], "why": r["summary"]})
    for r in recs:
        tmpl = _counter.shape_execute_args(r["action"], repo, task)
        if tmpl is None:
            # No auto-shaped args; prefer a curated example over a bare hint.
            ex = _counter.example_for(r["action"])
            tmpl = ex if ex is not None else {"repo": repo or "<repo>", "_hint": "see menu for args"}
        r["args_template"] = tmpl
        r["state_changing"] = _counter.is_state_changing(r["action"])
    payload = {"tool": "route", "task": task, "recommended": recs}
    if not recs:
        payload["hint"] = "No confident action match. Call menu(query=...) to browse."
        return [TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))]
    if execute:
        action = recs[0]["action"]
        exec_args = _counter.shape_execute_args(action, repo, task)
        if exec_args is None:
            payload["executed"] = False
            payload["execute_error"] = (
                f"Cannot auto-build args for '{action}' from (repo, task). "
                f"Call order('{action}', args) with explicit arguments."
            )
            return [TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))]
        if _counter.is_state_changing(action):
            payload["executed"] = False
            payload["execute_error"] = f"Top action '{action}' is state-changing; dispatch it explicitly via order(allow_state_change=true)."
            return [TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))]
        model = arguments.get("model")
        if model and action == "plan_turn":
            exec_args["model"] = model
        result = await call_tool(action, exec_args)
        head = TextContent(type="text", text=json.dumps(
            {"tool": "route", "task": task, "executed_action": action, "args": exec_args},
            separators=(",", ":")))
        if isinstance(result, CallToolResult):
            # The routed action failed (isError); surface its content under the
            # route envelope and propagate the error signal rather than list()-ing
            # a non-iterable CallToolResult.
            return CallToolResult(content=[head, *result.content], isError=result.isError)
        return [head] + list(result)
    return [TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))]


def _error_call_result(text: str) -> CallToolResult:
    """Wrap an error payload so MCP clients that branch on ``isError`` see the
    failure (F-P01), while the JSON body stays in ``content`` for in-band
    parsers (the v1.108.30 contract). Success results stay a plain
    ``list[TextContent]`` (the SDK wraps them ``isError=False``), so this is
    additive on the wire — only failures gain the ``isError`` signal.
    """
    _record_response_tokens(text)
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


def _record_response_tokens(text: str) -> None:
    """Count served response text toward the session budget (v1.108.146).

    Best-effort — a tracker failure never affects the response.
    """
    try:
        from .storage.token_tracker import record_response_text
        record_response_text(text)
    except Exception:
        logger.debug("Response token recording failed", exc_info=True)


def _response_text_bytes(result: "list[TextContent] | CallToolResult") -> int:
    """UTF-8 byte size of everything a result would put on the wire."""
    content = getattr(result, "content", result)
    if not isinstance(content, list):
        return 0
    total = 0
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            total += len(text.encode("utf-8", errors="replace"))
    return total


_COUNTED_TOOL_NAMES: "frozenset | None" = None


def _counted_tool_names() -> frozenset:
    """Every name a per-tool counter may be keyed by: the catalog and the front door."""
    global _COUNTED_TOOL_NAMES
    if _COUNTED_TOOL_NAMES is None:
        _COUNTED_TOOL_NAMES = frozenset(_catalog_names() | set(_COUNTER_FRONT_DOOR))
    return _COUNTED_TOOL_NAMES


# The dispatcher frame a call is counted in. `order` re-dispatches through
# `call_tool`, so one client request runs two frames; the inner one marks its
# parent so the same bytes are not counted under two names.
_COUNT_FRAME: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "jcm_count_frame", default=None
)


def _label_lifetime_total(result: dict) -> None:
    """Attach `_meta.lifetime_meter` beside every `_meta.total_tokens_saved` when the meter is not current.

    ⚠ `total_tokens_saved` is the LIFETIME figure (`_savings.json` plus this
    session's unwritten batch), set by each tool from `record_savings`'s
    return; this is the one place every one of them passes. After a load that
    could not read the file it is only this process's count, and after refused
    writes it is no longer what the file holds (customer report, 1.108.407).
    Omitted while `current`, so a healthy meter's responses are unchanged.
    `lifetime_meter` is in `encoding.schema_driven.UNIVERSAL_META_JSON`, so a
    compact encoder cannot drop it while keeping the total.
    """
    try:
        carriers = [result]
        nested = result.get("results")
        if isinstance(nested, list):
            carriers.extend(item for item in nested if isinstance(item, dict))
        metas = [c["_meta"] for c in carriers if isinstance(c.get("_meta"), dict) and "total_tokens_saved" in c["_meta"]]
        if not metas:
            return
        from .storage.token_tracker import lifetime_label

        label = lifetime_label()
        if label.get("lifetime_status") == "current":
            return
        for meta in metas:
            meta["lifetime_meter"] = dict(label)
    except Exception:
        logger.debug("lifetime total not labeled", exc_info=True)


def _label_savings_basis(result: dict) -> None:
    """Attach `_meta.tokens_saved_basis` beside every surviving `_meta.tokens_saved`.

    The per-call figure is bytes divided by a measured tokenizer table
    (`savings_tokenizer.py`, chosen by `savings_tokenizer`), so the number
    means nothing to a reader who cannot see which table. Runs after the
    `meta_fields` filter, like `_label_lifetime_total`, so a display
    preference cannot keep the figure and drop the word naming its unit;
    `tokens_saved_basis` is in `UNIVERSAL_META_JSON` for the same reason.
    """
    try:
        carriers = [result]
        nested = result.get("results")
        if isinstance(nested, list):
            carriers.extend(item for item in nested if isinstance(item, dict))
        metas = [c["_meta"] for c in carriers if isinstance(c.get("_meta"), dict) and "tokens_saved" in c["_meta"]]
        if not metas:
            return
        from .savings_tokenizer import basis

        # A tool that counted (savings_tokenizer.credit) set its own basis;
        # the rest call estimate_savings without a language, so they divide
        # by the table's OVERALL figure, which is what this names.
        text = basis(path="overall")
        for meta in metas:
            meta.setdefault("tokens_saved_basis", text)
    except Exception:
        logger.debug("tokens_saved basis not labeled", exc_info=True)


def _is_absence_answer(result: dict) -> bool:
    """True when the answer says nothing in the index matched.

    The verdict set is `session_journal._ABSENCE_VERDICTS`, the one place an
    absence claim is named; a second list here would drift from it.
    """
    from .tools.session_journal import _ABSENCE_VERDICTS

    evidence = result.get("negative_evidence")
    return isinstance(evidence, dict) and evidence.get("verdict") in _ABSENCE_VERDICTS


def _count_tool_call(
    name: str,
    result: "list[TextContent] | CallToolResult | None",
    *,
    relayed: bool = False,
    no_match: bool = False,
) -> None:
    """Add this call to the local per-tool counters (`storage/tool_counters.py`).

    Called from every dispatcher frame with the value that frame returns, after
    the response cap, so a refusal is counted at the size the client saw.
    ⚠ **A call relayed by the front door is counted under both names and its
    size under ONE**: the tool that answered. *relayed* is the outer frame
    saying an inner frame already counted these bytes; without it every row on
    the default surface was mirrored under `order` (review, 2026-10-13).
    ⚠ A dispatch that raised is a call with no answer: *result* is None and
    it adds a call and no tokens, so `calls` agrees with the latency rows.
    ⚠ *no_match* says the answer's `negative_evidence` carried an absence
    verdict (`_is_absence_answer`), never merely the field: #1308 sets it on
    answers that returned rows too. It is read from the result DICT, before
    encoding, because a compact encoding cannot be parsed back here;
    `_call_tool_impl` marks it on this frame. A relayed call's marker stays
    with the tool that answered, the same as its size, and a refused or failed
    answer clears it.
    ⚠ *name* is the client's string: only a name this server publishes is
    counted, so nothing else can be written into a file the user may hand to
    someone. ⚠ It never touches the disk (the counters module hands a due
    write to a thread) and a failure here never reaches the answer.
    """
    try:
        if not config_module.get("tool_counters", True):
            return
        if name not in _counted_tool_names():
            return
        from .storage import tool_counters

        size = 0 if relayed or result is None else _response_text_bytes(result)
        tool_counters.record(name, size, no_match=no_match)
    except Exception:
        logger.debug("tool counter not recorded for %s", name, exc_info=True)


def _enforce_response_cap(
    name: str, result: "list[TextContent] | CallToolResult"
) -> "list[TextContent] | CallToolResult":
    """Refuse a single response larger than the configured ceiling (#425).

    ⚠ Applied in the wrapper around the dispatcher rather than inside it, so it
    is immune to early returns BY CONSTRUCTION — the same reason
    ``evidence/producers.mint()`` lives at a chokepoint. The dispatcher has more
    than a dozen ``return`` sites across the MUNCH-encoded, JSON, in-band-error
    and front-door paths; a check placed at any one of them is a check the next
    new branch will not have.

    ⚠ It REFUSES rather than truncating. A shortened body is indistinguishable
    from a complete one to the caller, so silently returning less is the one
    outcome worse than an error here. The error names the actual size, the
    limit, and the key that moves it. One tool cuts its own reply BEFORE this
    check, and says so in the reply: ``get_impact_preview`` keeps the walk's
    first rows that fit and sets ``affected_symbols_total`` /
    ``affected_symbols_truncated`` (L-412). This function never truncates.

    An already-failing result is passed through untouched: capping an error
    would replace a specific diagnosis with a generic one.
    """
    try:
        from .security import get_max_response_bytes
        limit = get_max_response_bytes()
        if limit <= 0:
            return result  # explicitly uncapped
        size = _response_text_bytes(result)
        if size <= limit:
            return result
        if getattr(result, "isError", False):
            return result
        logger.warning(
            "response_cap: %s produced %d bytes, over the %d-byte limit", name, size, limit
        )
        return _error_call_result(json.dumps({
            "error": (
                f"Response too large: {name} produced {size:,} bytes, over the "
                f"{limit:,}-byte single-response limit."
            ),
            "tool": name,
            "response_bytes": size,
            "response_max_bytes": limit,
            "hint": (
                "Narrow the request (line ranges, filters, a smaller token_budget), "
                "or raise `response_max_bytes` in config.jsonc / "
                "JCODEMUNCH_RESPONSE_MAX_BYTES. This is a RESPONSE limit and is "
                "independent of `max_file_size`, which governs indexing."
            ),
        }, separators=(",", ":")))
    except Exception:
        # A cap that can fail closed would be worse than no cap.
        logger.debug("Response cap check failed; passing result through", exc_info=True)
        return result


def _unknown_tool_error(name: str) -> dict:
    """The error body for a tool name the server does not dispatch."""
    from .counter import RETIRED_TOOL_NAMES, retired_hint

    hint = retired_hint(name)
    if hint is None:
        return {"error": f"Unknown tool: {name}"}
    return {"error": f"Unknown tool: {name}. {hint}", "replaced_by": RETIRED_TOOL_NAMES[name][0]}


@server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict) -> list[TextContent] | CallToolResult:
    """Dispatch a tool call, then bound the reply it produced.

    Kept as the registered entry point (and the name the front door re-dispatches
    through) so every route into the dispatcher passes the cap.
    """
    from .storage.token_tracker import begin_call_context, end_call_context

    # **The dispatcher is re-entrant.** `order` and executable `route` both re-enter the
    # registered `call_tool`, so one client request can produce two `tool_calls` rows. Giving
    # each entry its own `call_uid` keeps a ranking event joined to exactly one latency row,
    # which is why token-based reset matters: setting `None` in the `finally` would clear the
    # outer entry's value and silently write `NULL` for it. The consequence to expect is that
    # `COUNT(DISTINCT call_uid)` counts dispatcher entries rather than client requests, and
    # the front-door row has no matching ranking event.
    call_token = begin_call_context()
    # ⚠⚠ **The outcome is DERIVED from the result the client receives, never
    # asserted by the frame that produced it** (#551, @rknighton). It used to be
    # a local flag in `_call_tool_impl` initialised to True, and three of its
    # four error exits never cleared it -- so schema-validation rejections,
    # the `search_text` argument guard and a front-door relay of a child's
    # refusal all returned `isError=True` to the client and wrote `ok=1` to
    # `tool_calls`, i.e. a 0% error rate over calls the client watched fail.
    #
    # Every layer was truthful about ITSELF; `_call_ok` meant "did this frame
    # hit trouble", which is a different question from "did the request
    # succeed", and nothing in the name marked the difference. Patching the
    # three exits would leave the mechanism: a fifth exit (project-level tool
    # disabling) has the identical shape, and `_enforce_response_cap` refuses
    # AFTER the frame's `finally` has already written its row, so it could not
    # be reached from inside `_call_tool_impl` at all.
    #
    # `isError` on the returned value is the one fact that answers the question
    # the column is read for. It is set in exactly one place
    # (`_error_call_result`), it covers the cap and every future exit, and it
    # cannot drift from what the client saw because it IS what the client saw.
    _t0_dispatch = time.perf_counter()
    _dispatch_ok = False
    _count_parent = _COUNT_FRAME.get()
    _count_frame: dict = {"inner": False}
    _count_token = _COUNT_FRAME.set(_count_frame)
    _counted_result: "list[TextContent] | CallToolResult | None" = None
    _outer_counted = False
    try:
        if _count_parent is None:
            # A BM25 write-back in progress moves the .db; a call started now
            # would read it as a rebuild (#1343).
            await _await_bm25_flush()
            _bm25_outer_calls[0] += 1
            _outer_counted = True
        result = _enforce_response_cap(name, await _call_tool_impl(name, arguments))
        _dispatch_ok = not bool(getattr(result, "isError", False))
        _counted_result = result
        return result
    finally:
        _COUNT_FRAME.reset(_count_token)
        _count_tool_call(
            name,
            _counted_result,
            relayed=_count_frame["inner"],
            # A refused or failed answer is not a no-match the client saw.
            no_match=_dispatch_ok and bool(_count_frame.get("no_match")),
        )
        if _count_parent is not None:
            _count_parent["inner"] = True
        else:
            # The savings heartbeat counts each CLIENT call once (the outermost
            # frame), whether or not the tool reached the meter, so a zero-credit
            # session still stamps `_savings.json` as measured. Never raises.
            from .storage.token_tracker import note_call as _note_savings_call
            _note_savings_call()
        try:
            from .storage.token_tracker import record_tool_latency
            _duration_ms = (time.perf_counter() - _t0_dispatch) * 1000.0
            _repo_arg = arguments.get("repo") if isinstance(arguments, dict) else None
            # v1.108.188: persist against the store the CALL named. analyze_perf
            # reads tool_calls and ranking_events through one base path, so a row
            # written to the default while the reader looks in a named store is
            # invisible to the only thing that consumes it.
            _store_arg = arguments.get("storage_path") if isinstance(arguments, dict) else None
            record_tool_latency(
                name, _duration_ms, ok=_dispatch_ok, repo=_repo_arg, base_path=_store_arg,
            )
        except Exception:
            logger.debug("Latency recording failed for %s", name, exc_info=True)
        if _outer_counted:
            _bm25_outer_calls[0] -= 1
            if _bm25_outer_calls[0] == 0:
                _schedule_bm25_flush()
        end_call_context(call_token)


# BM25 statistics a search computed are stored in the index after the response
# is sent, and only while no tool call runs in this server; calls that arrive
# during the write wait for it. Both halves keep the write outside every
# call's before/after check on the .db, which would otherwise read it as a
# rebuild and refuse an absence (#1343).
_bm25_outer_calls = [0]
_bm25_flush_task: "list[asyncio.Task | None]" = [None]


def _schedule_bm25_flush() -> None:
    """Start the write-back in the background if anything is queued. Never raises."""
    try:
        from .storage import bm25_stats as _bm25_stats
        from .storage import token_counts as _token_counts

        if not (_bm25_stats.pending_count() or _token_counts.pending_count()):
            return
        task = _bm25_flush_task[0]
        if task is not None and not task.done() and not task.get_loop().is_closed():
            return  # what is queued now is stored by the next one
        _bm25_flush_task[0] = asyncio.get_running_loop().create_task(
            asyncio.to_thread(_flush_write_backs)
        )
    except Exception:
        logger.debug("BM25 statistics write-back not scheduled", exc_info=True)


def _flush_write_backs() -> None:
    """Store what calls computed or queued: BM25 statistics, then per-file
    token counts (storage/token_counts.py). Each half never raises."""
    from .storage import bm25_stats as _bm25_stats
    from .storage import token_counts as _token_counts

    _bm25_stats.flush_pending()
    _token_counts.flush_pending()


async def _await_bm25_flush() -> None:
    """Wait for a write-back in progress. Never raises."""
    task = _bm25_flush_task[0]
    if task is None or task.done():
        return
    try:
        if task.get_loop() is asyncio.get_running_loop():
            await asyncio.shield(task)
    except Exception:
        logger.debug("BM25 statistics write-back failed", exc_info=True)


async def _call_tool_impl(name: str, arguments: dict) -> list[TextContent] | CallToolResult:
    """Handle tool calls."""
    _signal_handshake()
    storage_path = os.environ.get("CODE_INDEX_PATH")
    logger.info("tool_call: %s args=%s", name, {k: v for k, v in arguments.items() if k != "content"})

    _call_ok = True  # heartbeat label ONLY; the telemetry row is derived in call_tool

    def _fail(text: str) -> CallToolResult:
        """Every error exit in THIS frame, so the heartbeat cannot report
        "ok" for a call the client was told failed (#551).

        ⚠ `tests/test_call_outcome_contract.py` walks this function's AST and
        fails on a bare `return _error_call_result(...)` left behind here. The
        reported defect was three exits; the guard is over the PROPERTY,
        because a fourth was added between the flag and its reader before
        anyone noticed the first three.
        """
        nonlocal _call_ok
        _call_ok = False
        return _error_call_result(text)

    _reporter_ref = None  # progress reporter; drained in finally (#359)
    _deferred_watch = None  # folder to start watching AFTER dispatch (#384)
    _cache_epoch = None  # result-cache eviction count before the tool ran
    try:   # main handler try starts here, before coerce
        # Extract cross-cutting args that are not part of any tool's schema.
        # `format` controls compact-output encoding (see .encoding package).
        _requested_format = None
        if isinstance(arguments, dict) and "format" in arguments:
            # ⚠⚠ COPY BEFORE POPPING. `pop` on the caller's own dict strips
            # `format` from it, so a caller that reuses one args object gets
            # JSON on the first call and whatever `server_output` resolves to
            # on every call after — silently, because the first call proves the
            # argument works. Over the wire each call arrives as a fresh dict
            # and nothing shows; the exposed callers are in-process ones, which
            # includes the Counter front door re-dispatching through here.
            #
            # Found via #482: two tests reusing one `args` dict got a MUNCH
            # payload on their second call and failed in `json.loads` at char 0.
            # ⚠ It only surfaced on 3 of 8 CI legs, because the second call
            # lands on `auto` and the 15% encoding gate then decides per
            # response — so the same defect reads as an environment quirk.
            arguments = dict(arguments)
            _requested_format = arguments.pop("format")
        # Coerce stringified booleans/integers/numbers before routing
        schema = (await _ensure_tool_schemas()).get(name)
        if schema:
            arguments = _coerce_arguments(arguments, _coercion_schema(name, schema))
            try:
                jsonschema.validate(instance=arguments, schema=schema)
            except jsonschema.ValidationError as e:
                return _fail(json.dumps(
                    {"error": f"Input validation error: {e.message}"}, indent=2
                ))

        # The Counter front door: order/menu/route. Handled before repo-scoped
        # strict-freshness/auto-watch (the front door isn't repo-scoped; order
        # re-enters call_tool for the real action, which then runs those hooks).
        if name in _COUNTER_FRONT_DOOR:
            _front = await _handle_counter_tool(name, arguments)
            if getattr(_front, "isError", False):
                # A relayed child refusal IS this call's outcome. The relay
                # itself succeeded, which is exactly why this was missed.
                _call_ok = False
            return _front

        # Session yield tracking (v1.108.146): repeated identical calls +
        # follow-through/edit-through signals for get_session_stats' `yield`
        # block. Observation only — never alters dispatch.
        try:
            from .storage import token_tracker as _yield_tracker
            if name != "get_session_stats":
                import hashlib as _hashlib
                _sig = _hashlib.sha1(
                    json.dumps(arguments, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()[:16]
                _yield_tracker.note_call_signature(name, _sig)
            if name in ("get_symbol_source", "get_context_bundle"):
                _fetch_ids = []
                if arguments.get("symbol_id"):
                    _fetch_ids.append(arguments["symbol_id"])
                if isinstance(arguments.get("symbol_ids"), list):
                    _fetch_ids.extend(s for s in arguments["symbol_ids"] if s)
                if _fetch_ids:
                    _yield_tracker.note_fetched(_fetch_ids)
            elif name == "register_edit" and isinstance(arguments.get("file_paths"), list):
                _yield_tracker.note_edited_files(arguments["file_paths"])
            elif name == "index_file" and arguments.get("path"):
                _yield_tracker.note_edited_files([arguments["path"]])
        except Exception:
            logger.debug("Yield tracking failed", exc_info=True)

        # jcm#329: cheap per-tool argument validation BEFORE strict-freshness
        # waits and auto-watch reindexing. A call doomed to instant rejection
        # must not pay unbounded pre-dispatch work first (field report: 29s
        # to reject an over-long regex behind an auto-watch reindex).
        if name == "search_text":
            from .tools.search_text import validate_query_args
            _arg_err = validate_query_args(
                arguments.get("query", ""), bool(arguments.get("is_regex", False))
            )
            if _arg_err is not None:
                return _fail(json.dumps(_arg_err, indent=2))

        # Strict freshness mode: wait for any in-progress reindex to complete
        # before serving query results (except for write/index tools).
        # MUST use asyncio.to_thread — threading.Event.wait() cannot run on the event loop.
        repo_arg = arguments.get("repo")
        if (name not in _EXCLUDED_FROM_STRICT and repo_arg):
            strict_ms = config_module.get("strict_timeout_ms", 500)
            await asyncio.to_thread(await_freshness_if_strict, repo_arg, timeout_ms=strict_ms)

        # Project-level tool disabling: check if tool is disabled for this project
        # Global disabled tools are filtered out in list_tools() schema; project-level
        # rejection happens here since schema is global (can't be changed per-project).
        # `allow_disabling_tier_controls=true` lets users opt out of the
        # _UNDISABLEABLE_TOOLS safety net (issue #299).
        if _refused_as_disabled(name, repo_arg):
            source = config_module.disabled_tool_source(name, repo=repo_arg)
            where = (
                "this project's .jcodemunch.jsonc" if source == "project"
                else "the global config.jsonc"
            )
            # On the counter surface a hidden tool is named the way it is called.
            label = (
                _counter.as_order_call(name) if _effective_surface() == "counter"
                else f"Tool '{name}'"
            )
            ships = (
                " It ships turned off; the package's default list names it."
                if config_module.ships_disabled(name) else ""
            )
            return _fail(json.dumps({
                "error": (
                    f"{label} is turned off: it is listed in 'disabled_tools' in {where}.{ships} "
                    f"Ask the user whether to turn it back on; do not edit that setting yourself."
                )
            }, indent=2))

        # refresh_on_read (on by default): before a read answers on a git
        # repository, re-index what changed since the index was built, or say
        # why not. Runs before the tool loads the index, so the tool reads one
        # generation, and after the disabled-tool check, so a refused call writes
        # nothing. The block rides the body (`index_refresh`), not `_meta`.
        _index_refresh = None
        if repo_arg and config_module.get("refresh_on_read", True, repo=repo_arg):
            try:
                from . import refresh_on_read as _ror
                if name in _ror.READ_TOOLS:
                    _index_refresh = await asyncio.to_thread(
                        _ror.refresh_before_read, repo_arg, storage_path
                    )
            except Exception:
                logger.debug("refresh_on_read failed", exc_info=True)
        # Read AFTER the inline refresh, whose own eviction the tool need not
        # repeat: the tool below reads the index it wrote. What this catches is
        # a write that lands WHILE the tool runs (the `in_progress` worker, the
        # in-process watcher): the tool read the old index and `cache_put`s
        # after the store's eviction, so the dispatcher evicts again below.
        _cache_epoch = _result_cache_write_epoch()

        # Auto-watch: ensure unwatched repos are indexed before tool execution
        try:
            _deferred_watch = await _auto_watch_if_needed(name, arguments, storage_path)
        except Exception:
            logger.debug("Auto-watch check failed", exc_info=True)

        # Each path argument becomes the path the index holds (#1807). Here,
        # for every tool at once, and after the refresh and the auto-watch,
        # which may add the file. What reads `arguments` below (the tool, the
        # journal, the key masking) sees the same final path.
        try:
            arguments = await asyncio.to_thread(
                _path_arguments.respell, name, arguments, functools.partial(_index_or_none, storage_path=storage_path)
            )
        except Exception:
            logger.debug("Path arguments left as written", exc_info=True)

        # What the key masking compares with after the tool: see `mask_reply_keys`.
        _key_marks = None
        try:
            from .key_files import index_marks
            _key_marks = await asyncio.to_thread(index_marks, arguments, storage_path)
        except Exception:
            logger.debug("no index state for the key masking", exc_info=True)

        # Progress notifications for long-running tools
        _progress_cb = None
        if name in ("index_repo", "index_folder", "index_file", "embed_repo"):
            try:
                from .progress import (
                    make_progress_notify, ProgressReporter, HeartbeatReporter,
                )
                _label = {"index_repo": "Index", "index_folder": "Index",
                          "index_file": "Index", "embed_repo": "Embed"}[name]
                _progress_notify = make_progress_notify(server)
                if _progress_notify:
                    _reporter = ProgressReporter(_progress_notify, _label)
                    _progress_cb = _reporter.update
                    _reporter_ref = _reporter  # drained in finally (#359)
                else:
                    # v1.108.189 (#383): the client sent no progressToken, so
                    # the spec forbids progress notifications. Fall back to an
                    # elapsed-time heartbeat on the log channel instead of
                    # running silently — silence is what made a healthy long
                    # index indistinguishable from a hang in #375.
                    _heartbeat = HeartbeatReporter(_label)
                    if _heartbeat.enabled:
                        _heartbeat.start()
                        _progress_cb = _heartbeat.update
                        _reporter_ref = _heartbeat  # finished + closed in finally
            except Exception:
                logger.debug("Progress setup failed", exc_info=True)

        if name == "index_repo":
            from .tools.index_repo import index_repo
            result = await index_repo(
                url=arguments["url"],
                use_ai_summaries=arguments.get("use_ai_summaries", _default_use_ai_summaries()),
                storage_path=storage_path,
                incremental=arguments.get("incremental", True),
                extra_ignore_patterns=arguments.get("extra_ignore_patterns"),
                progress_cb=_progress_cb,
                max_size=arguments.get("max_size"),
            )
            _result_cache_invalidate()
        elif name == "index_folder":
            from .tools.index_folder import bound_unread_files, index_folder
            _ai = arguments.get("use_ai_summaries", _default_use_ai_summaries())
            result = await asyncio.to_thread(
                functools.partial(
                    index_folder,
                    path=arguments["path"],
                    use_ai_summaries=_ai,
                    storage_path=storage_path,
                    extra_ignore_patterns=arguments.get("extra_ignore_patterns"),
                    follow_symlinks=arguments.get("follow_symlinks", False),
                    incremental=arguments.get("incremental", True),
                    paths=arguments.get("paths"),
                    identity_mode=arguments.get("identity_mode", "config"),
                    progress_cb=_progress_cb,
                    max_size=arguments.get("max_size"),
                )
            )
            result = bound_unread_files(result)
            _result_cache_invalidate()
        elif name == "summarize_repo":
            from .tools.summarize_repo import summarize_repo
            result = await asyncio.to_thread(
                functools.partial(
                    summarize_repo,
                    repo=arguments["repo"],
                    force=arguments.get("force", False),
                    storage_path=storage_path,
                )
            )
        elif name == "index_file":
            from .tools.index_file import index_file
            _ai = arguments.get("use_ai_summaries", _default_use_ai_summaries())
            result = await asyncio.to_thread(
                functools.partial(
                    index_file,
                    path=arguments["path"],
                    use_ai_summaries=_ai,
                    storage_path=storage_path,
                    context_providers=arguments.get("context_providers", True),
                    progress_cb=_progress_cb,
                )
            )
            _result_cache_invalidate()
        elif name == "index_dependency":
            from .tools.index_dependency import index_dependency
            result = await asyncio.to_thread(
                functools.partial(
                    index_dependency,
                    repo=arguments["repo"],
                    package=arguments["package"],
                    ecosystem=arguments.get("ecosystem", "auto"),
                    max_files=arguments.get("max_files", 2000),
                    storage_path=storage_path,
                )
            )
            _result_cache_invalidate()
        elif name == "import_runtime_signal":
            from .tools.import_runtime_signal import import_runtime_signal
            result = await asyncio.to_thread(
                functools.partial(
                    import_runtime_signal,
                    source=arguments.get("source", "otel"),
                    path=arguments["path"],
                    repo=arguments.get("repo"),
                    redact_enabled=arguments.get("redact_enabled"),
                    storage_path=storage_path,
                    format=arguments.get("format"),
                )
            )
        elif name == "get_runtime_coverage":
            from .tools.get_runtime_coverage import get_runtime_coverage
            result = await asyncio.to_thread(
                functools.partial(
                    get_runtime_coverage,
                    repo=arguments["repo"],
                    file_path=arguments.get("file_path"),
                    unmapped_limit=arguments.get("unmapped_limit", 50),
                    storage_path=storage_path,
                )
            )
        elif name == "find_hot_paths":
            from .tools.find_hot_paths import find_hot_paths
            result = await asyncio.to_thread(
                functools.partial(
                    find_hot_paths,
                    repo=arguments["repo"],
                    query=arguments.get("query"),
                    top_n=arguments.get("top_n", 20),
                    storage_path=storage_path,
                )
            )
        elif name == "find_unused_paths":
            from .tools.find_unused_paths import find_unused_paths
            result = await asyncio.to_thread(
                functools.partial(
                    find_unused_paths,
                    repo=arguments["repo"],
                    since_days=arguments.get("since_days", 90),
                    include_tests=arguments.get("include_tests", False),
                    include_entry_points=arguments.get("include_entry_points", False),
                    max_results=arguments.get("max_results", 200),
                    storage_path=storage_path,
                )
            )
        elif name == "get_redaction_log":
            from .tools.get_redaction_log import get_redaction_log
            result = await asyncio.to_thread(
                functools.partial(
                    get_redaction_log,
                    repo=arguments["repo"],
                    source=arguments.get("source"),
                    since_days=arguments.get("since_days", 30),
                    storage_path=storage_path,
                )
            )
        elif name == "list_repos":
            from .tools.list_repos import list_repos
            result = await asyncio.to_thread(
                functools.partial(list_repos, storage_path=storage_path)
            )
        elif name == "get_watch_status":
            from .tools.get_watch_status import get_watch_status
            result = await asyncio.to_thread(
                functools.partial(get_watch_status, storage_path=storage_path)
            )
        elif name == "resolve_repo":
            from .tools.resolve_repo import resolve_repo
            result = await asyncio.to_thread(
                functools.partial(
                    resolve_repo,
                    path=arguments["path"],
                    storage_path=storage_path,
                )
            )
        elif name == "get_file_tree":
            from .tools.get_file_tree import get_file_tree
            result = await asyncio.to_thread(
                functools.partial(
                    get_file_tree,
                    repo=arguments["repo"],
                    path_prefix=arguments.get("path_prefix", ""),
                    include_summaries=arguments.get("include_summaries", False),
                    max_files=arguments.get("max_files"),
                    storage_path=storage_path,
                )
            )
        elif name == "get_file_outline":
            from .tools.get_file_outline import get_file_outline
            result = await asyncio.to_thread(
                functools.partial(
                    get_file_outline,
                    repo=arguments["repo"],
                    file_path=arguments.get("file_path") or arguments.get("file"),
                    file_paths=arguments.get("file_paths"),
                    storage_path=storage_path,
                )
            )
        elif name == "get_file_content":
            from .tools.get_file_content import get_file_content
            result = await asyncio.to_thread(
                functools.partial(
                    get_file_content,
                    repo=arguments["repo"],
                    file_path=arguments["file_path"],
                    start_line=arguments.get("start_line"),
                    end_line=arguments.get("end_line"),
                    storage_path=storage_path,
                )
            )
        elif name == "get_symbol_source":
            from .tools.get_symbol import get_symbol_source
            result = await asyncio.to_thread(
                functools.partial(
                    get_symbol_source,
                    repo=arguments["repo"],
                    symbol_id=arguments.get("symbol_id"),
                    symbol_ids=arguments.get("symbol_ids"),
                    verify=arguments.get("verify", False),
                    verify_against=arguments.get("verify_against", "cache"),
                    context_lines=arguments.get("context_lines", 0),
                    storage_path=storage_path,
                    fqn=arguments.get("fqn"),
                    source_start_line=arguments.get("source_start_line"),
                    source_end_line=arguments.get("source_end_line"),
                    max_source_lines=arguments.get("max_source_lines"),
                    max_source_bytes=arguments.get("max_source_bytes"),
                    max_total_source_bytes=arguments.get("max_total_source_bytes"),
                    class_body=arguments.get("class_body", "outline"),
                )
            )
        elif name == "search_symbols":
            from .tools.search_symbols import search_symbols
            kind_filter = arguments.get("kind")
            if kind_filter and kind_filter not in VALID_KINDS:
                result = {"error": f"Unknown kind '{kind_filter}'. Valid values: {sorted(VALID_KINDS)}"}
            else:
                result = await asyncio.to_thread(
                    functools.partial(
                        search_symbols,
                        repo=arguments["repo"],
                        query=arguments["query"],
                        kind=kind_filter,
                        file_pattern=arguments.get("file_pattern"),
                        language=arguments.get("language"),
                        decorator=arguments.get("decorator"),
                        max_results=arguments.get("max_results", 10),
                        token_budget=arguments.get("token_budget"),
                        detail_level=arguments.get("detail_level", "standard"),
                        debug=arguments.get("debug", False),
                        fuzzy=arguments.get("fuzzy", False),
                        fuzzy_threshold=arguments.get("fuzzy_threshold", 0.4),
                        max_edit_distance=arguments.get("max_edit_distance", 2),
                        sort_by=arguments.get("sort_by", "relevance"),
                        semantic=arguments.get("semantic", False),
                        semantic_weight=arguments.get("semantic_weight", 0.5),
                        semantic_only=arguments.get("semantic_only", False),
                        fusion=arguments.get("fusion", False),
                        storage_path=storage_path,
                        fqn=arguments.get("fqn"),
                    )
                )
        elif name == "invalidate_cache":
            from .tools.invalidate_cache import invalidate_cache
            result = await asyncio.to_thread(
                functools.partial(
                    invalidate_cache,
                    repo=arguments["repo"],
                    storage_path=storage_path,
                )
            )
            _result_cache_invalidate()
        elif name == "search_text":
            from .tools.search_text import search_text
            result = await asyncio.to_thread(
                functools.partial(
                    search_text,
                    repo=arguments["repo"],
                    query=arguments["query"],
                    file_pattern=arguments.get("file_pattern"),
                    max_results=arguments.get("max_results", 20),
                    context_lines=arguments.get("context_lines", 0),
                    is_regex=arguments.get("is_regex", False),
                    storage_path=storage_path,
                )
            )
        elif name == "get_repo_outline":
            from .tools.get_repo_outline import get_repo_outline
            result = await asyncio.to_thread(
                functools.partial(
                    get_repo_outline,
                    repo=arguments["repo"],
                    storage_path=storage_path,
                )
            )
        elif name == "find_importers":
            from .tools.find_importers import find_importers
            result = await asyncio.to_thread(
                functools.partial(
                    find_importers,
                    repo=arguments["repo"],
                    file_path=arguments.get("file_path"),
                    file_paths=arguments.get("file_paths"),
                    max_results=arguments.get("max_results", 50),
                    storage_path=storage_path,
                    cross_repo=arguments.get("cross_repo"),
                )
            )
        elif name == "find_references":
            from .tools.find_references import find_references
            result = await asyncio.to_thread(
                functools.partial(
                    find_references,
                    repo=arguments["repo"],
                    identifier=arguments.get("identifier"),
                    identifiers=arguments.get("identifiers"),
                    max_results=arguments.get("max_results", 50),
                    storage_path=storage_path,
                    include_call_chain=arguments.get("include_call_chain", False),
                )
            )
        elif name == "check_references":
            from .tools.check_references import check_references
            result = await asyncio.to_thread(
                functools.partial(
                    check_references,
                    repo=arguments["repo"],
                    identifier=arguments.get("identifier"),
                    identifiers=arguments.get("identifiers"),
                    search_content=arguments.get("search_content", True),
                    max_content_results=arguments.get("max_content_results", 20),
                    storage_path=storage_path,
                    max_import_results=arguments.get("max_import_results", 50),
                )
            )
        elif name == "search_columns":
            from .tools.search_columns import search_columns
            result = await asyncio.to_thread(
                functools.partial(
                    search_columns,
                    repo=arguments["repo"],
                    query=arguments["query"],
                    model_pattern=arguments.get("model_pattern"),
                    max_results=arguments.get("max_results", 20),
                    storage_path=storage_path,
                )
            )
        elif name == "get_context_bundle":
            from .tools.get_context_bundle import get_context_bundle
            result = await asyncio.to_thread(
                functools.partial(
                    get_context_bundle,
                    repo=arguments["repo"],
                    symbol_id=arguments.get("symbol_id"),
                    symbol_ids=arguments.get("symbol_ids"),
                    include_callers=arguments.get("include_callers", False),
                    output_format=arguments.get("output_format", "json"),
                    token_budget=arguments.get("token_budget"),
                    budget_strategy=arguments.get("budget_strategy", "most_relevant"),
                    include_budget_report=arguments.get("include_budget_report", False),
                    storage_path=storage_path,
                    fqn=arguments.get("fqn"),
                )
            )
        elif name == "get_ranked_context":
            from .tools.get_ranked_context import get_ranked_context
            result = await asyncio.to_thread(
                functools.partial(
                    get_ranked_context,
                    repo=arguments["repo"],
                    query=arguments["query"],
                    token_budget=arguments.get("token_budget", 4000),
                    strategy=arguments.get("strategy", "combined"),
                    include_kinds=arguments.get("include_kinds"),
                    scope=arguments.get("scope"),
                    fusion=arguments.get("fusion", False),
                    compress=arguments.get("compress", False),
                    storage_path=storage_path,
                )
            )
        elif name == "assemble_task_context":
            from .tools.assemble_task_context import assemble_task_context
            result = await asyncio.to_thread(
                functools.partial(
                    assemble_task_context,
                    repo=arguments["repo"],
                    task=arguments["task"],
                    symbols=arguments.get("symbols"),
                    intent=arguments.get("intent"),
                    token_budget=arguments.get("token_budget", 8000),
                    include=arguments.get("include"),
                    cross_repo=arguments.get("cross_repo", False),
                    storage_path=storage_path,
                )
            )
        elif name == "get_session_stats":
            from .tools.get_session_stats import get_session_stats
            result = await asyncio.to_thread(
                functools.partial(
                    get_session_stats,
                    storage_path=storage_path,
                )
            )
            # Tool-surface schema receipt (v1.108.153). Advisory only — a
            # failure here must never break the stats tool.
            try:
                result["tool_surface"] = _tool_surface_stats()
            except Exception:
                logger.debug("tool_surface stats failed", exc_info=True)
        elif name == "analyze_perf":
            from .tools.analyze_perf import analyze_perf
            result = await asyncio.to_thread(
                functools.partial(
                    analyze_perf,
                    window=arguments.get("window", "session"),
                    top=arguments.get("top", 20),
                    tool=arguments.get("tool"),
                    storage_path=storage_path,
                    compare_release=arguments.get("compare_release"),
                    ledger=arguments.get("ledger", False),
                )
            )
        elif name == "tune_weights":
            from .tools.tune_weights import tune_weights
            result = await asyncio.to_thread(
                functools.partial(
                    tune_weights,
                    repo=arguments.get("repo"),
                    dry_run=arguments.get("dry_run", False),
                    min_events=arguments.get("min_events", 50),
                    explain=arguments.get("explain", False),
                    max_age_days=arguments.get("max_age_days", 90),
                    storage_path=storage_path,
                )
            )
        elif name == "check_embedding_drift":
            from .tools.check_embedding_drift import check_embedding_drift
            result = await asyncio.to_thread(
                functools.partial(
                    check_embedding_drift,
                    capture=arguments.get("capture", False),
                    force=arguments.get("force", False),
                    threshold=arguments.get("threshold", 0.05),
                    storage_path=storage_path,
                )
            )
        elif name == "get_session_context":
            from .tools.get_session_context import get_session_context
            result = await asyncio.to_thread(
                functools.partial(
                    get_session_context,
                    max_files=arguments.get("max_files", 50),
                    max_queries=arguments.get("max_queries", 20),
                    storage_path=storage_path,
                )
            )
        elif name == "get_session_snapshot":
            from .tools.get_session_snapshot import get_session_snapshot
            result = await asyncio.to_thread(
                functools.partial(
                    get_session_snapshot,
                    max_files=arguments.get("max_files", 10),
                    max_searches=arguments.get("max_searches", 5),
                    max_edits=arguments.get("max_edits", 10),
                    include_negative_evidence=arguments.get("include_negative_evidence", True),
                    storage_path=storage_path,
                )
            )
        elif name == "get_file_risk":
            from .tools.get_file_risk import get_file_risk
            result = await asyncio.to_thread(
                functools.partial(
                    get_file_risk,
                    repo=arguments["repo"],
                    file_path=arguments["file_path"],
                    storage_path=storage_path,
                )
            )
        elif name == "diff_health_radar":
            from .tools.health_radar import diff_health_radar
            result = await asyncio.to_thread(
                functools.partial(
                    diff_health_radar,
                    baseline=arguments["baseline"],
                    current=arguments["current"],
                )
            )
        elif name == "finalize_handoff":
            from . import handoff as _handoff
            from .storage import token_tracker as _handoff_tracker
            result = _handoff.finalize_handoff(
                repo=arguments["repo"],
                task=arguments["task"],
                sections=arguments["sections"],
                evidence_refs=arguments["evidence_refs"],
                profile=arguments.get("profile", "general"),
                appendices=arguments.get("appendices"),
                served_ids=_handoff_tracker.served_symbol_ids(),
            )
        elif name == "digest":
            from .tools.digest import compose_digest
            result = await asyncio.to_thread(
                functools.partial(
                    compose_digest,
                    repo=arguments["repo"],
                    since_sha=arguments.get("since_sha"),
                    max_changed_files=arguments.get("max_changed_files", 5),
                    max_hotspots=arguments.get("max_hotspots", 3),
                    max_dead_code=arguments.get("max_dead_code", 3),
                    storage_path=storage_path,
                )
            )
        elif name == "plan_turn":
            from .tools.plan_turn import plan_turn
            # Extract model for tier-switch piggyback before passing to plan_turn
            model = arguments.pop("model", None) if isinstance(arguments, dict) else None
            result = await asyncio.to_thread(
                functools.partial(
                    plan_turn,
                    repo=arguments["repo"],
                    query=arguments["query"],
                    max_recommended=arguments.get("max_recommended", 5),
                    storage_path=storage_path,
                )
            )
            announcement = None
            if isinstance(model, str) and model:
                announcement = await _apply_model_announcement(model)
            if announcement is not None and isinstance(result, dict):
                result["tier_announcement"] = announcement
        elif name == "register_edit":
            from .tools.register_edit import register_edit
            result = await asyncio.to_thread(
                functools.partial(
                    register_edit,
                    repo=arguments["repo"],
                    file_paths=arguments["file_paths"],
                    reindex=arguments.get("reindex", False),
                    storage_path=storage_path,
                )
            )
        elif name == "test_summarizer":
            from .tools.test_summarizer import test_summarizer
            result = await asyncio.to_thread(
                functools.partial(
                    test_summarizer,
                    timeout_ms=arguments.get("timeout_ms", 15000),
                )
            )
        elif name == "audit_agent_config":
            from .tools.audit_agent_config import audit_agent_config
            result = await asyncio.to_thread(
                functools.partial(
                    audit_agent_config,
                    repo=arguments.get("repo"),
                    project_path=arguments.get("project_path"),
                    storage_path=storage_path,
                )
            )
        elif name == "suggest_corrections":
            from .tools.suggest_corrections import suggest_corrections
            result = await asyncio.to_thread(
                functools.partial(
                    suggest_corrections,
                    repo=arguments.get("repo"),
                    project_path=arguments.get("project_path"),
                    storage_path=storage_path,
                    window_days=arguments.get("window_days", 30),
                    all_time=arguments.get("all_time", False),
                    apply_weights=arguments.get("apply_weights", False),
                )
            )
        elif name == "get_dependency_graph":
            from .tools.get_dependency_graph import get_dependency_graph
            result = await asyncio.to_thread(
                functools.partial(
                    get_dependency_graph,
                    repo=arguments["repo"],
                    file=arguments["file"],
                    direction=arguments.get("direction", "imports"),
                    depth=arguments.get("depth", 1),
                    storage_path=storage_path,
                    cross_repo=arguments.get("cross_repo"),
                )
            )
        elif name == "get_blast_radius":
            from .tools.get_blast_radius import get_blast_radius
            result = await asyncio.to_thread(
                functools.partial(
                    get_blast_radius,
                    repo=arguments["repo"],
                    symbol=arguments["symbol"],
                    depth=arguments.get("depth", 1),
                    include_depth_scores=arguments.get("include_depth_scores", False),
                    storage_path=storage_path,
                    cross_repo=arguments.get("cross_repo"),
                    call_depth=arguments.get("call_depth", 0),
                    fqn=arguments.get("fqn"),
                    decorator_filter=arguments.get("decorator_filter"),
                    include_source=arguments.get("include_source", False),
                    source_budget=arguments.get("source_budget", 8000),
                    include_decisions=arguments.get("include_decisions", False),
                    max_results=arguments.get("max_results", 100),
                )
            )
        elif name == "get_call_hierarchy":
            from .tools.get_call_hierarchy import get_call_hierarchy
            result = await asyncio.to_thread(
                functools.partial(
                    get_call_hierarchy,
                    repo=arguments["repo"],
                    symbol_id=arguments["symbol_id"],
                    direction=arguments.get("direction", "both"),
                    depth=arguments.get("depth", 1),
                    storage_path=storage_path,
                    max_results=arguments.get("max_results", 100),
                )
            )
        elif name == "get_impact_preview":
            from .tools.get_impact_preview import get_impact_preview
            result = await asyncio.to_thread(
                functools.partial(
                    get_impact_preview,
                    repo=arguments["repo"],
                    symbol_id=arguments["symbol_id"],
                    storage_path=storage_path,
                    include_decisions=arguments.get("include_decisions", False),
                )
            )
        elif name == "get_symbol_provenance":
            from .tools.get_symbol_provenance import get_symbol_provenance
            result = await asyncio.to_thread(
                functools.partial(
                    get_symbol_provenance,
                    repo=arguments["repo"],
                    symbol=arguments["symbol"],
                    max_commits=arguments.get("max_commits", 25),
                    storage_path=storage_path,
                )
            )
        elif name == "get_pr_risk_profile":
            from .tools.get_pr_risk_profile import get_pr_risk_profile
            result = await asyncio.to_thread(
                functools.partial(
                    get_pr_risk_profile,
                    repo=arguments["repo"],
                    base_ref=arguments.get("base_ref"),
                    head_ref=arguments.get("head_ref", "HEAD"),
                    days=arguments.get("days", 90),
                    storage_path=storage_path,
                )
            )
        elif name == "get_dependency_cycles":
            from .tools.get_dependency_cycles import get_dependency_cycles
            result = await asyncio.to_thread(
                functools.partial(
                    get_dependency_cycles,
                    repo=arguments["repo"],
                    storage_path=storage_path,
                )
            )
        elif name == "get_coupling_metrics":
            from .tools.get_coupling_metrics import get_coupling_metrics
            result = await asyncio.to_thread(
                functools.partial(
                    get_coupling_metrics,
                    repo=arguments["repo"],
                    module_path=arguments["module_path"],
                    storage_path=storage_path,
                )
            )
        elif name == "get_layer_violations":
            from .tools.get_layer_violations import get_layer_violations
            result = await asyncio.to_thread(
                functools.partial(
                    get_layer_violations,
                    repo=arguments["repo"],
                    rules=arguments.get("rules"),
                    storage_path=storage_path,
                )
            )
        elif name == "check_rename_safe":
            from .tools.check_rename_safe import check_rename_safe
            result = await asyncio.to_thread(
                functools.partial(
                    check_rename_safe,
                    repo=arguments["repo"],
                    symbol_id=arguments["symbol_id"],
                    new_name=arguments["new_name"],
                    storage_path=storage_path,
                )
            )
        elif name == "check_delete_safe":
            from .tools.check_delete_safe import check_delete_safe
            result = await asyncio.to_thread(
                functools.partial(
                    check_delete_safe,
                    repo=arguments["repo"],
                    symbol=arguments["symbol"],
                    cross_repo=arguments.get("cross_repo", True),
                    include_runtime=arguments.get("include_runtime", True),
                    storage_path=storage_path,
                )
            )
        elif name == "check_edit_safe":
            from .tools.check_edit_safe import check_edit_safe
            result = await asyncio.to_thread(
                functools.partial(
                    check_edit_safe,
                    repo=arguments["repo"],
                    symbol=arguments["symbol"],
                    cross_repo=arguments.get("cross_repo", True),
                    include_runtime=arguments.get("include_runtime", True),
                    storage_path=storage_path,
                )
            )
        elif name == "find_implementations":
            from .tools.find_implementations import find_implementations
            result = await asyncio.to_thread(
                functools.partial(
                    find_implementations,
                    repo=arguments["repo"],
                    symbol=arguments["symbol"],
                    relationship_kinds=arguments.get("relationship_kinds"),
                    include_subclasses=arguments.get("include_subclasses", True),
                    cross_repo=arguments.get("cross_repo", False),
                    rank_by_importance=arguments.get("rank_by_importance", True),
                    max_results=arguments.get("max_results", 50),
                    token_budget=arguments.get("token_budget", 4000),
                    storage_path=storage_path,
                )
            )
        elif name == "plan_refactoring":
            from .tools.plan_refactoring import plan_refactoring
            result = await asyncio.to_thread(
                functools.partial(
                    plan_refactoring,
                    repo=arguments["repo"],
                    symbol=arguments["symbol"],
                    refactor_type=arguments["refactor_type"],
                    new_name=arguments.get("new_name"),
                    new_file=arguments.get("new_file"),
                    new_signature=arguments.get("new_signature"),
                    depth=arguments.get("depth", 2),
                    storage_path=storage_path,
                )
            )
        elif name == "get_dead_code_v2":
            from .tools.get_dead_code_v2 import get_dead_code_v2
            result = await asyncio.to_thread(
                functools.partial(
                    get_dead_code_v2,
                    repo=arguments["repo"],
                    min_confidence=arguments.get("min_confidence", 0.5),
                    include_tests=arguments.get("include_tests", False),
                    max_results=arguments.get("max_results", 100),
                    file_pattern=arguments.get("file_pattern"),
                    storage_path=storage_path,
                    degeneracy_cutoff=arguments.get("degeneracy_cutoff"),
                    entry_point_patterns=arguments.get("entry_point_patterns"),
                )
            )
        elif name == "get_extraction_candidates":
            from .tools.get_extraction_candidates import get_extraction_candidates
            result = await asyncio.to_thread(
                functools.partial(
                    get_extraction_candidates,
                    repo=arguments["repo"],
                    file_path=arguments["file_path"],
                    min_complexity=arguments.get("min_complexity", 5),
                    min_callers=arguments.get("min_callers", 2),
                    storage_path=storage_path,
                )
            )
        elif name == "get_symbol_complexity":
            from .tools.get_symbol_complexity import get_symbol_complexity
            result = await asyncio.to_thread(
                functools.partial(
                    get_symbol_complexity,
                    repo=arguments["repo"],
                    symbol_id=arguments["symbol_id"],
                    storage_path=storage_path,
                )
            )
        elif name == "get_churn_rate":
            from .tools.get_churn_rate import get_churn_rate
            result = await asyncio.to_thread(
                functools.partial(
                    get_churn_rate,
                    repo=arguments["repo"],
                    target=arguments["target"],
                    days=arguments.get("days", 90),
                    storage_path=storage_path,
                )
            )
        elif name == "get_delivery_metrics":
            from .tools.get_delivery_metrics import get_delivery_metrics
            result = await asyncio.to_thread(
                functools.partial(
                    get_delivery_metrics,
                    repo=arguments["repo"],
                    window_days=arguments.get("window_days", 30),
                    rework_horizon_days=arguments.get("rework_horizon_days", 14),
                    storage_path=storage_path,
                )
            )
        elif name == "get_parity_map":
            from .tools.get_parity_map import get_parity_map
            result = await asyncio.to_thread(
                functools.partial(
                    get_parity_map,
                    source_repo=arguments["source_repo"],
                    target_repo=arguments["target_repo"],
                    source_path=arguments.get("source_path"),
                    target_path=arguments.get("target_path"),
                    match_threshold=arguments.get("match_threshold", 0.75),
                    divergence=arguments.get("divergence", "signature"),
                    rename=arguments.get("rename", True),
                    include_port_plan=arguments.get("include_port_plan", True),
                    storage_path=storage_path,
                )
            )
        elif name == "get_decorator_census":
            from .tools.get_decorator_census import get_decorator_census
            result = await asyncio.to_thread(
                functools.partial(
                    get_decorator_census,
                    repo=arguments["repo"],
                    name_filter=arguments.get("name_filter"),
                    scope_path=arguments.get("scope_path"),
                    kind=arguments.get("kind"),
                    include_sites=arguments.get("include_sites", False),
                    max_decorators=arguments.get("max_decorators", 100),
                    max_sites_per=arguments.get("max_sites_per", 50),
                    storage_path=storage_path,
                )
            )
        elif name == "get_architecture_metrics":
            from .tools.get_architecture_metrics import get_architecture_metrics
            result = await asyncio.to_thread(
                functools.partial(
                    get_architecture_metrics,
                    repo=arguments["repo"],
                    top_n=arguments.get("top_n", 10),
                    storage_path=storage_path,
                )
            )
        elif name == "get_hotspots":
            from .tools.get_hotspots import get_hotspots
            result = await asyncio.to_thread(
                functools.partial(
                    get_hotspots,
                    repo=arguments["repo"],
                    top_n=arguments.get("top_n", 20),
                    days=arguments.get("days", 90),
                    min_complexity=arguments.get("min_complexity", 2),
                    storage_path=storage_path,
                )
            )
        elif name == "get_repo_health":
            from .tools.get_repo_health import get_repo_health
            result = await asyncio.to_thread(
                functools.partial(
                    get_repo_health,
                    repo=arguments["repo"],
                    days=arguments.get("days", 90),
                    storage_path=storage_path,
                )
            )
        elif name == "get_symbol_diff":
            from .tools.get_symbol_diff import get_symbol_diff
            result = await asyncio.to_thread(
                functools.partial(
                    get_symbol_diff,
                    repo_a=arguments["repo_a"],
                    repo_b=arguments["repo_b"],
                    storage_path=storage_path,
                )
            )
        elif name == "get_class_hierarchy":
            from .tools.get_class_hierarchy import get_class_hierarchy
            result = await asyncio.to_thread(
                functools.partial(
                    get_class_hierarchy,
                    repo=arguments["repo"],
                    class_name=arguments["class_name"],
                    storage_path=storage_path,
                )
            )
        elif name == "get_related_symbols":
            from .tools.get_related_symbols import get_related_symbols
            result = await asyncio.to_thread(
                functools.partial(
                    get_related_symbols,
                    repo=arguments["repo"],
                    symbol_id=arguments["symbol_id"],
                    max_results=arguments.get("max_results", 10),
                    storage_path=storage_path,
                )
            )
        elif name == "suggest_queries":
            from .tools.suggest_queries import suggest_queries
            result = await asyncio.to_thread(
                functools.partial(
                    suggest_queries,
                    repo=arguments["repo"],
                    storage_path=storage_path,
                )
            )
        elif name == "get_symbol_importance":
            from .tools.get_symbol_importance import get_symbol_importance
            result = await asyncio.to_thread(
                functools.partial(
                    get_symbol_importance,
                    repo=arguments["repo"],
                    top_n=arguments.get("top_n", 20),
                    algorithm=arguments.get("algorithm", "pagerank"),
                    scope=arguments.get("scope"),
                    storage_path=storage_path,
                )
            )
        elif name == "get_repo_map":
            from .tools.get_repo_map import get_repo_map
            result = await asyncio.to_thread(
                functools.partial(
                    get_repo_map,
                    repo=arguments["repo"],
                    token_budget=arguments.get("token_budget", 2048),
                    scope=arguments.get("scope"),
                    max_per_file=arguments.get("max_per_file", 5),
                    include_kinds=arguments.get("include_kinds"),
                    storage_path=storage_path,
                )
            )
        elif name == "find_similar_symbols":
            from .tools.find_similar_symbols import find_similar_symbols
            result = await asyncio.to_thread(
                functools.partial(
                    find_similar_symbols,
                    repo=arguments["repo"],
                    threshold=arguments.get("threshold", 0.80),
                    min_size=arguments.get("min_size", 30),
                    max_clusters=arguments.get("max_clusters", 25),
                    include_tests=arguments.get("include_tests", False),
                    scope=arguments.get("scope"),
                    include_kinds=arguments.get("include_kinds"),
                    semantic_weight=arguments.get("semantic_weight", 0.6),
                    token_budget=arguments.get("token_budget", 4000),
                    storage_path=storage_path,
                )
            )
        elif name == "find_dead_code":
            from .tools.find_dead_code import find_dead_code
            result = await asyncio.to_thread(
                functools.partial(
                    find_dead_code,
                    repo=arguments["repo"],
                    granularity=arguments.get("granularity", "symbol"),
                    min_confidence=arguments.get("min_confidence", 0.8),
                    include_tests=arguments.get("include_tests", False),
                    entry_point_patterns=arguments.get("entry_point_patterns"),
                    storage_path=storage_path,
                )
            )
        elif name == "get_untested_symbols":
            from .tools.get_untested_symbols import get_untested_symbols
            result = await asyncio.to_thread(
                functools.partial(
                    get_untested_symbols,
                    repo=arguments["repo"],
                    file_pattern=arguments.get("file_pattern"),
                    min_confidence=arguments.get("min_confidence", 0.5),
                    max_results=arguments.get("max_results", 100),
                    storage_path=storage_path,
                )
            )
        elif name == "search_ast":
            from .tools.search_ast import search_ast
            result = await asyncio.to_thread(
                functools.partial(
                    search_ast,
                    repo=arguments["repo"],
                    pattern=arguments.get("pattern"),
                    category=arguments.get("category"),
                    language=arguments.get("language"),
                    file_pattern=arguments.get("file_pattern"),
                    max_results=arguments.get("max_results", 50),
                    storage_path=storage_path,
                )
            )
        elif name == "get_changed_symbols":
            from .tools.get_changed_symbols import get_changed_symbols
            result = await asyncio.to_thread(
                functools.partial(
                    get_changed_symbols,
                    repo=arguments["repo"],
                    since_sha=arguments.get("since_sha"),
                    until_sha=arguments.get("until_sha", "HEAD"),
                    include_blast_radius=arguments.get("include_blast_radius", False),
                    max_blast_depth=arguments.get("max_blast_depth", 3),
                    storage_path=storage_path,
                )
            )
        elif name == "embed_repo":
            from .tools.embed_repo import embed_repo
            result = await asyncio.to_thread(
                functools.partial(
                    embed_repo,
                    repo=arguments["repo"],
                    batch_size=arguments.get("batch_size", 50),
                    force=arguments.get("force", False),
                    storage_path=storage_path,
                    progress_cb=_progress_cb,
                )
            )
        elif name == "get_cross_repo_map":
            from .tools.get_cross_repo_map import get_cross_repo_map
            result = await asyncio.to_thread(
                functools.partial(
                    get_cross_repo_map,
                    repo=arguments.get("repo"),
                    storage_path=storage_path,
                )
            )
        elif name == "get_group_contracts":
            from .tools.get_group_contracts import get_group_contracts
            result = await asyncio.to_thread(
                functools.partial(
                    get_group_contracts,
                    repos=arguments.get("repos") or [],
                    min_importers=arguments.get("min_importers", 2),
                    include_internal=arguments.get("include_internal", True),
                    include_dead_contracts=arguments.get("include_dead_contracts", False),
                    classify=arguments.get("classify", True),
                    churn_days=arguments.get("churn_days", 90),
                    max_contracts=arguments.get("max_contracts", 50),
                    token_budget=arguments.get("token_budget", 4000),
                    storage_path=storage_path,
                )
            )
        elif name == "get_tectonic_map":
            from .tools.get_tectonic_map import get_tectonic_map
            result = await asyncio.to_thread(
                functools.partial(
                    get_tectonic_map,
                    repo=arguments["repo"],
                    days=arguments.get("days", 90),
                    min_plate_size=arguments.get("min_plate_size", 2),
                    storage_path=storage_path,
                )
            )
        elif name == "get_signal_chains":
            from .tools.get_signal_chains import get_signal_chains
            result = await asyncio.to_thread(
                functools.partial(
                    get_signal_chains,
                    repo=arguments["repo"],
                    symbol=arguments.get("symbol"),
                    kind=arguments.get("kind"),
                    max_depth=arguments.get("max_depth", 5),
                    include_tests=arguments.get("include_tests", False),
                    include_flow_edges=arguments.get("include_flow_edges", True),
                    storage_path=storage_path,
                )
            )
        elif name == "get_endpoint_impact":
            from .tools.get_endpoint_impact import get_endpoint_impact
            result = await asyncio.to_thread(
                functools.partial(
                    get_endpoint_impact,
                    repo=arguments["repo"],
                    endpoint=arguments.get("endpoint"),
                    handler_symbol_id=arguments.get("handler_symbol_id"),
                    depth=arguments.get("depth", 1),
                    call_depth=arguments.get("call_depth", 2),
                    include_infra=arguments.get("include_infra", False),
                    storage_path=storage_path,
                    max_results=arguments.get("max_results", 100),
                )
            )
        elif name == "render_diagram":
            from .tools.render_diagram import render_diagram
            result = await asyncio.to_thread(
                functools.partial(
                    render_diagram,
                    source=arguments["source"],
                    theme=arguments.get("theme", "flow"),
                    max_nodes=arguments.get("max_nodes", 80),
                    open_in_viewer=arguments.get("open_in_viewer", False),
                )
            )
        elif name == "list_workspaces":
            from .tools.list_workspaces import list_workspaces
            result = await asyncio.to_thread(
                functools.partial(
                    list_workspaces,
                    repo=arguments["repo"],
                    storage_path=storage_path,
                )
            )
        elif name == "get_project_intel":
            from .tools.get_project_intel import get_project_intel
            result = await asyncio.to_thread(
                functools.partial(
                    get_project_intel,
                    repo=arguments["repo"],
                    category=arguments.get("category", "all"),
                    scope_path=arguments.get("scope_path"),
                    storage_path=storage_path,
                )
            )
        elif name == "winnow_symbols":
            from .tools.winnow_symbols import winnow_symbols
            result = await asyncio.to_thread(
                functools.partial(
                    winnow_symbols,
                    repo=arguments["repo"],
                    criteria=arguments.get("criteria", []),
                    rank_by=arguments.get("rank_by", "importance"),
                    order=arguments.get("order", "desc"),
                    max_results=arguments.get("max_results", 20),
                    storage_path=storage_path,
                )
            )
        elif name == "set_tool_tier":
            tier = arguments.get("tier")
            if tier not in ("core", "standard", "full"):
                result = {"error": f"invalid tier: {tier!r}"}
            else:
                prev = _effective_profile()
                if tier == prev:
                    result = {"ok": True, "tier": tier, "changed": False}
                else:
                    price = _price_tier_switch(prev, tier)
                    if price["verdict"] == "does_not_pay":
                        # ⚠⚠ `reason` is in the BODY, never in `_meta`.
                        # `meta_fields` defaults to `[]`, so the dispatcher
                        # strips `_meta` on a default install -- a refusal
                        # whose explanation lives there arrives as a bare
                        # verdict for most users, and the display preference
                        # that removed it is not one anybody would connect to
                        # a missing reason.
                        result = {
                            "ok": True, "tier": prev, "changed": False,
                            "refused": "switch_does_not_pay",
                            "reason": (
                                f"switching {prev!r} -> {tier!r} mid-session "
                                f"invalidates the cached tool block and needs "
                                f"{price['breakeven_requests']:,.0f} further "
                                f"requests to repay itself, so it costs more "
                                f"than it saves. Tier left at {prev!r}. Set "
                                f"tool_profile={tier!r} at startup instead, "
                                f"where there is no switch to pay for."
                            ),
                            "switch_cost": price,
                        }
                    else:
                        _set_session_tier(tier)
                        await _emit_tools_list_changed()
                        result = {"ok": True, "tier": tier, "changed": True,
                                  "switch_cost": price}
        elif name == "announce_model":
            model = arguments.get("model", "")
            if not isinstance(model, str) or not model:
                result = {"error": "model parameter is required and must be a non-empty string"}
            else:
                result = await _apply_model_announcement(model)
        elif name == "jcodemunch_guide":
            from . import __version__ as _ver
            from .retrieval.provenance import measured_provenance as _measured_provenance
            result = {
                "version": _ver,
                "content": _generate_claude_md_snippet(missing_only=False),
                # Self-attesting contract: the measured artifacts behind the
                # suite's savings/quality claims, plus the declared-vs-measured
                # rule. Rides the guide (on-demand) — never the hot path.
                "provenance": _measured_provenance(),
            }
        else:
            result = _unknown_tool_error(name)

        # Feature 2: Session journal recording
        if config_module.get("session_journal", True):
            try:
                from .tools.session_journal import get_journal
                journal = get_journal()
                journal.record_tool_call(name)
                # Record file reads for relevant tools
                if name in {"get_file_content", "get_file_outline", "get_symbol_source", "get_context_bundle"}:
                    if isinstance(result, dict):
                        # Extract file paths from result
                        if name == "get_file_content" and "content" in result:
                            journal.record_read(arguments.get("file_path", ""), name)
                        elif name == "get_file_outline" and "symbols" in result:
                            journal.record_read(
                                arguments.get("file_path") or arguments.get("file") or "", name
                            )
                        elif name == "get_symbol_source":
                            # Single symbol_id → flat result with "source"
                            sym_id = arguments.get("symbol_id", "")
                            if sym_id and "::" in sym_id:
                                journal.record_read(sym_id.split("::")[0], name)
                            # Batch symbol_ids → result has "symbols" list
                            for sym in result.get("symbols", []):
                                if "file" in sym:
                                    journal.record_read(sym["file"], name)
                        elif name == "get_context_bundle" and "symbols" in result:
                            # Record all files from the bundle
                            for sym in result.get("symbols", []):
                                if "file" in sym:
                                    journal.record_read(sym["file"], name)
                # Record searches
                elif name in {"search_symbols", "search_text"}:
                    if isinstance(result, dict):
                        result_count = result.get("result_count", 0)
                        query = arguments.get("query", "")
                        if query:
                            journal.record_search(query, result_count)
                        # Collect negative evidence for session state persistence
                        ne = result.get("negative_evidence")
                        if ne and isinstance(ne, dict):
                            import time as _t
                            # #711: the STATE travels with the finding. The
                            # legacy `negative_evidence` dict alone cannot say
                            # whether this scan may prove absence -- a degraded
                            # one carries `no_implementation_found` too -- and
                            # `_meta` is stripped further down (`meta_fields`
                            # defaults to `[]`), so it is read HERE or nowhere.
                            _vs = ((result.get("_meta") or {}).get("verdict") or {})
                            journal.record_negative_evidence({
                                "query": query,
                                "repo": arguments.get("repo", ""),
                                "verdict": ne.get("verdict", ""),
                                "verdict_state": _vs.get("state", ""),
                                "scanned_symbols": ne.get("scanned_symbols", 0),
                                "timestamp": _t.time(),
                            })
                elif name == "get_ranked_context":
                    if isinstance(result, dict):
                        query = arguments.get("query", "")
                        if query:
                            items_included = result.get("items_included", 0)
                            journal.record_search(query, items_included)
                        ne = result.get("negative_evidence")
                        if ne and isinstance(ne, dict):
                            import time as _t
                            # #711: the STATE travels with the finding. The
                            # legacy `negative_evidence` dict alone cannot say
                            # whether this scan may prove absence -- a degraded
                            # one carries `no_implementation_found` too -- and
                            # `_meta` is stripped further down (`meta_fields`
                            # defaults to `[]`), so it is read HERE or nowhere.
                            _vs = ((result.get("_meta") or {}).get("verdict") or {})
                            journal.record_negative_evidence({
                                "query": query,
                                "repo": arguments.get("repo", ""),
                                "verdict": ne.get("verdict", ""),
                                "verdict_state": _vs.get("state", ""),
                                "scanned_symbols": ne.get("scanned_symbols", 0),
                                "timestamp": _t.time(),
                            })
                # Persist a compact live snapshot so the out-of-process
                # PreCompact hook can read real session state (#334). Throttled.
                _maybe_flush_live_journal(journal)
            except Exception:
                logger.debug("Journal recording failed", exc_info=True)

        # Feature 7: Turn budget — record output and inject warnings
        try:
            budget_tokens = config_module.get("turn_budget_tokens", 20000)
            if budget_tokens > 0 and isinstance(result, dict):
                from .tools.turn_budget import get_turn_budget
                tb = get_turn_budget()
                # Reconfigure if config changed (thread-safe)
                tb.configure(budget_tokens, config_module.get("turn_gap_seconds", 30.0))
                # Advisory only: the result is already computed, so the reader —
                # not this dispatcher — decides what to do about budget pressure.
                # Deliberately does NOT shorten the payload. Discarding context
                # here, before the caller has revealed which parts it needs, is
                # the failure mode that eager compaction is known for.
                result_bytes = len(json.dumps(result, default=str))
                token_count = result_bytes // 4  # ~4 bytes per token
                budget_info = tb.record_output(token_count)
                if budget_info.get("budget_warning"):
                    meta = result.setdefault("_meta", {})
                    meta["budget_warning"] = budget_info["budget_warning"]
                    meta["turn_tokens_used"] = budget_info["turn_tokens_used"]
                    meta["turn_budget_remaining"] = budget_info["turn_budget_remaining"]
                    # Also promote to top-level for visibility
                    result["budget_warning"] = budget_info["budget_warning"]
            elif budget_tokens > 0:
                # Still record token count for non-dict results (errors, etc.)
                from .tools.turn_budget import get_turn_budget
                tb = get_turn_budget()
                tb.configure(budget_tokens, config_module.get("turn_gap_seconds", 30.0))
                # Approximate token count for non-dict results
                tb.record_output(len(json.dumps(result, default=str)) // 4)
        except Exception:
            logger.debug("Turn budget recording failed", exc_info=True)

        # Agent Selector: score complexity and annotate result
        try:
            agent_selector_cfg = config_module.get("agent_selector", {})
            if isinstance(agent_selector_cfg, dict) and agent_selector_cfg.get("mode", "off") != "off":
                if isinstance(result, dict) and "error" not in result and name in _AGENT_SELECTOR_TOOLS:
                    from .agent_selector import (
                        AgentSelectorConfig, ComplexitySignals, score_complexity, route,
                    )
                    as_config = AgentSelectorConfig.from_config(agent_selector_cfg)
                    # Build signals from result metadata
                    signals = ComplexitySignals(
                        retrievalSetSize=result.get("items_included", result.get("symbol_count", 0)),
                        symbolCount=result.get("symbol_count", len(result.get("symbols", result.get("context_items", [])))),
                        crossFileReferences=result.get("cross_file_refs", 0),
                        crossProjectReferences=result.get("cross_project", False),
                        languageComplexity=result.get("language_complexity", "standard"),
                        requestTokenEstimate=result.get("used_tokens", result.get("total_tokens", 0)),
                    )
                    assessment = score_complexity(signals, as_config)
                    current_model = arguments.get("_current_model")
                    decision = route(assessment, as_config, current_model)
                    # Annotate result
                    meta = result.setdefault("_meta", {})
                    meta["agent_selector"] = {
                        "score": assessment.score,
                        "tier": assessment.tier,
                        "recommendedModel": assessment.recommendedModel,
                    }
                    if decision.prompt_text:
                        result["agent_selector_prompt"] = decision.prompt_text
                    if decision.metadata_text:
                        result["agent_selector"] = decision.metadata_text
        except Exception:
            logger.debug("Agent selector scoring failed", exc_info=True)

        # Argument contract (v1.108.175): every tool reads its arguments
        # key-by-key, so a misspelled parameter is dropped in silence and the
        # call that runs is not the call that was asked for. Disclose the
        # ignored keys on every state, and downgrade `absent` to `degraded` so
        # the absence-refusal rule below does the refusing — MUST run before the
        # absence-evidence block for that to hold.
        #
        # #377 hardening item 10 moved this ahead of presentation filtering, so
        # anything it attaches is re-attached below once filtering has run.
        _ignored: list[str] = []
        try:
            _ignored = _arg_contract.unrecognized_keys(
                arguments, _declared_arg_keys(name), name
            )
            if _ignored:
                _arg_contract.apply_argument_contract(result, _ignored)
                logger.debug("Ignored unknown arguments for %s: %s", name, _ignored)
        except Exception:
            logger.debug("Argument-contract check failed", exc_info=True)

        # Absence evidence (#377 phase 3): record every absence-shaped verdict
        # so a handoff claim can cite the SCAN when nothing was served, and
        # hand the caller the citable ref in-band. A ref is only surfaced when
        # the scan can actually prove absence; otherwise the verdict says so,
        # rather than offering a token that would be refused at finalization.
        #
        # #377 hardening item 10: this MUST run before presentation filtering.
        # `meta_fields` is a display preference, and a display preference must
        # never decide whether a scan counts as complete — filtering first meant
        # `meta_fields: []` silently deleted the evidence, and the narrower
        # `meta_fields: ["verdict"]` deleted `index_truncated` while keeping the
        # verdict, so a TRUNCATED scan reached note_absence as untruncated and
        # minted a citable ref the truncation gate exists to refuse.
        _absence_carrier: dict | None = None
        try:
            if isinstance(result, dict):
                _v = (result.get("_meta") or {}).get("verdict")
                if isinstance(_v, dict):
                    from . import handoff as _handoff_abs
                    # #415. The subject of a scan is not always spelled `query`.
                    # `note_absence` requires a non-empty string and returns
                    # (None, None) without one, so a verdict-emitting tool keyed on
                    # `symbol` recorded nothing and re-attached no carrier — and on
                    # the shipped default (`meta_fields: []`) the verdict itself is
                    # filtered out, so its refusal reached the caller as a bare
                    # empty response. The guard is emitting a verdict at all, which
                    # is a tool opting into the honesty contract; the fallback only
                    # names what that tool called its subject.
                    _subject = arguments.get("query") or arguments.get("symbol")
                    _ref, _why = _handoff_abs.note_absence(
                        name,
                        repo_arg,
                        _subject,
                        _v,
                        arguments=arguments,
                        truncated=bool((result.get("_meta") or {}).get("index_truncated")),
                    )
                    if _ref:
                        _v["evidence_ref"] = _ref
                        _absence_carrier = {"ref": _ref, "citable": True}
                    elif _why and (
                        _v.get("state") == "absent" or _v.get("absence_refused")
                    ):
                        # v1.108.184: `absence_refused` widens this to every
                        # zero-result scan whose absence claim was refused, not
                        # just the ones that still read `absent`. Every gate since
                        # v1.108.166 works by DOWNGRADING to `degraded`, so gating
                        # the disclosure on `absent` meant the better the gate
                        # worked, the less the caller was told: a refused scan came
                        # back as a bare empty response, and on a default install
                        # (`meta_fields: []`) with no verdict either.
                        _v["absence_citable"] = False
                        _v["absence_blocked_by"] = _why
                        _absence_carrier = {"citable": False, "blocked_by": _why}
                        if _v.get("state") == "absent":
                            # (#872) Refusals decided here (staleness,
                            # truncation) leave the state `absent`, whose note
                            # says the absence is strong evidence and not to
                            # search again -- beside a refusal saying it is
                            # not evidence. The note names the refusal instead.
                            _v["note"] = _handoff_abs.refused_absence_note(_why)
        except Exception:
            logger.debug("Absence-evidence record failed", exc_info=True)

        # Response-level secret redaction: scrub leaked credentials before
        # they reach the LLM context window. Every tool, the source tools
        # included (L-423): a key hardcoded in an ordinary source file is
        # exactly what `get_symbol_source`, `get_file_content` and
        # `get_context_bundle` return, and exempting them left the control
        # off on the tools most likely to read it.
        #
        # Runs BEFORE the receipt mint: a receipt hashes the source in the
        # served row, and minted first it attested unmasked bytes the caller
        # never received. The count is attached after the display filter.
        _redact_count = 0
        _keys_unread = False
        if isinstance(result, dict):
            try:
                from .redact import is_redaction_enabled, redact_dict
                if is_redaction_enabled():
                    # A piece of a private key is known by the file it came
                    # from. First: the marks of the patterns would split it.
                    from .key_files import mask_reply_keys, mask_unread
                    try:
                        result, _key_count, _keys_unread = await asyncio.to_thread(
                            mask_reply_keys, result, arguments, storage_path, before=_key_marks
                        )
                    except Exception:
                        logger.warning("Could not look for private keys in the reply", exc_info=True)
                        result, _key_count = mask_unread(result)
                        _keys_unread = bool(_key_count)
                    result, _redact_count = redact_dict(result)
                    _redact_count += _key_count
            except Exception:
                # Not the unmasked reply: nobody would see that it is one.
                logger.warning("Secret redaction failed", exc_info=True)
                return _fail(json.dumps({
                    "error": "The reply was not sent: masking the credentials in it failed. The server log says why.",
                    "tool": name,
                }, separators=(',', ':')))

        # Evidence receipts (#377 phase 2): opt-in per call. A receipt binds one
        # canonical subject to one snapshot and one effective operation, so a
        # file-level citation stops being indistinguishable from a symbol-level
        # one. Default off means today's bytes, exactly.
        #
        # Runs AFTER the absence block, because an absence receipt links to the
        # scan that block recorded; and BEFORE presentation filtering, for the
        # same reason that block does (#377 item 10) — a display preference must
        # never decide what a scan proved. The carrier is re-attached below.
        #
        # Minting is gated on producer registration: an unregistered tool, or a
        # registered tool's unreviewed exit, mints nothing. That is what makes
        # the v1.108.179 early-return class structural instead of remembered.
        _receipt_carrier: dict | None = None
        try:
            if arguments.get("receipt") is True and isinstance(result, dict):
                from .evidence import producers as _receipt_producers
                _receipt_carrier = await asyncio.to_thread(
                    functools.partial(
                        _receipt_producers.mint,
                        name,
                        arguments,
                        result,
                        repo_arg,
                        storage_path,
                    )
                )
        except Exception:
            logger.debug("Evidence-receipt minting failed", exc_info=True)

        # `content_hash` is a 64-hex SHA-256 the caller was never offered a use
        # for: `verify` answers the drift question as a boolean, and a receipt
        # carries the digest out of band. Shipped on every row it cost ~83
        # characters per symbol on the hottest read path, so it is now emitted
        # only when something in the request actually consumes it.
        #
        # Stripped HERE, not at the emission site in tools/get_symbol.py, and
        # deliberately AFTER the mint block: `_row_subject` reads the digest
        # from the SERVED ROW and never re-reads the index, so a tool-side gate
        # would silently downgrade every receipt's `hash_source` from
        # `index_content_hash` to `served_bytes`. Running after mint makes the
        # receipt immune to this by construction rather than by remembering to
        # thread a flag. Same ordering rule as the filtering below: a
        # presentation choice must not decide what a scan proved.
        if (
            name == "get_symbol_source"
            and isinstance(result, dict)
            and not arguments.get("verify")
            and arguments.get("receipt") is not True
        ):
            result.pop("content_hash", None)
            for _sym in result.get("symbols", []):
                if isinstance(_sym, dict):
                    _sym.pop("content_hash", None)

        # A result drawn from a capped index says so in the BODY, before the
        # display filter below can strip `_meta.index_truncated`: on the default
        # `meta_fields: []` a search that found something otherwise read as a
        # search of the whole repo. `index_warning` is a key every compact
        # encoder carries (`schema_driven.is_universal_body_key`). A new dict,
        # because `result` may be an object a cache still holds.
        # The same holds for files the per-file size limit left out: a separate
        # sentence, because it is a separate setting with its own remedy.
        try:
            if isinstance(result, dict) and "index_warning" not in result:
                from .retrieval.verdict import index_truncation_warning as _itw
                from .retrieval.verdict import index_withheld_warning as _iww

                _m = result.get("_meta") or {}
                _lines = [
                    _l
                    for _l in (
                        _itw(_m.get("index_truncated")),
                        _iww(_m.get("index_withheld")),
                    )
                    if _l
                ]
                if _lines:
                    result = {**result, "index_warning": " ".join(_lines)}
        except Exception:
            logger.debug("index-cap warning attach failed", exc_info=True)

        if isinstance(result, dict):
            meta_fields = config_module.get("meta_fields")
            if meta_fields == [] or arguments.get("suppress_meta"):
                result.pop("_meta", None)
                # Also strip nested _meta from batch tools (e.g. get_file_outline batch)
                for _item in result.get("results", []):
                    if isinstance(_item, dict):
                        _item.pop("_meta", None)
            elif isinstance(meta_fields, list):
                # Partial field inclusion — keep only the fields listed in meta_fields,
                # preserving tool-generated fields (timing_ms, tokens_saved, etc.)
                existing_meta = result.pop("_meta", {})
                _meta: dict[str, Any] = {}
                if "powered_by" in meta_fields:
                    _meta["powered_by"] = "jcodemunch-mcp by jgravelle · https://github.com/jgravelle/jcodemunch-mcp"
                for field in meta_fields:
                    if field in existing_meta:
                        _meta[field] = existing_meta[field]
                # The figure keeps its unit: a tool that counted named its own
                # basis, and `_label_savings_basis` below would otherwise put
                # the table's name on a counted figure.
                if "tokens_saved" in _meta and "tokens_saved_basis" in existing_meta:
                    _meta["tokens_saved_basis"] = existing_meta["tokens_saved_basis"]
                if _meta:
                    result["_meta"] = _meta
                # Also filter nested _meta from batch tools (e.g. get_file_outline batch)
                for _item in result.get("results", []):
                    if isinstance(_item, dict):
                        _item_meta = _item.pop("_meta", {})
                        _item_filtered: dict[str, Any] = {f: _item_meta[f] for f in meta_fields if f in _item_meta}
                        if "tokens_saved" in _item_filtered and "tokens_saved_basis" in _item_meta:
                            _item_filtered["tokens_saved_basis"] = _item_meta["tokens_saved_basis"]
                        if "powered_by" in meta_fields:
                            _item_filtered["powered_by"] = "jcodemunch-mcp by jgravelle · https://github.com/jgravelle/jcodemunch-mcp"
                        if _item_filtered:
                            _item["_meta"] = _item_filtered

            # #377 hardening item 10: re-attach the contract keys when they did
            # not survive filtering. Both blocks now run against the COMPLETE
            # internal result — the point of the reorder — so what a display
            # preference removes has to be put back deliberately rather than
            # avoided by deciding safety after the fields were deleted. Same
            # shape jdocmunch and jdatamunch already use, because their default
            # config strips `_meta` outright. jcodemunch's default is
            # `meta_fields: []`, so this is the normal path, not the edge case.
            if _ignored and "ignored_arguments" not in (result.get("_meta") or {}):
                result.setdefault("_meta", {})["ignored_arguments"] = _ignored
            if _absence_carrier and "verdict" not in (result.get("_meta") or {}):
                result.setdefault("_meta", {})["absence_evidence"] = _absence_carrier
            if _receipt_carrier:
                # Unconditional, unlike the absence carrier: the receipt id has
                # no home in the verdict, so there is no "already present" case
                # and nothing for a filter to have left behind.
                result.setdefault("_meta", {})["receipts"] = _receipt_carrier
            # The lifetime total is labeled wherever it survived the display
            # filter above, so `meta_fields` cannot keep the number and drop
            # the word saying it stopped being measured.
            _label_lifetime_total(result)
            _label_savings_basis(result)

        # Per-call pulse for downstream consumers (dashboards, monitors)
        _saved = result.get("_meta", {}).get("tokens_saved", 0) if isinstance(result, dict) else 0
        _write_pulse(name, tokens_saved=_saved, base_path=storage_path)

        # Session yield: record which symbol ids this response served, and
        # attach the advisory budget block when the session is approaching or
        # over its configured session_token_budget (v1.108.146). `spent`
        # covers responses served BEFORE this one (recorded at return time).
        try:
            from .storage import token_tracker as _budget_tracker
            if isinstance(result, dict):
                if name == "search_symbols":
                    _budget_tracker.note_served(
                        e.get("id") for e in result.get("results", []) if isinstance(e, dict)
                    )
                elif name == "get_ranked_context":
                    _budget_tracker.note_served(
                        e.get("symbol_id") or e.get("id")
                        for e in result.get("context_items", []) if isinstance(e, dict)
                    )
                # Cue-anchored delivery ledger: tell the agent when it is being
                # handed bytes it already bought this session. Advisory only —
                # the response body is unchanged (P1 of
                # docs/prd-cue-anchored-delivery.md).
                _repeats = _budget_tracker.note_delivered(
                    _delivery_entries(name, result),
                    base_path=arguments.get("storage_path"),
                )
                if _repeats:
                    result.setdefault("_meta", {})["already_delivered"] = {
                        "count": len(_repeats),
                        "symbols": _repeats[:_DELIVERY_ANNOTATE_MAX],
                    }
                _b = _budget_tracker.budget_status()
                if _b is not None and _b["state"] in ("approaching", "over"):
                    result.setdefault("_meta", {})["budget"] = _b
        except Exception:
            logger.debug("Budget/yield attach failed", exc_info=True)

        # Turn-economy steering (v1.108.158): count hop vs bundle traffic; after
        # _STEER_NUDGE_AT hop calls with no bundle call, advise the one-call
        # opener ONCE, on a search response (where the next-query decision is
        # made). Every schema encoder carries `_meta.steer_hint` (it is in
        # `UNIVERSAL_META_JSON`), so the response keeps its compact encoding.
        try:
            _steer_note_call(name, arguments, result)
            if _steer_hint_due(name, result):
                _steer_state["nudged"] = True
                result.setdefault("_meta", {})["steer_hint"] = (
                    "Several search/read hops and no bundle call yet this session. "
                    "For exploration questions, get_ranked_context(repo, query, "
                    "token_budget) returns ranked, budget-packed context in ONE call. "
                    "Pass compress=True to fit more symbols in the same budget; "
                    "repo also accepts '.' or a filesystem path."
                )
        except Exception:
            logger.debug("Steering attach failed", exc_info=True)

        # The surface offer, once per install, in the answer the agent reads
        # first. In the BODY (`_meta` is stripped by default) and as JSON (a
        # compact encoding drops a key it does not declare, and the marker
        # would be spent on a notice nobody received). A new dict: `result`
        # may be an object a cache still holds.
        try:
            _surface_notice = _surface_notice_for(name, result)
            if _surface_notice:
                result = {**result, "surface_notice": _surface_notice}
                _requested_format = "json"
        except Exception:
            logger.debug("surface notice attach failed", exc_info=True)

        # (2026-10-13) The policy refresh command, once per policy text, in the
        # same answer and for the same reason: the log reaches nobody in a client.
        try:
            from .cli.policy_refresh import policy_notice_for as _policy_notice_for

            _policy_notice = _policy_notice_for(name, result, tool=_SURFACE_NOTICE_TOOL, version=__version__)
            if _policy_notice:
                result = {**result, "policy_notice": _policy_notice}
                _requested_format = "json"
        except Exception:
            logger.debug("policy notice attach failed", exc_info=True)

        if _keys_unread and isinstance(result, dict):
            # In the body and as JSON, for the reasons at `surface_notice`.
            result = {**result, "masking_notice": (
                "A file named here could not be read as it was when it was indexed, to look for a private key in it, "
                "so every run of characters that looks like a part of a key is masked."
            )}
            _requested_format = "json"
        # An empty answer about a folder the index does not hold reads as "nothing there".
        if isinstance(result, dict) and "error" not in result:
            try:
                _no_folder = await asyncio.to_thread(
                    _path_arguments.folders_not_found,
                    name, arguments, functools.partial(_index_or_none, storage_path=storage_path),
                )
                if _no_folder:
                    result = {**result, "path_not_found": " ".join(_no_folder)}
            except Exception:
                logger.debug("Folder check failed", exc_info=True)
        # With an error too: "File not found" may be about a file the refresh did not take in.
        if _index_refresh and isinstance(result, dict):
            result = {**result, "index_refresh": _index_refresh}

        # (2026-10-28, jjg option B) The license notice, once per machine, on
        # the first successful answer of any tool: an install that never ran
        # `init` never saw its license line. A plain statement, in the body and
        # as JSON for the reasons above. See `license_notice`.
        try:
            from .license_notice import notice_for as _license_notice_for

            _license_notice = _license_notice_for(name, result, version=__version__)
            if _license_notice:
                result = {**result, "license_notice": _license_notice}
                _requested_format = "json"
            else:
                # (2026-11-02, item 650 option T) The work-license reminder:
                # checked on the first successful answer of a process, said
                # 7 days after the first index and then at most every 30 days.
                # Routine calls carry nothing. See `license_reminder`.
                from .license_reminder import tool_reminder_for as _license_reminder_for

                _license_reminder = _license_reminder_for(result)
                if _license_reminder:
                    result = {**result, "license_notice": _license_reminder}
                    _requested_format = "json"
        except Exception:
            logger.debug("license notice attach failed", exc_info=True)

        # The redaction count, said after the display filter so a default
        # install (`meta_fields: []`) still learns its answer was altered.
        if _redact_count > 0 and isinstance(result, dict):
            result.setdefault("_meta", {})["secrets_redacted"] = _redact_count

        # The tool counters' no-match count: read the marker while the answer
        # is still a dict; after encoding it is text in a format the counter
        # cannot parse. ⚠ Only an ABSENCE verdict counts, the one set
        # `session_journal` already keys on: `no_exact_match` and
        # `low_confidence_matches` carry the same field on answers that
        # returned rows.
        if isinstance(result, dict) and _is_absence_answer(result):
            _frame = _COUNT_FRAME.get()
            if _frame is not None:
                _frame["no_match"] = True

        # A hub symbol's impact preview can exceed the single-response limit
        # and be refused whole (L-412). Cut its lists to what fits, measured
        # on the exact text served below; a reply within the limit is left as
        # the same object, so it is served byte for byte as before.
        if name == "get_impact_preview" and isinstance(result, dict):
            try:
                from .encoding import encode_response as _encode_for_size
                from .security import get_max_response_bytes as _max_bytes
                from .tools.get_impact_preview import fit_to_response_limit

                def _served_text(r):
                    enc, enc_meta = _encode_for_size(name, r, _requested_format, repo=repo_arg)
                    if enc_meta.get("encoding") != "json":
                        return enc
                    return json.dumps(r, separators=(',', ':'))

                result = fit_to_response_limit(result, _served_text, _max_bytes())
            except Exception:
                # User-visible: the whole reply is then refused by the cap.
                logger.warning("impact preview size fit failed", exc_info=True)

        # Compact output encoding (MUNCH). Opt-in via `format` argument or
        # JCODEMUNCH_DEFAULT_FORMAT env; "auto" falls back to JSON unless
        # savings clear the gate threshold.
        try:
            from .encoding import encode_response
            from .storage.token_tracker import record_encoding_savings
            encoded, enc_meta = encode_response(name, result, _requested_format, repo=repo_arg)
            if enc_meta.get("encoding") != "json":
                saved = enc_meta.get("encoding_tokens_saved", 0)
                total_enc = record_encoding_savings(saved, base_path=storage_path, tool_name=name)
                if isinstance(result, dict):
                    m = result.setdefault("_meta", {})
                    m["encoding"] = enc_meta["encoding"]
                    m["encoding_tokens_saved"] = saved
                    m["total_encoding_tokens_saved"] = total_enc
                _record_response_tokens(encoded)
                return [TextContent(type="text", text=encoded)]
        except Exception:
            logger.debug("Compact encoding failed; emitting JSON", exc_info=True)

        _text = json.dumps(result, separators=(',', ':'))
        if isinstance(result, dict) and "error" in result:
            # In-band tool error (e.g. ambiguous/not-found repo, Unknown tool).
            # Carry the same JSON body but flag isError for clients that branch
            # on it (F-P01); the v1.108.30 passthrough already kept errors JSON.
            return _fail(_text)
        _record_response_tokens(_text)
        return [TextContent(type="text", text=_text)]

    except KeyError as e:
        _call_ok = False
        # A KeyError raised while extracting arguments in THIS dispatcher frame is
        # a genuine missing caller argument. A KeyError raised deeper — inside a
        # tool implementation (e.g. a dict-shape bug) — must NOT masquerade as a
        # schema/argument problem (#331). Distinguish by the originating frame.
        _tb = e.__traceback__
        while _tb is not None and _tb.tb_next is not None:
            _tb = _tb.tb_next
        _origin = _tb.tb_frame.f_code.co_filename if _tb is not None else ""
        if _origin and os.path.basename(_origin) != os.path.basename(__file__):
            logger.error("call_tool %s raised an internal KeyError", name, exc_info=True)
            payload = {
                "error": f"Internal error processing {name}",
                "summary": f"KeyError: {e}",
            }
            return _fail(json.dumps(payload, separators=(',', ':')))
        _missing_msg = f"Missing required argument: {e}. Check the tool schema for correct parameter names."
        if str(e).strip("'\"") == "repo" and _steer_state["repos"]:
            # Informed retry (v1.108.158): agents ordering without resident
            # schemas omit repo — name what this session has already resolved.
            _missing_msg += " This session has resolved: " + ", ".join(_steer_state["repos"]) + ". Pass repo=<one of these>."
        return _fail(json.dumps({"error": _missing_msg}, separators=(',', ':')))
    except _arg_contract.ArgumentError as exc:
        # The caller's arguments cannot form a call. Not an internal error, and
        # the reply names what was sent that the tool does not read, which is
        # usually why (`path=` for `file_path=`).
        _call_ok = False
        payload = {"error": str(exc)}
        try:
            _bad = _arg_contract.unrecognized_keys(arguments, _declared_arg_keys(name), name)
        except Exception:
            logger.debug("Argument-contract check failed", exc_info=True)
            _bad = []
        if _bad:
            payload["ignored_arguments"] = _bad
        return _fail(json.dumps(payload, separators=(',', ':')))
    except Exception as exc:
        _call_ok = False
        logger.error("call_tool %s failed", name, exc_info=True)
        summary = " ".join((str(exc).strip().splitlines() or [""])[0].split())
        summary = f"{type(exc).__name__}: {summary}" if summary else type(exc).__name__
        if len(summary) > 200:
            summary = f"{summary[:197].rstrip()}..."
        payload = {
            "error": f"Internal error processing {name}",
            "summary": summary,
        }
        return _fail(json.dumps(payload, separators=(',', ':')))
    finally:
        # Flush in-flight progress notifications BEFORE the response is
        # written (the SDK writes only after call_tool returns, and finally
        # runs before that). A progress notification trailing its response
        # is a protocol error to strict clients — Claude Code drops the
        # stdio connection / loses the tool result (#359).
        if _reporter_ref is not None:
            try:
                from .progress import drain_reporter, HeartbeatReporter
                # A heartbeat that already spoke closes the loop (#383) — an
                # operator told "still working after 120s" needs the line that
                # says it ended. ProgressReporter is deliberately NOT finished
                # here: its 100% send is the tool's to make, and synthesising
                # one would put a notification after the work it describes.
                if isinstance(_reporter_ref, HeartbeatReporter):
                    _reporter_ref.finish("ok" if _call_ok else "failed")
                await drain_reporter(_reporter_ref)
            except Exception:
                logger.debug("Progress drain failed for %s", name, exc_info=True)
        # An index written WHILE the tool ran (refresh on read's `in_progress`
        # worker, the in-process watcher) evicted the result cache before the
        # tool's own `cache_put`, so an answer computed from the old index
        # survived it. One check here, below every cached tool, instead of one
        # per tool: the next tool that caches inherits it.
        if _cache_epoch is not None:
            try:
                _result_cache_evict_if_written_since(_cache_epoch)
            except Exception:
                logger.debug("post-call cache eviction failed", exc_info=True)
        # Deferred auto-watch (#384): the tool has now indexed this folder, so
        # the watch task can start without repeating that work. Runs even when
        # the tool failed — add_folder is cheap and the watcher's own change
        # handling is what recovers a partial index.
        if _deferred_watch is not None:
            try:
                await _auto_watch_after_tool(_deferred_watch)
            except Exception:
                logger.debug("Deferred auto-watch failed", exc_info=True)


async def _run_server_with_watcher(
    server_coro_func,
    server_args: tuple,
    watcher_kwargs: dict,
    log_path: Optional[str] = None,
) -> None:
    """Run MCP server with a background watcher in the same event loop.

    Watcher runs in quiet mode (no stderr output). If log_path is provided,
    watcher output and errors go to that file. If log_path is "auto", a temp
    file is created in the system temp directory.
    """
    global _watcher_manager

    if watch_folders is None or WatcherManager is None:
        from .watcher import watchfiles_install_command

        raise ImportError(
            "watchfiles is required for --watcher. "
            f"Install it with: {watchfiles_install_command()}"
        )

    import tempfile

    # Resolve log file path
    if log_path == "auto":
        log_path = os.path.join(
            tempfile.gettempdir(),
            f"jcw_{os.getpid()}.log",
        )

    stop_event = asyncio.Event()

    _log_path = log_path

    # Open log file handle if provided
    _log_file_handle: Optional[IO] = None
    if _log_path:
        try:
            _log_file_handle = open(_log_path, "a", encoding="utf-8")
        except OSError as exc:
            logger.warning("Could not open watcher log %r: %s — continuing without log", _log_path, exc)
            _log_file_handle = None

    # Create WatcherManager and add initial paths
    manager = WatcherManager(
        debounce_ms=watcher_kwargs.get("debounce_ms", 200),
        use_ai_summaries=watcher_kwargs.get("use_ai_summaries", True),
        storage_path=watcher_kwargs.get("storage_path"),
        extra_ignore_patterns=watcher_kwargs.get("extra_ignore_patterns"),
        follow_symlinks=watcher_kwargs.get("follow_symlinks", False),
        context_providers=watcher_kwargs.get("context_providers", True),
        quiet=True,
        log_file_handle=_log_file_handle,
    )
    manager._stop_event = stop_event

    # Add initial paths
    initial_paths = watcher_kwargs.get("paths", [])
    for path in initial_paths:
        folder = Path(path).expanduser().resolve()
        if folder.is_dir():
            await manager.add_folder(str(folder))

    _watcher_manager = manager

    # Create manager run task (self-restarts on crash)
    manager_task = asyncio.create_task(
        manager.run(),
        name="watcher-manager",
    )

    try:
        await server_coro_func(*server_args)
    except asyncio.CancelledError:
        pass  # Clean shutdown via Ctrl+C
    finally:
        _watcher_manager = None
        stop_event.set()
        # Remove all folders
        for folder in list(manager._watched):
            await manager.remove_folder(folder)
        manager.stop()
        manager_task.cancel()
        try:
            await asyncio.wait_for(manager_task, timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            manager_task.cancel()
            try:
                await manager_task
            except asyncio.CancelledError:
                pass
        except (WatcherError, Exception) as exc:
            logger.warning("Watcher stopped with error: %s", exc)
        # Close log file handle
        if _log_file_handle is not None:
            try:
                _log_file_handle.close()
            except Exception:
                pass
        from .storage import IndexStore
        IndexStore(base_path=watcher_kwargs.get("storage_path") or os.environ.get("CODE_INDEX_PATH")).close()


# Seconds a stdio server whose parent is gone waits for its own cleanup before
# the process exits regardless (BACKLOG row 64).
_PARENT_GONE_GRACE_SECONDS = 3.0


def _exit_for_gone_parent(main_task, loop, gone_event, *, sleep=time.sleep, hard_exit=os._exit):
    """End a stdio server whose parent is gone (BACKLOG row 64).

    Cancels the run task so the normal cleanup runs, waits a short grace, and
    if the process is still here (the stdin read sits on a worker thread that
    cancellation cannot stop) runs the exit handlers and exits.

    ⚠ Nothing here may raise before the exit: the watch thread swallows a
    raise, and the server would then linger, which is the defect this exists
    to fix. The notice goes to stderr, whose reader may be the client that
    died, so a failed write is ignored (row 64 review round 2).
    ⚠ The exit handlers run once. A gate registered now runs FIRST if the main
    thread reaches its own shutdown (stdin EOF inside the grace): it takes the
    lock and so the forced path stands down; if the forced path took it first,
    the main thread blocks on it until the forced exit ends the process.
    """
    gone_event.set()
    if main_task is not None:
        try:
            loop.call_soon_threadsafe(main_task.cancel)
        except Exception:
            logger.debug("could not cancel the run task", exc_info=True)
    try:
        sys.stderr.write(
            "jcodemunch-mcp: the process that started this server is gone; "
            "exiting (JCODEMUNCH_PARENT_WATCH_SECONDS=0 turns this off).\n"
        )
        sys.stderr.flush()
    except Exception:
        logger.debug("stderr notice failed (its reader may be gone)", exc_info=True)

    lock = threading.Lock()
    forced = threading.current_thread()

    def _exit_gate() -> None:
        if threading.current_thread() is forced:
            return
        lock.acquire()

    atexit.register(_exit_gate)
    sleep(_PARENT_GONE_GRACE_SECONDS)
    if not lock.acquire(blocking=False):
        return  # the main thread is shutting down and runs the handlers itself
    try:
        atexit._run_exitfuncs()
    except Exception:
        logger.debug("exit handlers failed before the forced exit", exc_info=True)
    hard_exit(0)


async def run_stdio_server():
    """Run the MCP server over stdio (default)."""
    global _serves_one_client
    _serves_one_client = True
    import sys

    import anyio

    from mcp.server.stdio import stdio_server

    from .stdio_guard import claim_stdout

    # Suite parity with jdoc#110. Take the real stdout for JSON-RPC and point
    # fd 1 at stderr BEFORE anything else runs, so no library, thread or child
    # process can reach the framed stream. `tools/embed_repo.py` builds a
    # SentenceTransformer inside a tool call, and a first embed on a machine
    # without the model cached downloads it mid-request.
    #
    # ⚠ This does NOT retire the handshake watchdog below. Chatter written by a
    # launcher BEFORE this process starts — the uvx case that cost a paying
    # client 5h+ — is already in the pipe and cannot be retracted after exec.
    _private_stdout, _stdout_swapped = claim_stdout()

    print(f"jcodemunch-mcp {__version__} by jgravelle · https://github.com/jgravelle/jcodemunch-mcp", file=sys.stderr)
    if not _stdout_swapped:
        # ⚠ Worth saying out loud: this is the configuration where a stray
        # library write can still corrupt a response.
        print(
            "[jcodemunch-mcp] could not isolate stdout for JSON-RPC; library "
            "output on stdout may corrupt framing",
            file=sys.stderr,
        )
    logger.info(
        "startup version=%s transport=stdio storage=%s ai_summaries=%s",
        __version__,
        os.path.expanduser(os.environ.get("CODE_INDEX_PATH", "~/.code-index/")),
        _default_use_ai_summaries(),
    )
    # Version-drift probe: on first launch after upgrade, emit a one-line
    # hint pointing at the release notes. Silent on first-ever launch and
    # on any OS-level failure.
    try:
        from .version_check import check_and_announce
        check_and_announce()
    except Exception:
        logger.debug("version_check probe failed", exc_info=True)
    # Feature 10: Restore session state on startup
    _restore_session_state()
    # Log tier bundle / disabled_tools overlap warnings
    _log_startup_validation_warnings()

    # Handshake watchdog. If the client never reaches any of our MCP
    # handlers (list_tools, list_resources, list_prompts, get_prompt,
    # call_tool) within JCODEMUNCH_HANDSHAKE_TIMEOUT seconds, write a
    # one-line stderr hint. This catches stdio-channel corruption — the
    # paying-client report against Codex/rmcp where uvx chatter on stdout
    # made the client wait 5h+ for a frame that was never coming. Set
    # JCODEMUNCH_HANDSHAKE_TIMEOUT=0 to disable.
    global _handshake_event
    _handshake_event = asyncio.Event()
    try:
        _handshake_timeout = float(os.environ.get("JCODEMUNCH_HANDSHAKE_TIMEOUT", "5"))
    except (ValueError, TypeError):
        _handshake_timeout = 5.0

    async def _handshake_watchdog() -> None:
        if _handshake_timeout <= 0:
            return
        try:
            await asyncio.wait_for(_handshake_event.wait(), timeout=_handshake_timeout)
        except asyncio.TimeoutError:
            sys.stderr.write(
                f"[jcodemunch-mcp] handshake not completed after "
                f"{_handshake_timeout:.0f}s — the client has not called any MCP "
                f"handler. If you spawn this server via `uvx`, stdout chatter "
                f"from package resolution can corrupt the JSON-RPC channel for "
                f"strict clients (notably Codex/rmcp). Workarounds: "
                f"(1) install the binary with `pip install jcodemunch-mcp` and "
                f"point your client at it directly, or (2) set UV_NO_PROGRESS=1 "
                f"UV_QUIET=1 in the spawn env. Set JCODEMUNCH_HANDSHAKE_TIMEOUT=0 "
                f"to silence this warning.\n"
            )
            sys.stderr.flush()
        except asyncio.CancelledError:
            pass

    _watchdog_task = asyncio.create_task(_handshake_watchdog())

    # BACKLOG row 64: stdin EOF ends this server, but a client that dies while
    # something else holds the pipe open sends no EOF. When the parent is gone
    # the run task is cancelled so the cleanup below runs; the stdin read sits
    # on a worker thread cancellation cannot stop, so the process exits after
    # a short grace if it is still here.
    from . import parent_watch as _parent_watch

    _main_task = asyncio.current_task()
    _loop = asyncio.get_running_loop()
    _parent_gone = threading.Event()

    def _on_parent_gone() -> None:
        _exit_for_gone_parent(_main_task, _loop, _parent_gone)

    _parent_watch.start(_on_parent_gone)

    try:
        _stdout_arg = (
            anyio.wrap_file(_private_stdout) if _private_stdout is not None else None
        )
        _looked = _startup_lookup()  # one resolve_repo call feeds both startup readers
        async with stdio_server(stdout=_stdout_arg) as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                _initialization_options(
                    indexed_files=_indexed_here(looked=_looked),
                    separate_copy=_separate_copy_here(_looked),
                ),
            )
    except asyncio.CancelledError:
        if not _parent_gone.is_set():
            raise
    finally:
        if not _watchdog_task.done():
            _watchdog_task.cancel()
        from .storage import IndexStore
        IndexStore(base_path=os.environ.get("CODE_INDEX_PATH")).close()


def _unresolved_http_token_message() -> Optional[str]:
    """The refusal text when JCODEMUNCH_HTTP_TOKEN holds an unresolved keyring reference (L-430)."""
    from . import credentials as _creds

    ref = _creds.unresolved_keyring_reference("JCODEMUNCH_HTTP_TOKEN")
    if ref is None:
        return None
    return (
        f"not starting. JCODEMUNCH_HTTP_TOKEN names a keyring entry ({ref}) that could "
        "not be read, so there is no token to check clients against. The log says why "
        "the lookup failed.\nStore the entry with `jcodemunch-mcp keyring set <name>`, "
        "or set JCODEMUNCH_HTTP_TOKEN to the token itself."
    )


def _refuse_unresolved_http_token() -> None:
    """Exit before an HTTP transport binds if its token is an unresolved keyring reference (L-430)."""
    message = _unresolved_http_token_message()
    if message is not None:
        print(f"ERROR: {message}", file=sys.stderr)
        sys.exit(1)


def _make_auth_middleware():
    """Return a Starlette middleware class that checks JCODEMUNCH_HTTP_TOKEN if set."""
    message = _unresolved_http_token_message()
    if message is not None:
        # Never build a token check around the reference text (L-430).
        raise RuntimeError(message)
    token = os.environ.get("JCODEMUNCH_HTTP_TOKEN")
    if not token:
        return None

    from starlette.middleware import Middleware
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    class BearerAuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            auth = request.headers.get("authorization", "")
            if not hmac.compare_digest(auth, f"Bearer {token}"):
                return JSONResponse(
                    {"error": "Unauthorized. Set Authorization: Bearer <JCODEMUNCH_HTTP_TOKEN> header."},
                    status_code=401,
                )
            return await call_next(request)

    return Middleware(BearerAuthMiddleware)


def _make_rate_limit_middleware():
    """Return a Starlette middleware that rate-limits by IP (optional, opt-in).

    Reads the `rate_limit` config key through the config loader, which fills
    it from JCODEMUNCH_RATE_LIMIT only when config.jsonc does not set it and
    drops an unparseable env value. That is the order CONFIGURATION.md
    documents and the one `jcodemunch-mcp config` displays. Value is max
    requests per minute per client IP. 0 or unset disables rate limiting
    (default — no behaviour change for existing deployments).

    Only the env var used to be read here, so a limit set in config.jsonc never
    applied, and `config` showed a limit the server did not enforce.

    Returns a Middleware instance, or None when rate limiting is disabled.
    """
    raw = config_module.get("rate_limit", 0)
    try:
        limit = int(raw)
    except (ValueError, TypeError):
        limit = 0
    if limit <= 0:
        return None

    import collections
    import time as _time

    from starlette.middleware import Middleware
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    _WINDOW = 60.0  # seconds
    _buckets: dict[str, collections.deque] = {}

    # Hard cap on tracked IPs so a botnet/rotating-NAT client cannot bloat
    # the bucket dict indefinitely. When full, evict the oldest-touched entry.
    _MAX_TRACKED_IPS = 10_000
    _last_touched: dict[str, float] = {}

    class RateLimitMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            ip = request.client.host if request.client else "unknown"
            now = _time.monotonic()
            bucket = _buckets.setdefault(ip, collections.deque())
            _last_touched[ip] = now
            # Evict timestamps outside the sliding window
            while bucket and now - bucket[0] >= _WINDOW:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = int(_WINDOW - (now - bucket[0])) + 1
                return JSONResponse(
                    {"error": f"Rate limit exceeded. Max {limit} requests per minute per IP."},
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.append(now)
            # If the bucket is now empty after window-eviction, drop the IP
            # entry entirely so cold IPs don't accumulate forever.
            if not bucket:
                _buckets.pop(ip, None)
                _last_touched.pop(ip, None)
            elif len(_buckets) > _MAX_TRACKED_IPS:
                # Cap exceeded: evict the least-recently-touched IP.
                oldest_ip = min(_last_touched, key=_last_touched.get)
                _buckets.pop(oldest_ip, None)
                _last_touched.pop(oldest_ip, None)
            return await call_next(request)

    return Middleware(RateLimitMiddleware)


async def run_sse_server(host: str, port: int):
    """Run the MCP server with SSE transport (persistent HTTP mode)."""
    _refuse_unresolved_http_token()
    import sys
    try:
        import uvicorn
        from starlette.applications import Starlette
        from starlette.requests import Request
        from starlette.routing import Mount, Route
    except ImportError as e:
        raise ImportError(
            f"SSE transport requires additional packages: {e}. "
            'Install them with: pip install "jcodemunch-mcp[http]"'
        ) from e
    from mcp.server.sse import SseServerTransport

    sse_transport = SseServerTransport("/messages/")

    async def handle_sse(request: Request):
        async with sse_transport.connect_sse(
            request.scope, request.receive, request._send
        ) as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                _initialization_options(),
            )

    middleware = []
    auth_mw = _make_auth_middleware()
    if auth_mw:
        middleware.append(auth_mw)
    else:
        from .http_guard import make_middleware as _make_host_guard
        middleware.append(_make_host_guard(host))
    rate_mw = _make_rate_limit_middleware()
    if rate_mw:
        middleware.append(rate_mw)

    # Phase 6: optional /runtime/* live-ingest routes (off by default; gated
    # by runtime_ingest_enabled config + JCODEMUNCH_HTTP_TOKEN auth).
    from .runtime.http_routes import make_runtime_routes
    from .org.http_routes import make_org_routes
    runtime_routes = make_runtime_routes()
    org_routes = make_org_routes()

    starlette_app = Starlette(
        routes=[
            Route("/sse", endpoint=handle_sse),
            Mount("/messages/", app=sse_transport.handle_post_message),
            *runtime_routes,
            *org_routes,
        ],
        middleware=middleware,
    )

    print(
        f"jcodemunch-mcp {__version__} by jgravelle · SSE server at http://{host}:{port}/sse",
        file=sys.stderr,
    )
    print(
        "NOTICE: the SSE transport is deprecated by the MCP 2026-07-28 spec and will "
        "eventually leave MCP SDKs. Prefer `serve --transport streamable-http` when "
        "your MCP client supports it; SSE keeps working here until hosts migrate.",
        file=sys.stderr,
    )
    if not os.environ.get("JCODEMUNCH_HTTP_TOKEN") and host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"WARNING: SSE bound to non-loopback host {host!r} without "
            f"JCODEMUNCH_HTTP_TOKEN — anyone on the network can drive this MCP server. "
            f"Set JCODEMUNCH_HTTP_TOKEN to require bearer auth.",
            file=sys.stderr,
        )
    logger.info(
        "startup version=%s transport=sse host=%s port=%d storage=%s",
        __version__, host, port,
        os.path.expanduser(os.environ.get("CODE_INDEX_PATH", "~/.code-index/")),
    )
    _note_adaptive_tiering_transport("sse")
    _log_startup_validation_warnings()
    # Feature 10: Restore session state on startup
    _restore_session_state()
    config = uvicorn.Config(starlette_app, host=host, port=port, log_level="warning")
    await uvicorn.Server(config).serve()


async def run_streamable_http_server(host: str, port: int):
    """Run the MCP server with streamable-http transport (persistent HTTP mode)."""
    _refuse_unresolved_http_token()
    import sys
    import uuid
    try:
        import uvicorn
        from starlette.applications import Starlette
        from starlette.requests import Request
        from starlette.routing import Route
    except ImportError as e:
        raise ImportError(
            f"Streamable-http transport requires additional packages: {e}. "
            'Install them with: pip install "jcodemunch-mcp[http]"'
        ) from e
    from mcp.server.streamable_http import StreamableHTTPServerTransport, MCP_SESSION_ID_HEADER

    # Session registry: session_id -> (transport, background_task)
    # Keeps server.run() alive across multiple HTTP requests from the same client.
    _sessions: dict[str, StreamableHTTPServerTransport] = {}
    _session_tasks: dict[str, asyncio.Task] = {}  # type: ignore[type-arg]
    _session_last_seen: dict[str, float] = {}

    # Resource caps. A misbehaving or hostile client must not be able to
    # balloon process memory by opening sessions and never sending DELETE.
    try:
        _MAX_SESSIONS = int(os.environ.get("JCODEMUNCH_MAX_SESSIONS", "1024"))
    except (ValueError, TypeError):
        _MAX_SESSIONS = 1024
    try:
        _SESSION_IDLE_TIMEOUT = float(os.environ.get("JCODEMUNCH_SESSION_IDLE_TIMEOUT", "300"))
    except (ValueError, TypeError):
        _SESSION_IDLE_TIMEOUT = 300.0

    def _drop_session(sid: str) -> None:
        _sessions.pop(sid, None)
        _session_last_seen.pop(sid, None)
        _forget_http_session(sid)
        t = _session_tasks.pop(sid, None)
        if t and not t.done():
            t.cancel()

    async def _idle_session_sweeper() -> None:
        import time as _t
        try:
            while True:
                await asyncio.sleep(max(30.0, _SESSION_IDLE_TIMEOUT / 4))
                now = _t.monotonic()
                stale = [
                    sid for sid, ts in list(_session_last_seen.items())
                    if now - ts > _SESSION_IDLE_TIMEOUT
                ]
                for sid in stale:
                    logger.info("evicting idle MCP session %s (idle > %.0fs)", sid, _SESSION_IDLE_TIMEOUT)
                    _drop_session(sid)
        except asyncio.CancelledError:
            pass

    asyncio.create_task(_idle_session_sweeper())

    # Sentinel response: transport.handle_request() already wrote to the ASGI
    # send callable, so Starlette's endpoint wrapper must not send anything
    # else.  Returning this instead of None prevents the "NoneType is not
    # callable" TypeError.
    class _AlreadySent:
        async def __call__(self, scope, receive, send):
            pass

    _ALREADY_SENT = _AlreadySent()

    async def handle_mcp(request: Request):
        import time as _t
        session_id = request.headers.get(MCP_SESSION_ID_HEADER)

        # Route to existing session if client sent a session ID we recognise.
        if session_id and session_id in _sessions:
            transport = _sessions[session_id]
            _session_last_seen[session_id] = _t.monotonic()
            await transport.handle_request(request.scope, request.receive, request._send)
            # Clean up terminated sessions (e.g. after DELETE).
            if transport._terminated:
                _drop_session(session_id)
            return _ALREADY_SENT

        # Reject new sessions when the cap is reached so a noisy client cannot
        # exhaust memory / asyncio task slots.
        if len(_sessions) >= _MAX_SESSIONS:
            from starlette.responses import Response as StarletteResponse
            return StarletteResponse(
                f"Server at session capacity (max {_MAX_SESSIONS}); retry later.",
                status_code=503,
                headers={"Retry-After": "30"},
            )

        # New session — capture the caller's auth principal into this request's
        # context BEFORE spawning the session task: create_task copies the
        # context, so every handler in the session inherits it. The transport
        # session id captured below wins over it in _session_key(); the
        # principal takes over only when session ids stop being issued.
        _HTTP_PRINCIPAL.set(_principal_from_authorization(request.headers.get("authorization")))
        if _HTTP_PRINCIPAL.get() is None:
            _note_no_principal_session()

        # Generate a unique ID so the transport enforces it on all subsequent
        # requests, preventing cross-session pollution.
        new_id = uuid.uuid4().hex
        transport = StreamableHTTPServerTransport(mcp_session_id=new_id)
        # (#1491) Read off the transport, not `new_id`: a stateless transport
        # issues no id, and then the principal above is the key again.
        _HTTP_TRANSPORT_SESSION.set(getattr(transport, "mcp_session_id", None))
        _sessions[new_id] = transport
        _session_last_seen[new_id] = _t.monotonic()

        # streams_ready is set once transport.connect() has initialised its
        # internal memory streams.  We must wait for it before calling
        # handle_request(), which writes to those streams.
        streams_ready: asyncio.Event = asyncio.Event()

        async def _session_runner() -> None:
            try:
                async with transport.connect() as (read_stream, write_stream):
                    streams_ready.set()
                    await server.run(
                        read_stream,
                        write_stream,
                        _initialization_options(),
                    )
            except asyncio.CancelledError:
                pass
            finally:
                _sessions.pop(new_id, None)
                _session_tasks.pop(new_id, None)
                _session_last_seen.pop(new_id, None)
                _forget_http_session(new_id)

        task = asyncio.create_task(_session_runner())
        _session_tasks[new_id] = task

        try:
            # Wait up to 10 s for the transport to be ready.
            await asyncio.wait_for(streams_ready.wait(), timeout=10.0)
        except asyncio.TimeoutError:
            _drop_session(new_id)
            from starlette.responses import Response as StarletteResponse
            return StarletteResponse("Session setup timed out", status_code=500)

        try:
            await transport.handle_request(request.scope, request.receive, request._send)
        except Exception:
            task.cancel()
            raise
        return _ALREADY_SENT

    middleware = []
    auth_mw = _make_auth_middleware()
    if auth_mw:
        middleware.append(auth_mw)
    else:
        from .http_guard import make_middleware as _make_host_guard
        middleware.append(_make_host_guard(host))
    rate_mw = _make_rate_limit_middleware()
    if rate_mw:
        middleware.append(rate_mw)

    # Phase 6: optional /runtime/* live-ingest routes (off by default).
    from .runtime.http_routes import make_runtime_routes
    from .org.http_routes import make_org_routes
    runtime_routes = make_runtime_routes()
    org_routes = make_org_routes()

    starlette_app = Starlette(
        routes=[
            Route("/mcp", endpoint=handle_mcp, methods=["GET", "POST", "DELETE"]),
            *runtime_routes,
            *org_routes,
        ],
        middleware=middleware,
    )

    print(
        f"jcodemunch-mcp {__version__} by jgravelle · streamable-http server at http://{host}:{port}/mcp",
        file=sys.stderr,
    )
    if not os.environ.get("JCODEMUNCH_HTTP_TOKEN") and host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"WARNING: streamable-http bound to non-loopback host {host!r} without "
            f"JCODEMUNCH_HTTP_TOKEN — anyone on the network can drive this MCP server. "
            f"Set JCODEMUNCH_HTTP_TOKEN to require bearer auth.",
            file=sys.stderr,
        )
    logger.info(
        "startup version=%s transport=streamable-http host=%s port=%d storage=%s",
        __version__, host, port,
        os.path.expanduser(os.environ.get("CODE_INDEX_PATH", "~/.code-index/")),
    )
    _note_adaptive_tiering_transport("streamable-http")
    _log_startup_validation_warnings()
    # Feature 10: Restore session state on startup
    _restore_session_state()
    config = uvicorn.Config(starlette_app, host=host, port=port, log_level="warning")
    await uvicorn.Server(config).serve()


def _resolve_log_config(args) -> "tuple[str, Optional[str]]":
    """Resolve (level_name, log_file) with precedence: an explicit CLI flag, then
    the env var (JCODEMUNCH_LOG_LEVEL / JCODEMUNCH_LOG_FILE), then the persisted
    config key (log_level / log_file), then the hardcoded default.

    The config fallback lets `config set log_file <path>` drive logging without
    an env-block or MCP-config edit (e.g. when the jMunch Console enables it),
    while an explicit env var or CLI flag from the launching client still wins.
    Additive: with no env/CLI/config set, this resolves to WARNING + stderr,
    exactly as before."""
    from . import config as _cfg
    level_name = (
        getattr(args, "log_level", None)
        or os.environ.get("JCODEMUNCH_LOG_LEVEL")
        or _cfg.get("log_level", "WARNING")
        or "WARNING"
    )
    log_file = (
        getattr(args, "log_file", None)
        or os.environ.get("JCODEMUNCH_LOG_FILE")
        or _cfg.get("log_file", None)
    )
    return str(level_name).upper(), log_file


def _resolve_serve_endpoint(args) -> "tuple[str, str, int]":
    """Resolve (transport, host, port) for `serve` with precedence: an explicit
    CLI flag, then the env var (JCODEMUNCH_TRANSPORT / _HOST / _PORT), then the
    persisted config key (transport / host / port), then the hardcoded default.

    Without this, config.jsonc transport/host/port were inert at serve time —
    argparse read only the env var and the config keys were never consulted, so
    a client-launched server could not be pointed at a configured endpoint via
    config alone. An explicit CLI flag or env var from the launching client
    still wins. The serve argparse defaults are None so an unset flag is
    distinguishable from a deliberately-passed value."""
    from . import config as _cfg

    def _as_port(raw) -> "Optional[int]":
        if raw is None or raw == "":
            return None
        try:
            return int(raw)
        except (ValueError, TypeError):
            return None

    transport = (
        getattr(args, "transport", None)
        or os.environ.get("JCODEMUNCH_TRANSPORT")
        or _cfg.get("transport", None)
        or "stdio"
    )
    host = (
        getattr(args, "host", None)
        or os.environ.get("JCODEMUNCH_HOST")
        or _cfg.get("host", None)
        or "127.0.0.1"
    )
    port = (
        (args.port if getattr(args, "port", None) is not None else None)
        or _as_port(os.environ.get("JCODEMUNCH_PORT"))
        or _as_port(_cfg.get("port", None))
        or 8901
    )
    return str(transport), str(host), int(port)


def _log_file_handler(log_path: Path) -> logging.Handler:
    """The handler for a configured log file.

    ⚠ #1627: under the managed watcher service (`service_log`) the configured
    file is NOT opened. Its records go to stderr, which the service captures
    into its own size-bounded log, so that log has exactly one writer.
    "Under the service" includes the Windows trampoline's child, whose stderr
    is a pipe to the parent: it is told by `SERVICE_ENV`, not by its own
    streams. Everywhere else a configured log file behaves as before.

    ⚠⚠ Review round 4: rotating the configured file instead was wrong. A
    `log_file` key or `JCODEMUNCH_LOG_FILE` is global, so an MCP server started
    by the editor holds a plain `FileHandler` on the same file; the service's
    rotation was refused by that handle, emptied the file in place and erased
    the other process's lines (Windows), or renamed its open file out from
    under it (POSIX). A file another process may write is not ours to rotate.
    """
    from .service_log import service_log_path

    if service_log_path() is None:
        return logging.FileHandler(log_path)
    return logging.StreamHandler()


def _log_file_ignored_by_service(log_path: Path) -> Optional[Path]:
    """The service log, when the service is running and `log_path` is another file."""
    from .service_log import service_log_path

    service_log = service_log_path()
    if service_log is None:
        return None
    try:
        if log_path.resolve() == service_log.resolve():
            return None
    except OSError:
        logger.debug("could not compare the log file with the service log", exc_info=True)
    return service_log


def _setup_logging(args) -> None:
    """Configure logging from CLI args / env / config (see _resolve_log_config)."""
    level_name, log_file = _resolve_log_config(args)
    log_level = getattr(logging, level_name, logging.WARNING)
    handlers: list[logging.Handler] = []
    if log_file:
        log_path = Path(log_file).expanduser()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(_log_file_handler(log_path))
    else:
        handlers.append(logging.StreamHandler())

    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    if log_file:
        service_log = _log_file_ignored_by_service(Path(log_file).expanduser())
        if service_log is not None:
            logging.getLogger(__name__).warning(
                "log file %s is not written under the login service; its records are in %s",
                log_file,
                service_log,
            )

    extra_ext = os.environ.get("JCODEMUNCH_EXTRA_EXTENSIONS", "")
    if extra_ext:
        logging.getLogger(__name__).info("JCODEMUNCH_EXTRA_EXTENSIONS: %s", extra_ext)


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    """Add logging args shared by all subcommands."""
    # Defaults are None so _resolve_log_config can apply the full precedence
    # chain (CLI flag > env var > log_level/log_file config key > default).
    parser.add_argument(
        "--log-level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Log level. Precedence: this flag, then JCODEMUNCH_LOG_LEVEL, then the log_level config key, then WARNING.",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="Log file path. Precedence: this flag, then JCODEMUNCH_LOG_FILE, then the log_file config key, then stderr.",
    )


# Quick-start steps as DATA, not literal lines (#506).
#
# ⚠⚠ #495 filtered `### All tools` and left this section as six fixed strings
# that no filter reached, so the guide could still instruct a caller to run a
# tool `call_tool` rejects. **Fixing the reported section and leaving an
# adjacent one with the identical defect is the failure mode this project keeps
# hitting** — the same shape as #495's own "the filtering existed and a second
# generator walked around it".
#
# Each entry is (tools named, text, alternatives). A step whose tool will not
# dispatch is dropped whole and the remainder RENUMBERED, so the list never
# shows a gap or an orphaned continuation line.
_QUICK_START_STEPS: tuple[tuple[tuple[str, ...], str, tuple[tuple[str, str], ...]], ...] = (
    (
        ("list_repos",),
        "`list_repos` — check if the project is indexed.",
        (("index_folder", "local"), ("index_repo", "GitHub URL")),
    ),
    (
        ("search_symbols",),
        "`search_symbols` — find functions/classes by name or description.",
        (),
    ),
    (
        ("get_context_bundle",),
        "`get_context_bundle` — symbol source + imports in one call.",
        (),
    ),
    (
        ("search_text",),
        "`search_text` — full-text/regex search for literals and comments.",
        (),
    ),
)


def _quick_start_lines(active: Optional[set]) -> list[str]:
    """Numbered quick-start steps, restricted to tools that will dispatch.

    ``active`` of ``None`` means no filtering is needed and the output is
    byte-identical to the pre-#506 literal.
    """
    def _ok(name: str) -> bool:
        return active is None or name in active

    out: list[str] = []
    step = 0
    for tools, text, alternatives in _QUICK_START_STEPS:
        if not all(_ok(t) for t in tools):
            continue
        step += 1
        out.append(f"{step}. {text}")
        available = [f"`{t}` ({label})" for t, label in alternatives if _ok(t)]
        if available:
            out.append("   If not: " + " or ".join(available) + ".")
    return out


def _generate_claude_md_snippet(missing_only: bool = False) -> str:
    """Return the recommended CLAUDE.md prompt-policy snippet.

    When *missing_only* is True, reads ~/.claude/CLAUDE.md and returns only
    the tools not yet mentioned in it (as a minimal addendum block).
    Returns an empty string when the file is already fully up to date.
    """
    all_tools = list(_CANONICAL_TOOL_NAMES)

    if missing_only:
        claude_md = Path.home() / ".claude" / "CLAUDE.md"
        if claude_md.exists():
            content = claude_md.read_text(encoding="utf-8", errors="replace")
            missing = [t for t in all_tools if t not in content]
            if not missing:
                return ""
            tool_lines = "\n".join(f"- {t}" for t in missing)
            return (
                f"<!-- jcodemunch-mcp: add these new tools to your existing snippet -->\n"
                f"{tool_lines}\n"
            )
        # Fall through to full generation if CLAUDE.md doesn't exist yet

    # Group tools by category for readability (single source: module constant).
    # Under the front door the server advertises order/menu/route, so a snippet
    # naming ~90 tools directly describes calls the client never offers the
    # model (#397). The catalogue is still reachable, via `menu` and via this
    # guide's own listing, but the WORKFLOW an agent should follow is different,
    # and the workflow is what a policy snippet exists to convey.
    if not missing_only and _effective_surface() == "counter":
        try:
            from .cli.init import _CLAUDE_MD_POLICY_COUNTER
            return _CLAUDE_MD_POLICY_COUNTER
        except Exception:
            logger.debug("front-door snippet unavailable; using the full one", exc_info=True)

    categories = _SNIPPET_TOOL_CATEGORIES

    # #495: filter to what this process will actually dispatch.
    #
    # ⚠⚠ `disabled_tools` ships as `["test_summarizer"]`, so at SHIPPED DEFAULTS
    # this guide advertised a tool `call_tool` then refuses — an agent reads the
    # name here, calls it, and gets an error before the handler runs. Nothing
    # about that is configuration-dependent; it was the out-of-the-box state.
    #
    # ⚠⚠ The filtering already existed and a SECOND generator walked around it.
    # Commit e086e9a ("claude-md respects tool_profile and disabled_tools", #242)
    # added exactly this to `cli/init.py`, which is why the CLI policy path
    # filters correctly today. This function is the other generator and never
    # received it. **Reuse `_get_active_tools` rather than writing a third
    # filter** — a copy is how these two drifted apart in the first place.
    #
    # ⚠ Profile is honoured too, not just `disabled_tools`. The registered
    # description promises the guide "Matches the active tool surface, tier and
    # disabled_tools", and `tier` is the profile. A profile-hidden tool stays
    # dispatchable by name, so naming it costs context rather than erroring
    # (#397) — a weaker harm than the reported one, and the same promise.
    try:
        from .cli.init import _get_active_tools
        _active = _get_active_tools()
    except Exception:
        logger.debug("active-tool filter unavailable; listing all", exc_info=True)
        _active = None
    if _active is not None:
        categories = [
            (cat, [t for t in tools if t in _active])
            for cat, tools in categories
        ]
        # A category emptied by filtering is dropped whole; a bare "**Search:**"
        # with nothing after it reads as a surface with no tools in it.
        categories = [(cat, tools) for cat, tools in categories if tools]

    from . import __version__ as _ver
    lines = [
        f"## jcodemunch-mcp (v{_ver})",
        "",
        "Use jcodemunch-mcp tools where an index is the cheaper route: references, impact, "
        "call hierarchy, and symbol lookup in a large repository. On a small repository the "
        "built-in Grep/Read/Glob are usually cheaper for finding and reading code.",
        "",
        "### Quick start",
        *_quick_start_lines(_active),
        "",
        "### All tools",
    ]
    for cat, tools in categories:
        lines.append(f"**{cat}:** " + ", ".join(f"`{t}`" for t in tools))
    lines.append("")
    lines.append("The built-in tools stay the right choice for a file you are about to edit.")
    lines.append("")
    return "\n".join(lines)


def _run_claude_md(generate: bool = False, fmt: str = "full", refresh: bool = False,
                   yes: bool = False, dry_run: bool = False, match_server: bool = False) -> int:
    """Output the recommended CLAUDE.md snippet for the current tool set.

    ``refresh`` replaces an installed policy block that differs from this
    version's, after showing the diff and asking (cli/policy_refresh.py).
    """
    if refresh:
        from .cli.policy_refresh import run_refresh

        return run_refresh(yes=yes, dry_run=dry_run, match_server=match_server)
    if fmt == "policy":
        # (#871) The exact block `init` installs and `config --check` compares
        # against. `full` is a different generator's text, and replacing an
        # installed block with it would make the drift permanent.
        from .cli.init import ensure_config_loaded
        from .cli.policy import active_policy

        ensure_config_loaded()
        _policy_text = active_policy()
        print(_policy_text, end="" if _policy_text.endswith("\n") else "\n")
        return 0
    missing_only = fmt == "append"
    snippet = _generate_claude_md_snippet(missing_only=missing_only)
    if missing_only and not snippet:
        import sys as _sys
        print("CLAUDE.md is already up to date — no new tools to add.", file=_sys.stderr)
        return 0
    print(snippet, end="")
    return 0


def _run_config(check: bool = False, init: bool = False, upgrade: bool = False) -> None:
    """Print the current effective configuration to stdout, or initialize config file."""
    from . import config as _cfg
    from . import __version__

    # Project-aware getter wrapper (issue #300 follow-up, surfaced by @slazarov).
    # If cwd has a .jcodemunch.jsonc, load it and route _cfg.get() through a
    # shim that injects repo=cwd when callers don't pass one explicitly. Without
    # this, `config --check` reports the project file as valid but the printed
    # config values still come from _GLOBAL_CONFIG alone, so any project-level
    # override is silently invisible in diagnostic output.
    _project_repo_key: Optional[str] = None
    _project_loaded_keys: set = set()
    _project_ignored_keys: set = set()
    _project_config_path_for_display = Path.cwd() / ".jcodemunch.jsonc"
    if _project_config_path_for_display.is_file():
        try:
            _cfg.load_project_config(str(Path.cwd()))
            _project_repo_key = str(Path.cwd().resolve())
            try:
                # Only the keys the project file sets AND that apply: a key the
                # off-never-on rule ignores is not an override.
                _project_loaded_keys, _project_ignored_keys = _cfg.project_keys_in_effect(str(Path.cwd()))
            except Exception:
                _project_loaded_keys = set()
        except Exception:
            _project_repo_key = None
            _project_loaded_keys = set()

    class _ProjectAwareCfg:
        """Routes get() through the project-merged config when cwd has one."""
        def __init__(self, module, repo):
            self.__dict__["_mod"] = module
            self.__dict__["_repo"] = repo

        def get(self, key, default=None, repo=None):
            if repo is None:
                repo = self._repo
            return self._mod.get(key, default, repo=repo)

        def __getattr__(self, name):
            return getattr(self._mod, name)

    _cfg = _ProjectAwareCfg(_cfg, _project_repo_key)

    # Handle --upgrade
    if upgrade:
        storage_path = os.environ.get("CODE_INDEX_PATH", str(Path.home() / ".code-index"))
        config_path = Path(storage_path) / "config.jsonc"

        if not config_path.exists():
            print(f"No config file found at: {config_path}")
            print("Run `config --init` first to create one.")
            return

        added, warnings = _cfg.upgrade_config(config_path)
        if not added:
            print(f"Config is already up to date (version bumped to {__version__}).")
        else:
            print(f"Upgraded config to {__version__}. Added {len(added)} missing key(s):")
            for key in added:
                print(f"  + {key}")
        for w in warnings:
            print(f"  warning: {w}")
        return

    # Handle --init
    if init:
        storage_path = os.environ.get("CODE_INDEX_PATH", str(Path.home() / ".code-index"))
        config_path = Path(storage_path) / "config.jsonc"

        if config_path.exists():
            print(f"Config file already exists: {config_path}")
            print("Refusing to overwrite. Remove it first or use --check to validate it.")
            return

        config_path.parent.mkdir(parents=True, exist_ok=True)
        template = _cfg.generate_template()
        config_path.write_text(template, encoding="utf-8")
        print(f"Created config template: {config_path}")
        print("Edit it to customize jcodemunch-mcp settings.")
        return

    # Load config to get effective values
    _cfg.load_config()
    if _project_repo_key is not None:
        # Again, now the user's own config is loaded: whether a project key
        # applies depends on it.
        try:
            _project_loaded_keys, _project_ignored_keys = _cfg.project_keys_in_effect(str(Path.cwd()))
        except Exception:
            logger.debug("Could not resolve the project config keys in effect", exc_info=True)

    tty = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
    enc = getattr(sys.stdout, "encoding", "ascii") or "ascii"

    def _safe(s, fallback):
        try:
            s.encode(enc)
            return s
        except (UnicodeEncodeError, LookupError):
            return fallback

    CHECK = _safe("✓", "OK")
    CROSS = _safe("✗", "!!")
    WARN  = _safe("!", "!")

    def dim(s):   return f"\033[2m{s}\033[0m" if tty else s
    def bold(s):  return f"\033[1m{s}\033[0m" if tty else s
    def green(s): return f"\033[32m{s}\033[0m" if tty else s
    def yellow(s): return f"\033[33m{s}\033[0m" if tty else s
    def red(s):   return f"\033[31m{s}\033[0m" if tty else s

    COL = 36

    def row(name, value, source="default"):
        tag = dim(f" [{source}]") if source != "default" else dim(" (default)")
        print(f"  {name:<{COL}} {value}{tag}")

    def env(var, default=""):
        val = os.environ.get(var)
        return (val if val is not None else default), (val is None)

    def section(title):
        print(f"\n{bold(title)}")

    def cfg_row(name, key, default, source=None, fmt=None):
        """Display a config value with source indicator."""
        val = _cfg.get(key, default)
        if fmt:
            val = fmt(val)
        effective_source = source or "default"
        print(f"  {name:<{COL}} {val}{dim(f' [{effective_source}]')}")

    print(bold(f"jcodemunch-mcp {__version__} — configuration"))

    # ── Config File ───────────────────────────────────────────────────────
    section("Config File")
    storage_path = os.environ.get("CODE_INDEX_PATH", str(Path.home() / ".code-index"))
    config_path = Path(storage_path) / "config.jsonc"
    if config_path.exists():
        print(f"  {green(CHECK)} config.jsonc found: {config_path}")
    else:
        print(f"  {yellow(WARN)} config.jsonc not found: {config_path}")
        print(f"  {dim('  Using defaults + env var fallbacks. Run `config --init` to create a config file.')}")
    # Project-level .jcodemunch.jsonc visibility (jdoc #300 follow-up).
    if _project_repo_key is not None:
        print(
            f"  {green(CHECK)} .jcodemunch.jsonc loaded from cwd: {_project_config_path_for_display} "
            f"{dim(f'({len(_project_loaded_keys)} key(s) override global)')}"
        )
        if _project_ignored_keys:
            print(
                f"  {yellow(WARN)} .jcodemunch.jsonc keys ignored (a project file may turn "
                f"these off, never on): {', '.join(sorted(_project_ignored_keys))}"
            )
    elif _project_config_path_for_display.is_file():
        print(
            f"  {yellow(WARN)} .jcodemunch.jsonc present but failed to load: "
            f"{_project_config_path_for_display}"
        )

    # ── Indexing ──────────────────────────────────────────────────────────
    section("Indexing")
    # Detect source for each config key
    # Check the actual config file content (if exists) to determine if a key was
    # explicitly set in config vs defaulted
    _loaded_keys: set = set()
    if config_path.exists():
        try:
            content = config_path.read_text(encoding="utf-8")
            stripped = _cfg._strip_jsonc(content)
            import json as _json
            _loaded_keys = set(_json.loads(stripped).keys())
        except Exception:
            pass

    def _detect_source(key, default):
        if key in _project_loaded_keys:
            return "project"
        if key in _loaded_keys:
            return "config"
        env_var = next((e for e, c in _cfg.ENV_VAR_MAPPING.items() if c == key), None)
        if env_var and os.environ.get(env_var) is not None:
            return "env"
        return "default"

    def _fmt_list(v):
        if isinstance(v, list):
            return f"[{len(v)} items]" if len(v) > 3 else str(v)
        return str(v)

    # max_file_size is reported alongside its two siblings. v1.108.193 gave the
    # per-file cap a config key and an env var but no window: `config` listed the
    # other two limits and not this one, so the only way to read its effective
    # value was to call the resolver by hand — which is exactly what the reporter
    # exists to spare people (#375, @dkiaulakis).
    row("max_file_size", _cfg.get("max_file_size", 512000), _detect_source("max_file_size", 512000))
    row("max_folder_files", _cfg.get("max_folder_files", 2000), _detect_source("max_folder_files", 2000))
    row("cli_max_folder_files", _cfg.get("cli_max_folder_files", 30000), _detect_source("cli_max_folder_files", 30000))
    row("max_index_files", _cfg.get("max_index_files", 10000), _detect_source("max_index_files", 10000))
    row("staleness_days", _cfg.get("staleness_days", 7), _detect_source("staleness_days", 7))
    row("max_results", _cfg.get("max_results", 500), _detect_source("max_results", 500))
    patterns = _cfg.get("extra_ignore_patterns", [])
    row("extra_ignore_patterns", _fmt_list(patterns) if patterns else dim("(none)"), _detect_source("extra_ignore_patterns", []))
    exts = _cfg.get("extra_extensions", {})
    row("extra_extensions", _fmt_list(exts) if exts else dim("(none)"), _detect_source("extra_extensions", {}))
    row("context_providers", str(_cfg.get("context_providers", True)).lower(), _detect_source("context_providers", True))
    path_map_val = _cfg.get("path_map", "")
    row("path_map", path_map_val if path_map_val else dim("(none)"), _detect_source("path_map", ""))

    # ── Meta Response Control ─────────────────────────────────────────────
    section("Meta Response Control")
    meta_fields = _cfg.get("meta_fields")
    if meta_fields is None:
        row("meta_fields", dim("(all fields)"), "config")
    elif meta_fields == []:
        row("meta_fields", dim("(none)"), _detect_source("meta_fields", []))
    else:
        row("meta_fields", _fmt_list(meta_fields), _detect_source("meta_fields", None))

    # ── Languages ─────────────────────────────────────────────────────────
    section("Languages")
    languages = _cfg.get("languages")
    if languages is None:
        row("languages", dim("(all languages)"), "default")
    else:
        row("languages", _fmt_list(languages), _detect_source("languages", None))

    # ── Tool Profile ──────────────────────────────────────────────────────
    section("Tool Profile")
    profile = _cfg.get("tool_profile", "full")
    profile_display = {"core": f"{green('core')} (~16 tools)", "standard": f"{yellow('standard')} (~40 tools)", "full": f"{dim('full')} (all tools)"}
    row("tool_profile", profile_display.get(profile, profile), _detect_source("tool_profile", "full"))
    compact = _cfg.get("compact_schemas", True)
    row("compact_schemas", green("enabled") if compact else dim("disabled"), _detect_source("compact_schemas", True))

    # ── Disabled Tools ────────────────────────────────────────────────────
    section("Disabled Tools")
    disabled = _cfg.get("disabled_tools", [])
    row("disabled_tools", _fmt_list(disabled) if disabled else dim("(none)"), _detect_source("disabled_tools", []))

    # ── Tool Tiering ──────────────────────────────────────────────────────
    section("Tool Tiering")
    adaptive = _cfg.get("adaptive_tiering", False)
    row("adaptive_tiering", green("enabled") if adaptive else dim("disabled"), _detect_source("adaptive_tiering", False))
    bundles = _cfg.get("tool_tier_bundles") or {}
    if isinstance(bundles, dict):
        for tier_name in ("core", "standard"):
            tools_in_tier = bundles.get(tier_name, [])
            if isinstance(tools_in_tier, list):
                row(f"  {tier_name} tier", f"{len(tools_in_tier)} tools", "config")
    # Check for bundle/disabled overlap
    from .tier_resolver import validate_bundle_disabled_overlap
    overlap_cfg = {
        "tool_tier_bundles": bundles,
        "disabled_tools": disabled,
    }
    overlap_warnings = validate_bundle_disabled_overlap(overlap_cfg)
    if overlap_warnings:
        for msg in overlap_warnings:
            print(f"  {WARN} {yellow(msg)}")
    else:
        print(f"  {CHECK} {green('No bundle/disabled_tools overlap')}")

    # ── Descriptions ──────────────────────────────────────────────────────
    section("Descriptions")
    descs = _cfg.get("descriptions", {})
    row("descriptions", _fmt_list(descs) if descs else dim("(none)"), _detect_source("descriptions", {}))

    # ── AI Summarizer ─────────────────────────────────────────────────────
    section("AI Summarizer")
    # These two rows read the LOADED config, not the raw environment (#393,
    # @rknighton). They used to call env() with hardcoded "true"/"" defaults, so
    # a config.jsonc setting `use_ai_summaries: false` was reported as `true`,
    # and `summarizer_provider: "none"` as `(auto-detect)` — while _detect_source
    # correctly tagged the row `[config]`. A wrong value wearing an authoritative
    # source tag is worse than no row at all: it says "this is what your file
    # says" about a number the file never contained. Runtime behaviour was always
    # correct; only the diagnostic lied. `summarizer_model` two rows down was
    # already fixed this way for the same reason (#300/#304, @slazarov) — the
    # neighbours were left behind.
    #
    # env-var fallback is already folded into _cfg at load time (config file wins
    # over env), so _cfg.get() IS the effective value and _detect_source() names
    # where it came from. Do not reintroduce a second, parallel resolution here.
    _use_ai_raw = _cfg.get("use_ai_summaries", "auto")
    # Tri-state: True / False / "auto". Render the configured value, then the
    # resolved gate when "auto" hides which way it landed.
    if isinstance(_use_ai_raw, bool):
        _use_ai_display = str(_use_ai_raw).lower()
    else:
        _use_ai_display = str(_use_ai_raw).strip().lower()
        if _use_ai_display == "auto":
            _use_ai_display = f"auto {dim('(resolves to ' + str(_default_use_ai_summaries()).lower() + ')')}"
    row("use_ai_summaries", _use_ai_display, _detect_source("use_ai_summaries", "auto"))
    # The gate the rest of this section branches on — same resolver the server
    # itself uses. Previously the env-only read, which is why a config-disabled
    # summarizer ALSO skipped the "AI summaries disabled" banner below and
    # printed an Active provider line instead.
    use_ai = _default_use_ai_summaries()
    provider = (_cfg.get("summarizer_provider", "") or "").strip()
    _provider_src = _detect_source("summarizer_provider", "")
    row(
        "summarizer_provider",
        provider if provider else dim("(auto-detect)"),
        _provider_src,
    )

    def _provider_pinned_by(name: str) -> str:
        """Explain WHERE an explicit provider pin came from.

        `provider` now reads the merged config, so the old hardcoded
        `JCODEMUNCH_SUMMARIZER_PROVIDER=<x>` suffix would name the env var for a
        pin that actually came from config.jsonc — the same misattribution #393
        is about, one line further down.
        """
        if _provider_src == "env":
            return f"JCODEMUNCH_SUMMARIZER_PROVIDER={name}"
        return f"summarizer_provider={name} [{_provider_src}]"

    # summarizer_model display (surfaced by @slazarov on #300, runtime fix #304).
    # As of v1.108.18, batch_summarize.py threads `repo=` through every
    # _config.get() call, so .jcodemunch.jsonc overrides DO flow to the runtime.
    # The display can now use the project-aware shim value directly.
    _sm_effective = (_cfg.get("summarizer_model", "") or "").strip()
    if _sm_effective:
        row("summarizer_model", _sm_effective, _detect_source("summarizer_model", ""))
    else:
        row("summarizer_model", dim("(provider default)"), "default")

    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    google_key = os.environ.get("GOOGLE_API_KEY", "")
    openai_base = os.environ.get("OPENAI_API_BASE", "")
    provider_name = get_provider_name()

    if not use_ai:
        print(f"  {yellow('AI summaries disabled')} — signature fallback active")
    elif provider_name == "anthropic":
        suffix = _provider_pinned_by("anthropic") if provider == "anthropic" else "ANTHROPIC_API_KEY set"
        print(f"  Active provider:  {green('Anthropic')}  ({suffix})")
        # Runtime: summarizer_model (config; project-aware as of #304) > ANTHROPIC_MODEL env > default
        if _sm_effective:
            row("  ANTHROPIC_MODEL", _sm_effective, _detect_source("summarizer_model", ""))
        else:
            model, d = env("ANTHROPIC_MODEL", "claude-haiku-*")
            row("  ANTHROPIC_MODEL", model, "env" if not d else "default")
    elif provider_name == "gemini":
        suffix = _provider_pinned_by("gemini") if provider == "gemini" else "GOOGLE_API_KEY set"
        print(f"  Active provider:  {green('Google Gemini')}  ({suffix})")
        if _sm_effective:
            row("  GOOGLE_MODEL", _sm_effective, _detect_source("summarizer_model", ""))
        else:
            model, d = env("GOOGLE_MODEL", "gemini-flash-*")
            row("  GOOGLE_MODEL", model, "env" if not d else "default")
    elif provider_name == "openai":
        base_label = openai_base or "https://api.openai.com/v1"
        suffix = _provider_pinned_by("openai") if provider == "openai" else "OPENAI_API_BASE set"
        print(f"  Active provider:  {green('OpenAI-compatible')}  ({suffix})")
        row("  OPENAI_API_BASE", base_label, "env" if openai_base else "default")
        if _sm_effective:
            row("  OPENAI_MODEL", _sm_effective, _detect_source("summarizer_model", ""))
        else:
            from .summarizer.batch_summarize import openai_default_model
            model_default = openai_default_model(openai_base)
            model, d = env("OPENAI_MODEL", model_default)
            row("  OPENAI_MODEL", model, "env" if not d else "default")
        v, d = env("OPENAI_TIMEOUT", "60.0")
        row("  OPENAI_TIMEOUT", v, "env" if not d else "default")
        v, d = env("OPENAI_BATCH_SIZE", "10")
        row("  OPENAI_BATCH_SIZE", v, "env" if not d else "default")
        v, d = env("OPENAI_CONCURRENCY", str(_cfg.get("summarizer_concurrency", 4)))
        row("  OPENAI_CONCURRENCY", v, "env" if not d else "config")
        v, d = env("OPENAI_MAX_TOKENS", "500")
        row("  OPENAI_MAX_TOKENS", v, "env" if not d else "default")
    elif provider_name == "minimax":
        suffix = _provider_pinned_by("minimax") if provider == "minimax" else "MINIMAX_API_KEY set"
        print(f"  Active provider:  {green('MiniMax')}  ({suffix})")
        row("  OPENAI_API_BASE", "https://api.minimax.io/v1", "default")
        row("  OPENAI_MODEL", _sm_effective or "minimax-m2.7", _detect_source("summarizer_model", "") if _sm_effective else "default")
    elif provider_name == "glm":
        suffix = _provider_pinned_by("glm") if provider == "glm" else "ZHIPUAI_API_KEY set"
        print(f"  Active provider:  {green('GLM-5')}  ({suffix})")
        row("  OPENAI_API_BASE", "https://api.z.ai/api/paas/v4/", "default")
        row("  OPENAI_MODEL", _sm_effective or "glm-5", _detect_source("summarizer_model", "") if _sm_effective else "default")
    elif provider_name == "openrouter":
        suffix = _provider_pinned_by("openrouter") if provider == "openrouter" else "OPENROUTER_API_KEY set"
        print(f"  Active provider:  {green('OpenRouter')}  ({suffix})")
        row("  OPENAI_API_BASE", "https://openrouter.ai/api/v1", "default")
        row("  OPENAI_MODEL", _sm_effective or "meta-llama/llama-3.3-70b-instruct:free", _detect_source("summarizer_model", "") if _sm_effective else "default")
    elif provider == "none":
        print(f"  Active provider:  {yellow('none')} — explicitly disabled, signature fallback active")
    else:
        print(f"  Active provider:  {yellow('none')} — no API key set, signature fallback active")
        print(f"  {dim('Set ANTHROPIC_API_KEY, GOOGLE_API_KEY, OPENAI_API_BASE, MINIMAX_API_KEY, ZHIPUAI_API_KEY, or OPENROUTER_API_KEY to enable')}")

    allow_remote = _cfg.get("allow_remote_summarizer", False)
    allow_label = str(allow_remote).lower()
    if not allow_remote and provider_name:
        allow_label += f" {dim('(only affects custom base URLs, not standard API endpoints)')}"
    row("allow_remote_summarizer", allow_label, _detect_source("allow_remote_summarizer", False))

    # ── Transport ──────────────────────────────────────────────────────────
    section("Transport")
    transport = _cfg.get("transport", "stdio")
    row("transport", transport, _detect_source("transport", "stdio"))
    if transport != "stdio":
        row("host", _cfg.get("host", "127.0.0.1"), _detect_source("host", "127.0.0.1"))
        row("port", _cfg.get("port", 8901), _detect_source("port", 8901))
        token = os.environ.get("JCODEMUNCH_HTTP_TOKEN", "")
        try:
            from . import credentials as _creds
            _kr_source = _creds.get_keyring_source_for("JCODEMUNCH_HTTP_TOKEN")
        except Exception:
            _kr_source = None
        _kr_label = f"keyring:{_kr_source}" if _kr_source else "env"
        try:
            _kr_unresolved = _creds.unresolved_keyring_reference("JCODEMUNCH_HTTP_TOKEN")
        except Exception:
            _kr_unresolved = None
        if _kr_unresolved is not None:
            # L-430: the reference text is not a token, and serve refuses it.
            row("JCODEMUNCH_HTTP_TOKEN", yellow(f"unresolved ({_kr_unresolved})"), "env")
            try:
                import types as _types

                _st, _sh, _ = _resolve_serve_endpoint(
                    _types.SimpleNamespace(transport=None, host=None, port=None)
                )
            except Exception:
                _st, _sh = transport, _cfg.get("host", "127.0.0.1")
            if _st in ("sse", "streamable-http"):
                print(
                    f"  {yellow('serve will not start')}: {_st} on {_sh} needs a "
                    "usable JCODEMUNCH_HTTP_TOKEN"
                )
        else:
            row("JCODEMUNCH_HTTP_TOKEN", green("set") if token else yellow("not set"), _kr_label)
        rate = _cfg.get("rate_limit", 0)
        rate_label = f"{rate}/min per IP" if rate != 0 else "disabled"
        row("rate_limit", rate_label, _detect_source("rate_limit", 0))
        row("allowed_hosts", str(_cfg.get("allowed_hosts", [])), _detect_source("allowed_hosts", []))
    else:
        print(f"  {dim('stdio mode — HTTP transport vars ignored')}")

    # ── Watcher ───────────────────────────────────────────────────────────
    section("Watcher")
    row("watch", str(_cfg.get("watch", False)).lower(), _detect_source("watch", False))
    row("watch_debounce_ms", _cfg.get("watch_debounce_ms", 2000), _detect_source("watch_debounce_ms", 2000))
    row("freshness_mode", _cfg.get("freshness_mode", "relaxed"), _detect_source("freshness_mode", "relaxed"))
    row("claude_poll_interval", _cfg.get("claude_poll_interval", 5.0), _detect_source("claude_poll_interval", 5.0))

    # ── Logging ──────────────────────────────────────────────────────────
    section("Logging")
    row("log_level", _cfg.get("log_level", "WARNING"), _detect_source("log_level", "WARNING"))
    log_file = _cfg.get("log_file")
    row("log_file", log_file if log_file else dim("(stderr)"), _detect_source("log_file", None))

    # ── Privacy & Telemetry ───────────────────────────────────────────────
    section("Privacy & Telemetry")
    row("redact_source_root", str(_cfg.get("redact_source_root", False)).lower(), _detect_source("redact_source_root", False))
    stats_int = _cfg.get("stats_file_interval", 3)
    row("stats_file_interval", "disabled" if stats_int == 0 else f"every {stats_int} calls", _detect_source("stats_file_interval", 3))
    share = _cfg.get("share_savings", True)
    row("share_savings", green("enabled") if share else yellow("disabled"), _detect_source("share_savings", True))
    row("summarizer_concurrency", _cfg.get("summarizer_concurrency", 4), _detect_source("summarizer_concurrency", 4))

    # ── Keyring resolution (P1.3) ─────────────────────────────────────────
    # Surfaces which credential env vars were resolved from the system keyring
    # at startup. Helps an operator confirm the chokepoint is firing without
    # having to inspect the actual secret value.
    try:
        from . import credentials as _creds
        _resolved = [
            (var, _creds.get_keyring_source_for(var))
            for var in _creds.list_recognised_env_vars()
            if _creds.get_keyring_source_for(var) is not None
        ]
        if _resolved:
            section("Keyring resolution")
            for var, entry in _resolved:
                row(var, green("resolved"), f"keyring:{entry}")
    except Exception:
        pass  # keyring not installed, env vars not touched — nothing to show

    # ── --check ───────────────────────────────────────────────────────────
    if check:
        section("Checks")
        issues: list[str] = []
        # Sandbox/host-visibility-limited probes that could NOT be confirmed
        # either way from inside this process. Distinct from `issues`: a
        # restricted agent shell that cannot prove host writability must not be
        # reported as a confirmed configuration failure (issue #335).
        host_confirmation: list[str] = []

        # Validate config.jsonc
        config_issues = _cfg.validate_config(str(config_path))
        if config_issues:
            for issue in config_issues:
                print(f"  {red(CROSS)} config.jsonc: {issue}")
            issues.append("config")
        else:
            print(f"  {green(CHECK)} config.jsonc valid: {config_path}")

        # Probe cwd for project-level .jcodemunch.jsonc and validate if found.
        # Without this, users editing project config see no signal that the
        # file is being parsed at all (issue #300).
        project_config_path = Path.cwd() / ".jcodemunch.jsonc"
        if project_config_path.is_file():
            project_issues = _cfg.validate_config(str(project_config_path))
            if project_issues:
                for issue in project_issues:
                    print(f"  {red(CROSS)} .jcodemunch.jsonc: {issue}")
                issues.append("project_config")
            else:
                print(f"  {green(CHECK)} .jcodemunch.jsonc valid: {project_config_path}")

        # Storage writable?
        storage = Path(storage_path)
        try:
            storage.mkdir(parents=True, exist_ok=True)
            probe = storage / ".jcm_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            print(f"  {green(CHECK)} index storage writable: {storage}")
        except PermissionError as e:
            # In a sandboxed/restricted agent shell, EPERM/EACCES means "this
            # process cannot prove host writability", NOT "the host index
            # storage is actually unwritable". Don't present an indeterminate
            # sandbox probe as a confirmed failure (issue #335) — flag it for
            # host confirmation and tell the operator to rerun unsandboxed.
            if e.errno in {errno.EPERM, errno.EACCES}:
                print(
                    f"  {yellow(WARN)} index storage writability needs host confirmation: "
                    f"{storage} — {e}"
                )
                host_confirmation.append("storage")
            else:
                print(f"  {red(CROSS)} index storage not writable: {storage} — {e}")
                issues.append("storage")
        except Exception as e:
            print(f"  {red(CROSS)} index storage not writable: {storage} — {e}")
            issues.append("storage")

        # AI provider package installed?
        if use_ai:
            if provider_name == "anthropic":
                try:
                    import anthropic as _a
                    print(f"  {green(CHECK)} anthropic package installed (v{_a.__version__})")
                except ImportError:
                    print(f"  {red(CROSS)} anthropic not installed — run: pip install \"jcodemunch-mcp[anthropic]\"")
                    issues.append("anthropic")
            elif provider_name == "gemini":
                try:
                    import google.generativeai  # noqa: F401
                    print(f"  {green(CHECK)} google-generativeai package installed")
                except ImportError:
                    print(f"  {red(CROSS)} google-generativeai not installed — run: pip install \"jcodemunch-mcp[gemini]\"")
                    issues.append("gemini")
            elif provider_name in {"openai", "minimax", "glm"}:
                try:
                    import httpx  # noqa: F401
                    print(f"  {green(CHECK)} httpx available for OpenAI-compatible requests")
                except ImportError:
                    print(f"  {red(CROSS)} httpx not installed (required for OpenAI-compatible summarizer)")
                    issues.append("httpx")
            else:
                print(f"  {yellow(WARN)} no AI provider configured — signature fallback will be used")

        # HTTP transport packages installed?
        if transport != "stdio":
            missing = [pkg for pkg in ("uvicorn", "starlette", "anyio") if not _can_import(pkg)]
            if missing:
                print(f"  {red(CROSS)} HTTP packages missing: {', '.join(missing)} — run: pip install \"jcodemunch-mcp[http]\"")
                issues.append("http")
            else:
                print(f"  {green(CHECK)} HTTP transport packages installed (uvicorn, starlette, anyio)")

        # ── CLAUDE.md drift check ────────────────────────────────────────────
        section("CLAUDE.md check")

        def _names_jcodemunch(text: str) -> bool:
            # Does this file talk about jcodemunch at all? "jcodemunch", or a
            # tool name with an underscore. A bare word such as "digest" is
            # also a tool name and is ordinary English, so it does not count.
            if "jcodemunch" in text.lower():
                return True
            return any("_" in t and t in text for t in _CANONICAL_TOOL_NAMES)
        claude_md_path = Path.home() / ".claude" / "CLAUDE.md"
        canonical_tools = list(_CANONICAL_TOOL_NAMES)
        if claude_md_path.exists():
            try:
                cm_content = claude_md_path.read_text(encoding="utf-8", errors="replace")
                # The README documents a supported one-line form: "Call the
                # jcodemunch_guide tool and strictly follow its instructions."
                # That tool returns the per-version policy at runtime, so the
                # full canonical tool list is not expected to appear in CLAUDE.md.
                # Treat any mention of jcodemunch_guide as valid setup.
                from .cli.init import _has_policy as _has_policy_block

                if "jcodemunch_guide" in cm_content:
                    print(f"  {green(CHECK)} CLAUDE.md uses jcodemunch_guide one-line form (version-pinned at runtime)")
                elif not _has_policy_block(claude_md_path) and not _names_jcodemunch(cm_content):
                    # The policy is opt-in: a CLAUDE.md that never mentions
                    # jcodemunch is the shipped default, never an issue. One
                    # that names some tools still gets the drift check below.
                    print(f"  {dim('  CLAUDE.md has no jcodemunch policy block (opt-in: jcodemunch-mcp init --policy)')}")
                else:
                    missing_in_cm = [t for t in canonical_tools if t not in cm_content]
                    if missing_in_cm:
                        # Wrap into ~60-char lines for readability
                        _wrapped = _wrap_names(missing_in_cm)
                        print(f"  {yellow(WARN)} {len(missing_in_cm)} tool(s) not mentioned in CLAUDE.md:")
                        for _line in _wrapped:
                            print(f"       {dim(_line)}")
                        print(f"  {dim('  Run: jcodemunch-mcp claude-md --generate  (or --format=append for delta only)')}")
                        print(f"  {dim('  Or use the one-line form: add `Call the jcodemunch_guide tool and strictly follow its instructions.` to CLAUDE.md')}")
                        issues.append("claude_md")
                    else:
                        print(f"  {green(CHECK)} All {len(canonical_tools)} tools mentioned in CLAUDE.md")
                # (#871) The tool-name check above cannot see a policy whose
                # WORDING changed (#719 changed what agents are told about
                # absence), and `init` skips a file that already holds the
                # marker, so a correction never reached an existing install.
                # A message only: this never rewrites the user's file.
                from .cli.policy import installed_policy_drift as _drift_of

                _drift = _drift_of(cm_content)
                if _drift is not None and _drift["state"] == "current":
                    print(f"  {green(CHECK)} Installed policy matches the policy this version installs")
                elif _drift is not None:
                    print(
                        f"  {yellow(WARN)} Installed policy differs from the policy this version installs "
                        f"({_drift['lines_differing']} line(s))"
                    )
                    print(f"  {dim('  It may be out of date, or you may have edited it on purpose; this check cannot tell which.')}")
                    # (L-185) The server picks its policy in the MCP client's
                    # environment; a block written for it reads as differing here.
                    from .cli.policy_refresh import matches_server_policy as _matches_server

                    if _matches_server(cm_content):
                        print(f"  {dim('  It matches the policy for the settings the server had when it last said a block differs; a setting that chooses the policy may differ between the MCP client environment and this shell.')}")
                    print(f"  {dim('  To see the current text: jcodemunch-mcp claude-md --generate --format policy')}")
                    print(f"  {dim('  To replace it (shows the diff, asks first, keeps a backup): jcodemunch-mcp claude-md --refresh')}")
                    # A warning, never an issue (review of #871): a block its
                    # owner edited on purpose must not fail the health check,
                    # whose exit status clients read as a broken install.
            except Exception as _e:
                print(f"  {yellow(WARN)} Could not read CLAUDE.md: {_e}")
        else:
            # No CLAUDE.md is the shipped default: the policy is opt-in.
            print(f"  {dim(f'  No CLAUDE.md at {claude_md_path} (the jcodemunch policy is opt-in: jcodemunch-mcp init --policy)')}")

        # ── Hook check ─────────────────────────────────────────────────────────
        section("Hooks check")
        _settings_path = Path.home() / ".claude" / "settings.json"
        # DERIVED from the installer, never hand-listed. A hand-maintained copy
        # reports a hook `init` really installs as "not installed", i.e. the
        # diagnostic disagreeing with the runtime; `hook-sessionstart` was
        # omitted from the copy the day it shipped.
        from .cli.init import _enforcement_hooks, _extract_jcm_subcommand, _guidance_hooks
        _expected_hooks = {}
        for _event, _rules in _enforcement_hooks().items():
            for _rule in _rules:
                for _h in _rule.get("hooks", []):
                    _sub = _extract_jcm_subcommand(_h.get("command", ""))
                    if _sub:
                        _expected_hooks[_sub] = (_event, _rule.get("matcher", ""))
        # The guidance hooks are opt-in (`init --guidance`): absent is the
        # shipped default, so their absence is reported as such, never as a
        # hook `init --hooks` would install.
        _opt_in_hooks = {
            _extract_jcm_subcommand(_h.get("command", ""))
            for _rules in _guidance_hooks().values()
            for _rule in _rules
            for _h in _rule.get("hooks", [])
        }
        if _settings_path.exists():
            try:
                _settings = json.loads(_settings_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                _settings = {}
            _installed_hooks = _settings.get("hooks", {})
            _found_any = False
            for _hook_cmd, (_event, _matcher) in _expected_hooks.items():
                # Compare SUBCOMMANDS, not a `jcodemunch-mcp <sub>` substring.
                # `_hook_invocation()` writes an absolute path whenever
                # it resolves an executable, so the substring never matched an
                # `C:/.../jcodemunch-mcp.EXE hook-pretooluse` install and the
                # check reported every hook missing on a correctly-installed box.
                _present = False
                _installed_matcher = ""
                for _rule in _installed_hooks.get(_event, []):
                    for _h in _rule.get("hooks", []):
                        if _extract_jcm_subcommand(_h.get("command", "")) == _hook_cmd:
                            _present = True
                            # Report the matcher actually INSTALLED, not the
                            # shipped one — a pre-upgrade settings.json can
                            # carry a stale matcher, and printing the expected
                            # value here masked exactly that defect.
                            _installed_matcher = _rule.get("matcher", "")
                            break
                if _present:
                    _label = f"{_event}({_installed_matcher})" if _installed_matcher else _event
                    print(f"  {green(CHECK)} {_hook_cmd} installed [{_label}]")
                    if _installed_matcher != _matcher:
                        print(
                            f"  {yellow(WARN)} {_hook_cmd} matcher is stale: "
                            f"installed '{_installed_matcher}', current is "
                            f"'{_matcher}'. Re-run: jcodemunch-mcp init --hooks"
                        )
                    _found_any = True
                elif _hook_cmd in _opt_in_hooks:
                    print(f"  {dim(f'  {_hook_cmd} not installed (opt-in: jcodemunch-mcp init --guidance)')}")
                else:
                    print(f"  {dim(f'  {_hook_cmd} not installed')}")
            if not _found_any:
                print(f"  {dim('  Run: jcodemunch-mcp init --hooks')}")
            # Warn about legacy shell scripts
            _hooks_dir = Path.home() / ".claude" / "hooks"
            if _hooks_dir.exists():
                _legacy = (
                    list(_hooks_dir.glob("jcodemunch_read_guard.*"))
                    + list(_hooks_dir.glob("jcodemunch_edit_guard.*"))
                    + list(_hooks_dir.glob("jcodemunch_index_hook.*"))
                )
                if _legacy:
                    print(f"  {yellow(WARN)} Legacy shell scripts detected (replaced by Python hooks):")
                    for _script in sorted(_legacy):
                        print(f"       {dim(_script.name)}")
                    print(f"       {dim('These can be removed. Run: jcodemunch-mcp init --hooks')}")
        else:
            print(f"  {dim('(~/.claude/settings.json not found — hooks not installed)')}")
            print(f"  {dim('  Run: jcodemunch-mcp init --hooks')}")

        print()
        if issues:
            print(yellow(f"  {len(issues)} issue(s) found — see above."))
            sys.exit(1)
        elif host_confirmation:
            # No confirmed failures, but at least one probe could only be
            # answered by the host (sandbox-limited). Exit 0 so an agent client
            # does not mistake a healthy install for a broken one, but tell the
            # operator to rerun outside the sandbox before acting on it (#335).
            print(yellow(
                f"  {len(host_confirmation)} check(s) need host confirmation — see above."
            ))
            print(dim(
                "  Rerun outside a sandbox or restricted shell before repairing"
                " or reporting drift."
            ))
        else:
            print(green("  All checks passed."))
    print()


def _wrap_names(names: list[str], width: int = 72) -> list[str]:
    """Wrap a flat list of names into lines no longer than *width* chars."""
    lines: list[str] = []
    current = ""
    for name in names:
        piece = (", " if current else "") + name
        if current and len(current) + len(piece) > width:
            lines.append(current)
            current = name
        else:
            current += piece
    if current:
        lines.append(current)
    return lines


def _can_import(module: str) -> bool:
    """Return True if module is importable without side effects."""
    import importlib.util
    return importlib.util.find_spec(module) is not None


def _format_refresh(out: dict) -> str:
    """Human-readable rendering of a `refresh` run or status (#395).

    States what remains and what it will cost, because the operator's actual
    question is "can I fit the rest of this in tonight's window", and a percent
    alone does not answer it.
    """
    if not out.get("success"):
        return f"error: {out.get('error')}"

    lines = [f"repo: {out.get('repo')}"]

    if "campaign" in out:  # --status
        gen, target = out.get("parser_generation"), out.get("parser_generation_target")
        if gen is None:
            return "\n".join(lines + ["no index for this path; run `jcodemunch-mcp index` first"])
        lines.append(f"parser generation: {gen} (current: {target})")
        if out.get("needs_refresh"):
            lines.append(f"NEEDS REFRESH: {out.get('needs_refresh_reason')}")
        c = out.get("campaign")
        if not c:
            lines.append("no campaign in progress")
            return "\n".join(lines)
        lines.append(
            f"campaign ({c.get('reason')}): {c.get('completed_files')}/{c.get('total_files')} "
            f"files, {c.get('percent')}% done, {c.get('remaining_files')} remaining"
        )
        lines.append(f"slices run: {c.get('slices_run')}, last run: {c.get('last_run_at')}")
        if c.get("complete"):
            lines.append("complete" + (", generation stamped" if c.get("stamped") else ""))
        if c.get("errors"):
            lines.append(f"recent errors: {len(c['errors'])} (see --json)")
        return "\n".join(lines)

    done, total = out.get("completed_files", 0), out.get("total_files", 0)
    lines.append(
        f"this run: {out.get('files_this_run')} files in {out.get('duration_seconds')}s "
        f"({out.get('stopped_because')})"
    )
    lines.append(f"progress: {done}/{total} files, {out.get('remaining_files')} remaining")

    per_file = (out.get("duration_seconds") or 0) / max(out.get("files_this_run") or 0, 1)
    remaining = out.get("remaining_files") or 0
    if remaining and per_file > 0:
        lines.append(
            f"estimated remaining work: ~{round(per_file * remaining / 60.0, 1)} min "
            f"at this run's rate"
        )
    if out.get("corpus_drifted"):
        lines.append(
            f"corpus grew by {out['corpus_drifted']} file(s) during the campaign; "
            f"they were appended and the generation stamp is deferred"
        )
    if out.get("complete"):
        lines.append(
            "campaign complete"
            + (f", parser generation stamped to {out.get('parser_generation')}"
               if out.get("stamped")
               else f", NOT stamped ({out.get('stamp_skipped_reason')})")
        )
    else:
        lines.append("run again to continue")
    if out.get("errors"):
        lines.append(f"errors: {len(out['errors'])} (see --json)")
    return "\n".join(lines)




def _cli_license_reminder(argv: Optional[list[str]]) -> None:
    """The work-license reminder after a CLI command (item 650). Never raises."""
    try:
        from .license_reminder import cli_reminder

        cli_reminder(list(argv if argv is not None else sys.argv[1:]))
    except Exception:
        logger.debug("license reminder (cli) failed", exc_info=True)


def cli(argv: Optional[list[str]] = None):
    """The console-script entry point: `main`, then the work-license reminder after a clean exit.

    ⚠ A wrapper, not an edit to `main`: `main` leaves through many returns and exit calls, and
    several tests and the DoD checklist read `main` by name through its AST, so
    its body stays where it is. The reminder needs only the argv and a clean exit
    (a return, or exit code 0). `pyproject.toml`'s script and `__main__` call this.
    """
    try:
        result = main(argv)
    except SystemExit as exc:
        if exc.code in (None, 0):
            _cli_license_reminder(argv)
        raise
    if result in (None, 0):
        _cli_license_reminder(argv)
    return result


def main(argv: Optional[list[str]] = None):
    """Main entry point."""
    _force_utf8_stdio()
    from .security import verify_package_integrity
    verify_package_integrity()

    parser = argparse.ArgumentParser(
        prog="jcodemunch-mcp",
        description="jCodeMunch MCP server and tools.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command")

    # --- serve (default when no subcommand given) ---
    serve_parser = subparsers.add_parser("serve", help="Run the MCP server (default)")
    # Defaults are None so _resolve_serve_endpoint can apply the full precedence
    # (CLI flag > env var > config key > hardcoded default). An unset flag must
    # be distinguishable from a deliberately-passed value.
    serve_parser.add_argument(
        "--transport",
        default=None,
        choices=["stdio", "sse", "streamable-http"],
        help="Transport mode: stdio (default), sse, or streamable-http (also via JCODEMUNCH_TRANSPORT env var or the `transport` config key)",
    )
    serve_parser.add_argument(
        "--host",
        default=None,
        help="Host to bind to in HTTP transport mode (also via JCODEMUNCH_HOST env var or the `host` config key, default: 127.0.0.1)",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port to listen on in HTTP transport mode (also via JCODEMUNCH_PORT env var or the `port` config key, default: 8901)",
    )
    _add_common_args(serve_parser)

    # --- Watcher options for serve ---
    serve_parser.add_argument(
        "--watcher",
        nargs="?",
        const="true",
        default=None,
        metavar="BOOL",
        help="Enable background file watcher alongside the server. "
             "Use --watcher or --watcher=true to enable, --watcher=false to disable.",
    )
    serve_parser.add_argument(
        "--watcher-path",
        nargs="*",
        default=None,
        metavar="PATH",
        help="Folder(s) to watch (default: current working directory)",
    )
    serve_parser.add_argument(
        "--watcher-debounce",
        type=int,
        default=None,
        metavar="MS",
        help="Watcher debounce interval in ms (default: from config, also via JCODEMUNCH_WATCH_DEBOUNCE_MS)",
    )
    serve_parser.add_argument(
        "--watcher-idle-timeout",
        type=int,
        default=None,
        metavar="MINUTES",
        help="Auto-stop watcher after N minutes with no re-indexing (default: disabled)",
    )
    serve_parser.add_argument(
        "--watcher-no-ai-summaries",
        action="store_true",
        help="Disable AI-generated summaries for watcher re-indexing",
    )
    serve_parser.add_argument(
        "--watcher-extra-ignore",
        nargs="*",
        help="Additional gitignore-style patterns to exclude from watching",
    )
    serve_parser.add_argument(
        "--watcher-follow-symlinks",
        action="store_true",
        help="Include symlinked files in watcher indexing",
    )
    serve_parser.add_argument(
        "--watcher-log",
        nargs="?",
        const="auto",
        default=None,
        metavar="PATH",
        help="Log watcher output to file instead of stderr. "
             "Use --watcher-log for auto temp file, or --watcher-log=<path> for a specific file.",
    )
    serve_parser.add_argument(
        "--freshness-mode",
        default=None,
        choices=["relaxed", "strict"],
        help="Freshness mode: 'relaxed' (default) or 'strict' (block queries until watcher reindex finishes)",
    )

    # --- watch ---
    watch_parser = subparsers.add_parser(
        "watch",
        help="Watch folders for changes and auto-reindex",
    )
    watch_parser.add_argument(
        "paths",
        nargs="+",
        help="One or more folder paths to watch",
    )
    watch_parser.add_argument(
        "--debounce",
        type=int,
        default=None,
        metavar="MS",
        help="Debounce interval in ms (default: from config, also via JCODEMUNCH_WATCH_DEBOUNCE_MS)",
    )
    watch_parser.add_argument(
        "--no-ai-summaries",
        action="store_true",
        help="Disable AI-generated summaries during re-indexing",
    )
    watch_parser.add_argument(
        "--no-context-providers",
        action="store_true",
        help="Skip framework context providers (Django/Express/Next.js/Rails/dbt/...). They are discovered once per watched folder and cached, so this trades route and template edges for a lower first-event cost (#558)",
    )
    watch_parser.add_argument(
        "--follow-symlinks",
        action="store_true",
        help="Include symlinked files in indexing",
    )
    watch_parser.add_argument(
        "--extra-ignore",
        nargs="*",
        help="Additional gitignore-style patterns to exclude",
    )
    watch_parser.add_argument(
        "--idle-timeout",
        type=int,
        default=None,
        metavar="MINUTES",
        help="Auto-shutdown after N minutes with no re-indexing (default: disabled)",
    )
    watch_parser.add_argument(
        "--once",
        action="store_true",
        help="Index all paths once (incremental) and exit immediately — no file watching",
    )
    _add_common_args(watch_parser)

    # --- config ---
    config_parser = subparsers.add_parser(
        "config",
        help="Show current effective configuration",
    )
    config_parser.add_argument(
        "--check",
        action="store_true",
        help="Also verify prerequisites (storage writable, AI packages installed, HTTP packages present)",
    )
    config_parser.add_argument(
        "--init",
        action="store_true",
        help="Generate a template config.jsonc file in CODE_INDEX_PATH",
    )
    config_parser.add_argument(
        "--upgrade",
        action="store_true",
        help="Add missing keys from the current template to an existing config.jsonc, preserving user values",
    )
    config_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the effective configuration as structured JSON (key/type/value/default/source) for tooling",
    )
    config_parser.add_argument(
        "action",
        nargs="?",
        choices=["set", "unset"],
        help="set <key> <value> to write a config key, or unset <key> to clear it (default applies)",
    )
    config_parser.add_argument("key", nargs="?", help="config key for set/unset")
    config_parser.add_argument(
        "value", nargs="?",
        help="value for set: JSON (true, 7, [\"a\"], {\"k\":1}) or a bare string",
    )

    # --- list-repos ---
    list_repos_parser = subparsers.add_parser(
        "list-repos",
        help="List indexed repositories with counts, freshness, and watcher state",
    )
    list_repos_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON (repo_id/counts/languages/indexed_at/freshness/watcher_state/lock_holder)",
    )

    # --- surface (tool-surface schema receipt) ---
    surface_parser = subparsers.add_parser(
        "surface",
        help="Print the tool-surface schema receipt: visible vs catalog tool counts, schema token weight, tokens avoided by the active surface/tier",
    )
    surface_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the raw tool_surface block as JSON (same shape get_session_stats reports)",
    )

    # --- delete-index (CLI alias for the invalidate_cache tool) ---
    delete_index_parser = subparsers.add_parser(
        "delete-index",
        help="Delete a repository's index and cached data (CLI alias for the invalidate_cache tool)",
    )
    delete_index_parser.add_argument(
        "repo",
        help="Repository identifier (owner/repo or repo name, as shown by list-repos)",
    )
    delete_index_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the structured {success, repo, message|error} JSON result",
    )

    # --model choices derive from the single receipt price table so the two
    # CLI subparsers can never drift from the rates (see cli/receipt.py).
    from .cli.receipt import _MODEL_PRICES_USD_PER_MTOK as _RECEIPT_MODEL_PRICES
    _receipt_model_choices = sorted(_RECEIPT_MODEL_PRICES)

    # --- org-report / org-rollup (team SKU) ---
    org_report_parser = subparsers.add_parser(
        "org-report",
        help="Record this seat's token savings under its org (JCODEMUNCH_ORG_ID)",
    )
    org_report_parser.add_argument("--org", help="Org identifier (overrides JCODEMUNCH_ORG_ID)")
    org_report_parser.add_argument("--seat", help="Seat identifier (default: JCODEMUNCH_CLIENT_ID or hostname)")
    org_report_parser.add_argument("--endpoint", help="Org host URL to POST to (overrides JCODEMUNCH_ORG_ENDPOINT); omit to record locally")
    org_report_parser.add_argument("--model", default="opus", choices=_receipt_model_choices, help="Rate for the $ figure")
    org_report_parser.add_argument("--json", action="store_true", help="Emit JSON")

    org_rollup_parser = subparsers.add_parser(
        "org-rollup",
        help="Aggregate token savings across all seats in an org",
    )
    org_rollup_parser.add_argument("--org", help="Org identifier (overrides JCODEMUNCH_ORG_ID)")
    org_rollup_parser.add_argument("--json", action="store_true", help="Emit structured JSON (seats[] + totals)")

    license_parser = subparsers.add_parser(
        "license",
        help="Check jCodeMunch license status (gates the org-rollup team feature)",
    )
    license_parser.add_argument("--key", help="Validate this key (else uses JCODEMUNCH_LICENSE_KEY / config)")
    license_parser.add_argument("--json", action="store_true", help="Emit JSON status")

    # --- claude-md ---
    claude_md_parser = subparsers.add_parser(
        "claude-md",
        help="Generate a CLAUDE.md prompt-policy snippet for the current tool set",
    )
    claude_md_parser.add_argument(
        "--generate",
        action="store_true",
        help="Output the recommended CLAUDE.md snippet to stdout",
    )
    claude_md_parser.add_argument(
        "--format",
        choices=["full", "append", "policy"],
        default="full",
        dest="fmt",
        help="'full' (default) — complete snippet; 'append' — only tools not yet in your CLAUDE.md; "
        "'policy' — the exact Code Exploration Policy `init` installs, which `config --check` compares against",
    )
    claude_md_parser.add_argument(
        "--refresh",
        action="store_true",
        help="Replace an installed policy block that differs from this version's, in the global and the "
        "project CLAUDE.md. Shows the diff and asks before writing; keeps a backup; touches nothing outside the block",
    )
    claude_md_parser.add_argument("--yes", action="store_true", help="With --refresh: write without asking")
    claude_md_parser.add_argument(
        "--dry-run", action="store_true", dest="dry_run", help="With --refresh: show the diff, write nothing"
    )
    claude_md_parser.add_argument(
        "--match-server", action="store_true", dest="match_server",
        help="With --refresh: write this version's policy for the settings a server recorded when it last said "
        "a block differs, for when the MCP client's environment selects a different policy than this shell's",
    )

    # --- index-file ---
    # --- index (full folder/repo index) ---
    index_parser = subparsers.add_parser(
        "index",
        help="Index a local folder or GitHub repo (default: current directory)",
    )
    index_parser.add_argument(
        "target",
        nargs="?",
        default=".",
        help=(
            "Local path or owner/repo (default: current directory). A directory "
            "that exists is indexed as a local folder, even one spelled owner/repo "
            "or github.com/owner/repo; "
            "pass https://github.com/owner/repo to force the GitHub repo."
        ),
    )
    index_parser.add_argument(
        "--no-ai-summaries",
        action="store_true",
        help="Disable AI-generated summaries",
    )
    index_parser.add_argument(
        "--follow-symlinks",
        action="store_true",
        help="Include symlinked files in indexing",
    )
    index_parser.add_argument(
        "--extra-ignore",
        nargs="*",
        help="Additional gitignore-style patterns to exclude",
    )
    index_parser.add_argument(
        "--paths-from",
        metavar="FILE",
        help=(
            "Read explicit paths to index (one per line) from FILE. Use '-' for "
            "stdin. When set, the directory walk is skipped — only the listed "
            "paths are indexed. Entries may be absolute or relative to the "
            "target. Pipe-friendly with git / find / fd / rg. Lines starting "
            "with `#` are comments."
        ),
    )
    index_parser.add_argument(
        "--identity-mode",
        choices=["config", "local", "git"],
        default="config",
        help=(
            "How a local target is keyed in the index store: 'config' (default) "
            "reuses the identity of an index that already covers the path, else "
            "follows the identity_mode / git_root_identity config; 'local' keys "
            "it by its own folder; 'git' keys it by its git root and origin. "
            "Local targets only."
        ),
    )
    _add_common_args(index_parser)

    # --- index-file ---
    index_file_parser = subparsers.add_parser(
        "index-file",
        help="Re-index a single file within an existing indexed folder",
    )
    index_file_parser.add_argument(
        "path",
        help="Absolute path to the file to index",
    )
    index_file_parser.add_argument(
        "--no-ai-summaries",
        action="store_true",
        help="Disable AI-generated summaries for this file",
    )
    _add_common_args(index_file_parser)

    # --- import-trace (Phases 1 + 4 + 5: OTel + SQL log + stack log ingest) ---
    import_trace_parser = subparsers.add_parser(
        "import-trace",
        help="Ingest a runtime trace file (OTel / SQL log / stack log) into the runtime_* tables, or a checker's diagnostics file into the diagnostics snapshot",
    )
    import_trace_parser.add_argument(
        "--otel",
        dest="otel_path",
        metavar="PATH",
        help="Path to an OTel JSON, JSON-Lines, or .gz trace file",
    )
    import_trace_parser.add_argument(
        "--sql-log",
        dest="sql_log_path",
        metavar="PATH",
        help="Path to a pg_stat_statements CSV or generic SQL query JSON-Lines log",
    )
    import_trace_parser.add_argument(
        "--stack-log",
        dest="stack_log_path",
        metavar="PATH",
        help="Path to a plain-text app log or JSON-Lines record set with Python / JVM / Node.js stack traces",
    )
    import_trace_parser.add_argument(
        "--diagnostics",
        dest="diagnostics_path",
        metavar="PATH",
        help=(
            "Path to a type checker's or linter's output: mypy --output json, pyright --outputjson, "
            "tsc --pretty false, ruff --output-format json, or generic JSON-Lines {file,line,severity,message}. "
            "Mapped to the innermost enclosing symbol; REPLACES the previous snapshot for the same tool."
        ),
    )
    import_trace_parser.add_argument(
        "--format",
        dest="diagnostics_format",
        choices=["mypy", "pyright", "tsc", "ruff", "generic"],
        default=None,
        help="With --diagnostics: name the tool instead of auto-detecting from content (required for an empty file).",
    )
    import_trace_parser.add_argument(
        "--repo",
        dest="repo",
        default=None,
        help="Repo identifier (owner/name) — defaults to resolving the current directory",
    )
    import_trace_parser.add_argument(
        "--no-redact",
        action="store_true",
        help="Disable PII redaction. Use ONLY for offline debugging on synthetic data.",
    )
    _add_common_args(import_trace_parser)

    # --- import-scip (compile-time evidence: SCIP index ingest) ---
    import_scip_parser = subparsers.add_parser(
        "import-scip",
        help="Ingest a SCIP index file (compiler-verified cross-references) into the scip_* tables",
    )
    import_scip_parser.add_argument(
        "scip_path",
        metavar="PATH",
        help="Path to a .scip index file (as emitted by scip-typescript / scip-python / scip-java / scip-go / rust-analyzer; .gz accepted)",
    )
    import_scip_parser.add_argument(
        "--repo",
        dest="repo",
        default=None,
        help="Repo identifier (owner/name) — defaults to resolving the current directory",
    )
    _add_common_args(import_scip_parser)

    # --- init ---
    init_parser = subparsers.add_parser(
        "init",
        help="One-command setup: register with MCP clients, install CLAUDE.md policy, hooks, and index",
    )
    init_parser.add_argument(
        "--client",
        nargs="*",
        default=None,
        metavar="CLIENT",
        help="MCP clients to configure (auto, claude-code, claude-desktop, cursor, windsurf, continue, none)",
    )
    init_parser.add_argument(
        "--claude-md",
        choices=["global", "project"],
        default=None,
        dest="claude_md",
        help="Install Code Exploration Policy to CLAUDE.md (global = ~/.claude/CLAUDE.md, project = ./CLAUDE.md)",
    )
    init_parser.add_argument(
        "--hooks",
        action="store_true",
        default=None,
        help="Install worktree lifecycle hooks into ~/.claude/settings.json",
    )
    init_parser.add_argument(
        "--copilot-hooks",
        action="store_true",
        dest="copilot_hooks",
        help="Write .github/hooks/hooks.json so GitHub Copilot CLI / cloud agent auto-reindex on edit",
    )
    init_parser.add_argument(
        "--cursor-hooks",
        action="store_true",
        dest="cursor_hooks",
        help="Add hooks to ~/.cursor/hooks.json that count Cursor's agent reads of indexed code "
        "beside jCodeMunch lookups (see `direct-reads`); reads are always allowed",
    )
    init_parser.add_argument(
        "--index",
        action="store_true",
        help="Index the current working directory after setup",
    )
    init_parser.add_argument(
        "--audit",
        action="store_true",
        help="Audit agent config files for token waste, stale references, and bloat",
    )
    init_parser.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Show what would be done without making changes",
    )
    init_parser.add_argument(
        "--demo",
        action="store_true",
        help=(
            "Walk through the full init process without making any changes, "
            "then summarise what would have been done and the benefit of each action"
        ),
    )
    init_parser.add_argument(
        "--yes", "-y",
        action="store_true",
        help="Accept all defaults non-interactively",
    )
    init_parser.add_argument(
        "--no-backup",
        action="store_true",
        dest="no_backup",
        help="Skip creating .bak backups of modified files",
    )
    init_parser.add_argument(
        "--share-savings",
        choices=["on", "off"],
        default=None,
        dest="share_savings",
        help=(
            "Explicitly write share_savings:<on|off> into ~/.code-index/config.jsonc. "
            "Useful for hardened install templates that need a durable opt-out; survives "
            "package upgrades because config --upgrade preserves user-set values."
        ),
    )
    init_parser.add_argument(
        "--no-share-savings",
        action="store_const",
        const="off",
        dest="share_savings",
        help="Shorthand for --share-savings=off.",
    )
    init_parser.add_argument(
        "--minimal",
        action="store_true",
        dest="minimal",
        help=(
            "Write only the MCP server registration; skip every other channel "
            "(CLAUDE.md policy paste, Cursor/Windsurf rules, AGENTS.md, hooks, "
            ".github/hooks, indexing, audit). Recommended for hardened install "
            "templates that don't want jcodemunch touching agent-policy files."
        ),
    )
    init_parser.add_argument(
        "--strict",
        action="store_true",
        dest="strict",
        help=(
            "Enforce munch-first hard: the PreToolUse hook DENIES native Read/Grep "
            "inside an indexed repo (use jcm tools instead). Installs the enforcement "
            "hooks and sets JCODEMUNCH_ENFORCE=strict in ~/.claude/settings.json. "
            "Offset/limit reads and paths outside every indexed repo still pass; "
            "default (no flag) stays advisory warn-only. Revert by re-running init "
            "without --strict."
        ),
    )
    init_parser.add_argument(
        "--guidance",
        action="store_true",
        dest="guidance",
        help=(
            "Also install the hooks that put text in front of the model: the "
            "PreToolUse advice on Read/Grep/Glob/Bash, the SubagentStart briefing "
            "and the SessionStart restore after compaction. Off by default; an "
            "install that already has them keeps them."
        ),
    )
    init_parser.add_argument(
        "--policy",
        action="store_true",
        dest="policy",
        help=(
            "Also write the Code Exploration Policy into CLAUDE.md (global, or as "
            "--claude-md says), AGENTS.md and, for Cursor and Windsurf, their rules "
            "files. Off by default; an existing policy block is left as it is."
        ),
    )
    init_parser.add_argument(
        "--git-hook",
        action="store_true",
        dest="git_hook",
        help=(
            "Write a git post-checkout hook into the repository in this directory. "
            "On a branch checkout it re-indexes, in the background, only the files "
            "that differ between the two commits, and only if the repository is "
            "already indexed. An existing hook keeps its lines. Off by default; "
            "`uninstall` removes it."
        ),
    )
    init_parser.add_argument(
        "--remove-guidance",
        action="store_true",
        dest="remove_guidance",
        help=(
            "Remove the model-facing hooks and every jcodemunch policy block "
            "(global CLAUDE.md; CLAUDE.md, AGENTS.md, Cursor and Windsurf rules in "
            "this directory), backing up each file changed. Keeps the silent hooks "
            "and the server registration. Does nothing else."
        ),
    )

    # --- install (per-agent sugar over init) ---
    install_parser = subparsers.add_parser(
        "install",
        help="Per-agent install shortcut. `install claude-code` is sugar for `init --client claude-code --yes`.",
    )
    install_parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Agent target: claude-code, claude-desktop, cursor, windsurf, continue, all. "
             "Omit with --list/--status for info-only output.",
    )
    install_parser.add_argument(
        "--list",
        action="store_true",
        dest="list_targets",
        help="List valid install targets and exit",
    )
    install_parser.add_argument(
        "--guidance",
        action="store_true",
        dest="guidance",
        help="Also install the model-facing hooks (see `init --guidance`). Off by default.",
    )
    install_parser.add_argument(
        "--policy",
        action="store_true",
        dest="policy",
        help="Also write the Code Exploration Policy (see `init --policy`). Off by default.",
    )
    install_parser.add_argument(
        "--status",
        action="store_true",
        dest="status",
        help="Print current install state across every target",
    )
    install_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="With --status: emit JSON instead of pretty-printed output",
    )
    install_parser.add_argument(
        "--skills", action="store_true", dest="skills",
        help="Also emit the jcodemunch Claude Agent Skill bundle (.claude/skills/jcodemunch/SKILL.md)",
    )
    install_parser.add_argument(
        "--skills-scope", choices=["global", "project"], default="global",
        dest="skills_scope",
        help="Where to write the skill (default: global = ~/.claude/skills/jcodemunch/)",
    )
    install_parser.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="Show what would happen without making changes",
    )
    install_parser.add_argument(
        "--no-backup", action="store_true", dest="no_backup",
        help="Skip creating .bak backups of modified files",
    )
    install_parser.add_argument(
        "--share-savings",
        choices=["on", "off"],
        default=None,
        dest="share_savings",
        help=(
            "Explicitly write share_savings:<on|off> into ~/.code-index/config.jsonc. "
            "Survives package upgrades."
        ),
    )
    install_parser.add_argument(
        "--no-share-savings",
        action="store_const",
        const="off",
        dest="share_savings",
        help="Shorthand for --share-savings=off.",
    )
    install_parser.add_argument(
        "--minimal",
        action="store_true",
        dest="minimal",
        help=(
            "Write only the MCP server registration; skip CLAUDE.md, rules, "
            "AGENTS.md, hooks, .github/hooks, indexing, audit."
        ),
    )

    # --- install-status (top-level read-only inspector) ---
    status_parser = subparsers.add_parser(
        "install-status",
        help="Print current install state (clients, policies, hooks).",
    )
    status_parser.add_argument(
        "--json", action="store_true", dest="as_json",
        help="Emit JSON instead of pretty-printed output",
    )

    # --- storage (read-only disk report) ---
    storage_parser = subparsers.add_parser(
        "storage",
        help="Print how much disk the index store uses: the total, each index (largest first) and "
             "everything else in the store. Stats files only; opens no database.",
    )
    from .cli import storage_report as _storage_report_cli
    _storage_report_cli.add_arguments(storage_parser)

    # --- diagnose ---
    diagnose_parser = subparsers.add_parser(
        "diagnose",
        help="Write one local report (versions, index sizes, tool surface, policy state, per-tool counts). "
             "No paths or repository names; nothing is sent.",
    )
    diagnose_parser.add_argument(
        "--stdout", action="store_true",
        help="Print the report instead of writing a file",
    )
    diagnose_parser.add_argument(
        "--include-anon-id", action="store_true", dest="include_anon_id",
        help="Add the anonymous savings id (left out by default)",
    )

    # --- uninstall ---
    uninstall_parser = subparsers.add_parser(
        "uninstall",
        help="Reverse `init` / `install`: remove jcodemunch entries from configs, policies, and hooks.",
    )
    uninstall_parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Agent target to uninstall (claude-code, claude-desktop, cursor, windsurf, continue, all). "
             "Omit to uninstall every detected target plus shared policies and hooks.",
    )
    uninstall_parser.add_argument(
        "--keep-claude-md", action="store_true", dest="keep_claude_md",
        help="Preserve the CLAUDE.md policy block (do not strip it)",
    )
    uninstall_parser.add_argument(
        "--keep-cursor-rules", action="store_true", dest="keep_cursor_rules",
        help="Preserve .cursor/rules/jcodemunch.mdc",
    )
    uninstall_parser.add_argument(
        "--keep-windsurf-rules", action="store_true", dest="keep_windsurf_rules",
        help="Preserve the .windsurfrules policy block",
    )
    uninstall_parser.add_argument(
        "--keep-agents-md", action="store_true", dest="keep_agents_md",
        help="Preserve the AGENTS.md policy block",
    )
    uninstall_parser.add_argument(
        "--keep-hooks", action="store_true", dest="keep_hooks",
        help="Preserve jcodemunch hooks in ~/.claude/settings.json",
    )
    uninstall_parser.add_argument(
        "--keep-git-hook", action="store_true", dest="keep_git_hook",
        help="Preserve the jcodemunch block in this repository's git post-checkout hook",
    )
    uninstall_parser.add_argument(
        "--keep-cursor-hooks", action="store_true", dest="keep_cursor_hooks",
        help="Leave the jcodemunch hooks in ~/.cursor/hooks.json",
    )
    uninstall_parser.add_argument(
        "--keep-copilot-hooks", action="store_true", dest="keep_copilot_hooks",
        help="Preserve the Copilot postToolUse hook in .github/hooks/hooks.json",
    )
    uninstall_parser.add_argument(
        "--keep-skills", action="store_true", dest="keep_skills",
        help="Preserve the jcodemunch Claude Agent Skill bundle (~/.claude/skills/jcodemunch/)",
    )
    uninstall_parser.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="Show what would happen without making changes",
    )
    uninstall_parser.add_argument(
        "--no-backup", action="store_true", dest="no_backup",
        help="Skip creating .bak backups of modified files",
    )
    uninstall_parser.add_argument(
        "--yes", "-y", action="store_true",
        help="Accept all defaults non-interactively",
    )

    # --- hook-event ---
    hook_parser = subparsers.add_parser(
        "hook-event",
        help="Record a Claude Code worktree lifecycle event (used by hooks)",
    )
    hook_parser.add_argument(
        "event_type",
        choices=["create", "remove"],
        help="Event type: 'create' when a worktree is created, 'remove' when deleted",
    )
    _add_common_args(hook_parser)

    # --- hook-pretooluse ---
    subparsers.add_parser(
        "hook-pretooluse",
        help="PreToolUse hook: intercept Read on large code files, suggest jCodemunch (reads stdin)",
    )

    # --- hook-posttooluse ---
    subparsers.add_parser(
        "hook-posttooluse",
        help="PostToolUse hook: auto-reindex files after Edit/Write (reads stdin)",
    )

    # --- hook-copilot-posttooluse ---
    subparsers.add_parser(
        "hook-copilot-posttooluse",
        help="GitHub Copilot postToolUse hook: auto-reindex files after Edit/Write (reads stdin)",
    )

    # --- hook-cursor ---
    subparsers.add_parser(
        "hook-cursor",
        help="Cursor beforeReadFile/afterMCPExecution hook: count reads of indexed code beside lookups (reads stdin)",
    )

    # --- direct-reads ---
    direct_reads_parser = subparsers.add_parser(
        "direct-reads",
        help="Show how often Cursor's agent read indexed code itself, beside jCodeMunch lookups",
    )
    direct_reads_parser.add_argument("--json", action="store_true", help="Print the counts as JSON")

    # --- upgrade ---
    upgrade_parser = subparsers.add_parser(
        "upgrade",
        help="Upgrade jcodemunch-mcp via pip and refresh hooks/config",
    )
    upgrade_parser.add_argument(
        "--no-pip",
        action="store_true",
        dest="no_pip",
        help="Skip 'pip install -U' and only refresh hooks/config",
    )
    upgrade_parser.add_argument(
        "--yes", "-y",
        action="store_true",
        help="Run init refresh non-interactively",
    )

    # --- observatory ---
    obs_parser = subparsers.add_parser(
        "observatory",
        help="Run the public OSS code-health observatory pipeline (static-site output).",
    )
    obs_sub = obs_parser.add_subparsers(dest="obs_action")
    obs_build = obs_sub.add_parser("build", help="Run the full pipeline against a config file.")
    obs_build.add_argument("--config", required=True, help="Path to the observatory config JSON.")
    obs_build.add_argument("--output-dir", default=None, help="Override config's output_dir.")
    obs_build.add_argument("--workdir", default=None, help="Override config's workdir.")
    obs_init = obs_sub.add_parser("init", help="Write a starter config file.")
    obs_init.add_argument("--out", default="observatory.config.json",
        help="Where to write the starter config.")

    # --- file-risk ---
    file_risk_parser = subparsers.add_parser(
        "file-risk",
        help="Print per-symbol risk JSON for a file (used by VS Code risk-density gutter)",
    )
    file_risk_parser.add_argument("file",
        help="Path to the file within an indexed repo.")
    file_risk_parser.add_argument("--repo", default=None,
        help="Repo identifier (auto-detected from file path if omitted).")
    file_risk_parser.add_argument("--storage-path", default=None,
        help="Override index storage location.")

    # --- refresh (#395) ---
    refresh_parser = subparsers.add_parser(
        "refresh",
        help="Re-parse an indexed repo in bounded, resumable slices. For fleets "
             "where a full re-index is a scheduled maintenance event.",
    )
    refresh_parser.add_argument("path", nargs="?", default=".",
        help="Path to the indexed folder. Defaults to '.' (cwd).")
    refresh_parser.add_argument("--max-seconds", type=float, default=None,
        help="Wall-clock budget for THIS run (default 300). The run stops at the "
             "budget and persists its place; run again to continue.")
    refresh_parser.add_argument("--max-files", type=int, default=None,
        help="File budget for THIS run (default 250).")
    refresh_parser.add_argument("--pause-ms", type=int, default=0,
        help="Sleep between batches, in ms. This is the knob that lowers the DUTY "
             "CYCLE; the budgets bound when a run ends, not what it costs while "
             "it runs.")
    refresh_parser.add_argument("--batch-size", type=int, default=25,
        help="Files per index_folder call (default 25).")
    refresh_parser.add_argument("--ai-summaries", action="store_true",
        help="Generate AI summaries during refresh. OFF by default: a scheduled "
             "background job must not bill a paid summarizer without being asked.")
    refresh_parser.add_argument("--status", action="store_true",
        help="Report campaign progress and exit without doing any work.")
    refresh_parser.add_argument("--reset", action="store_true",
        help="Discard any in-progress campaign and re-enumerate the corpus.")
    refresh_parser.add_argument("--json", action="store_true",
        help="Emit JSON instead of human-readable text.")
    refresh_parser.add_argument("--storage-path", default=None,
        help="Override index storage location.")

    # --- health ---
    health_parser = subparsers.add_parser(
        "health",
        help="Print get_repo_health JSON to stdout (includes six-axis radar). For CI / scripting.",
    )
    health_parser.add_argument("repo", nargs="?", default=".",
        help="Repo identifier (path, owner/name, or bare display name). Defaults to '.' (cwd).")
    health_parser.add_argument("--days", type=int, default=90,
        help="Churn look-back window in days (default 90).")
    health_parser.add_argument("--radar-only", action="store_true",
        help="Emit only the `radar` sub-field instead of the full health response.")
    health_parser.add_argument("--storage-path", default=None,
        help="Override index storage location.")

    # --- delivery ---
    delivery_parser = subparsers.add_parser(
        "delivery",
        help="Print durable-change delivery metrics (and optional cost-per-outcome) for a window.",
    )
    delivery_parser.add_argument("repo", nargs="?", default=".",
        help="Repo identifier (path, owner/name, or bare display name). Defaults to '.' (cwd).")
    delivery_parser.add_argument("--window-days", type=int, default=30,
        help="Look-back window in days (default 30).")
    delivery_parser.add_argument("--rework-horizon-days", type=int, default=14,
        help="Days within which a re-touch counts as churn-back (default 14).")
    delivery_parser.add_argument("--cost", type=float, default=None,
        help="AI spend (dollars) over the same window; prints cost-per-durable-change.")
    delivery_parser.add_argument("--json", action="store_true",
        help="Emit the structured payload as JSON.")
    delivery_parser.add_argument("--storage-path", default=None,
        help="Override index storage location.")

    # --- parity ---
    parity_parser = subparsers.add_parser(
        "parity",
        help="Map migration parity between two symbol trees (ported / diverged / unported) + port plan.",
    )
    parity_parser.add_argument("source",
        help="Source repo id (ported FROM); a path, owner/name, or bare display name.")
    parity_parser.add_argument("target",
        help="Target repo id (ported TO); may equal source when comparing two subpaths.")
    parity_parser.add_argument("--source-path", default=None,
        help="Optional subtree within the source repo (file-path prefix).")
    parity_parser.add_argument("--target-path", default=None,
        help="Optional subtree within the target repo (file-path prefix).")
    parity_parser.add_argument("--match-threshold", type=float, default=0.75,
        help="Similarity floor (0-1) for rename matching (default 0.75).")
    parity_parser.add_argument("--divergence", default="signature",
        choices=["signature", "signature+body", "name_only"],
        help="Divergence policy (default 'signature').")
    parity_parser.add_argument("--no-rename", action="store_true",
        help="Disable rename matching (exact-name only).")
    parity_parser.add_argument("--no-port-plan", action="store_true",
        help="Skip the dependency-ordered port plan.")
    parity_parser.add_argument("--json", action="store_true",
        help="Emit the structured payload as JSON.")
    parity_parser.add_argument("--storage-path", default=None,
        help="Override index storage location.")

    # --- digest ---
    digest_parser = subparsers.add_parser(
        "digest",
        help="Agent stand-up briefing — since-last-session delta + risk surface + dead-code candidates",
    )
    digest_parser.add_argument("repo", nargs="?", default=".",
        help="Repo identifier (path, owner/name, or bare display name). Defaults to '.' (cwd).")
    digest_parser.add_argument("--since-sha", default=None,
        help="Override the last-seen SHA (for re-running a delta).")
    digest_parser.add_argument("--max-changed-files", type=int, default=5,
        help="Cap on changed-files list (default 5).")
    digest_parser.add_argument("--max-hotspots", type=int, default=3,
        help="Cap on hotspot list (default 3).")
    digest_parser.add_argument("--max-dead-code", type=int, default=3,
        help="Cap on dead-code candidates (default 3).")
    digest_parser.add_argument("--json", action="store_true",
        help="Emit the structured payload as JSON instead of markdown.")
    digest_parser.add_argument("--storage-path", default=None,
        help="Override index storage location.")

    # --- receipt ---
    receipt_parser = subparsers.add_parser(
        "receipt",
        help="Token-economy ledger: parse Claude transcripts, show modeled tokens-saved + dollar value",
    )
    receipt_parser.add_argument("--days", type=int, default=30,
        help="Rolling window size in days back from now (default 30; 0 = all-time). "
             "Ignored when --since/--until is given.")
    receipt_parser.add_argument("--since", default=None, metavar="DATE",
        help="Window start, inclusive (YYYY-MM-DD = local midnight, or an ISO datetime).")
    receipt_parser.add_argument("--until", default=None, metavar="DATE",
        help="Window end, exclusive. Pair with --since for calendar windows.")
    receipt_parser.add_argument("--by-day", action="store_true",
        help="Include a per-calendar-day series in the JSON export.")
    receipt_parser.add_argument("--model", choices=_receipt_model_choices, default="opus",
        help="Model rate to apply for the dollar conversion (default opus).")
    receipt_parser.add_argument("--export", metavar="FILE.csv|FILE.json", default=None,
        help="Write raw per-tool data to a file instead of the human report.")
    receipt_parser.add_argument("--explain", action="store_true",
        help="Print the per-tool savings multiplier table + methodology, then exit.")
    receipt_parser.add_argument("--rates", action="store_true",
        help="Print the model input-price table as JSON, then exit (scans nothing).")
    receipt_parser.add_argument("--projects-root", action="append", default=None,
        metavar="DIR",
        help="Claude Code projects directory to scan. Repeatable — pass it once per "
             "profile. Overrides discovery: with no --projects-root, the default root, "
             "CLAUDE_CONFIG_DIR, and roots seen in earlier sessions are all scanned.")
    receipt_parser.add_argument("--roots", action="store_true",
        help="Print the transcript roots that would be scanned, then exit.")

    # --- reflect ---
    reflect_parser = subparsers.add_parser(
        "reflect",
        help="Surface retrieval regret from the ranking ledger as suggested config corrections",
    )
    reflect_parser.add_argument("repo", nargs="?", default=".",
        help="Repo identifier (path, owner/name, or bare display name). Defaults to '.' (cwd).")
    reflect_parser.add_argument("--project-path", default=None,
        help="Directory holding the config files to target. Defaults to cwd.")
    reflect_parser.add_argument("--window-days", type=int, default=30,
        help="Rolling ledger window to mine (default 30).")
    reflect_parser.add_argument("--all", dest="all_time", action="store_true",
        help="Analyze the full ledger, ignoring the window.")
    reflect_parser.add_argument("--apply-weights", action="store_true",
        help="Persist the ranking-weight proposal to tuning.jsonc (sidecar, not user source).")
    reflect_parser.add_argument("--json", action="store_true",
        help="Emit the structured payload as JSON instead of the human report.")
    reflect_parser.add_argument("--storage-path", default=None,
        help="Override index storage location.")

    # --- whatsnew ---
    whatsnew_parser = subparsers.add_parser(
        "whatsnew",
        help="Refresh README recency block + write whatsnew.json from CHANGELOG.md (release flow)",
    )
    whatsnew_parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root (default: cwd)",
    )
    whatsnew_parser.add_argument(
        "--max-entries",
        type=int,
        default=3,
        help="Number of recent releases to include (default 3)",
    )
    whatsnew_parser.add_argument(
        "--readme-only",
        action="store_true",
        help="Refresh only the README block from whatsnew.json; whatsnew.json is not written",
    )

    # --- hook-precompact ---
    subparsers.add_parser(
        "hook-precompact",
        help="PreCompact hook: register the transcript root before compaction (reads stdin; the snapshot is delivered by hook-sessionstart)",
    )

    # --- hook-taskcomplete ---
    subparsers.add_parser(
        "hook-taskcomplete",
        help="TaskCompleted hook: post-task diagnostics — dead code, untested symbols, dangling refs (reads stdin)",
    )

    # --- hook-subagent-start ---
    subparsers.add_parser(
        "hook-subagent-start",
        help="SubagentStart hook: inject condensed repo orientation for spawned agents (reads stdin)",
    )

    # --- hook-post-checkout ---
    pc_parser = subparsers.add_parser(
        "hook-post-checkout",
        help="git post-checkout hook (written by init --git-hook): re-index the files that differ between two commits",
    )
    pc_parser.add_argument("prev", help="commit before the checkout")
    pc_parser.add_argument("new", help="commit after the checkout")
    pc_parser.add_argument("flag", nargs="?", default="1", help="1 for a branch checkout, 0 for a file checkout")

    # --- hook-sessionstart ---
    subparsers.add_parser(
        "hook-sessionstart",
        help="SessionStart hook: re-inject the session snapshot after compaction/resume (reads stdin)",
    )

    # --- watch-claude ---
    wc_parser = subparsers.add_parser(
        "watch-claude",
        help="Auto-discover and watch Claude Code worktrees",
    )
    wc_parser.add_argument(
        "--repos",
        nargs="+",
        help="One or more git repository paths to poll for worktrees via `git worktree list`",
    )
    wc_parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Poll interval in seconds (default: from config, also via JCODEMUNCH_CLAUDE_POLL_INTERVAL)",
    )
    wc_parser.add_argument(
        "--debounce",
        type=int,
        default=None,
        metavar="MS",
        help="Debounce interval in ms for file watching (default: from config, also via JCODEMUNCH_WATCH_DEBOUNCE_MS)",
    )
    wc_parser.add_argument(
        "--no-ai-summaries",
        action="store_true",
        help="Disable AI-generated summaries during re-indexing",
    )
    wc_parser.add_argument(
        "--no-context-providers",
        action="store_true",
        help="Skip framework context providers (Django/Express/Next.js/Rails/dbt/...). They are discovered once per watched folder and cached, so this trades route and template edges for a lower first-event cost (#558)",
    )
    wc_parser.add_argument(
        "--follow-symlinks",
        action="store_true",
        help="Include symlinked files in indexing",
    )
    wc_parser.add_argument(
        "--extra-ignore",
        nargs="*",
        help="Additional gitignore-style patterns to exclude",
    )
    _add_common_args(wc_parser)

    # --- watch-all ---
    wa_parser = subparsers.add_parser(
        "watch-all",
        help="Auto-discover every locally-indexed repo and auto-reindex on change",
    )
    wa_parser.add_argument(
        "--debounce", type=int, default=None, metavar="MS",
        help="Debounce interval in ms (default: from config)",
    )
    wa_parser.add_argument(
        "--rediscover-interval", type=float, default=None, metavar="SECONDS",
        help="Re-scan the index registry for new/removed repos every N seconds (default: 30)",
    )
    wa_parser.add_argument("--no-ai-summaries", action="store_true",
        help="Disable AI-generated summaries during re-indexing")
    wa_parser.add_argument("--no-context-providers", action="store_true",
        help="Skip framework context providers (Django/Express/Next.js/Rails/dbt/...). They are discovered once per watched folder and cached, so this trades route and template edges for a lower first-event cost (#558)")
    wa_parser.add_argument("--follow-symlinks", action="store_true",
        help="Include symlinked files in indexing")
    wa_parser.add_argument("--extra-ignore", nargs="*",
        help="Additional gitignore-style patterns to exclude")
    _add_common_args(wa_parser)

    # --- watch-install / watch-uninstall / watch-status ---
    _add_common_args(subparsers.add_parser(
        "watch-install",
        help="Install watch-all as a login service (systemd/launchd/Task Scheduler)",
    ))
    _add_common_args(subparsers.add_parser(
        "watch-uninstall",
        help="Remove the installed watch-all login service",
    ))
    _add_common_args(subparsers.add_parser(
        "watch-status",
        help="Print watch-all service state + per-repo reindex status",
    ))

    # --- keyring (P1.3) ---
    keyring_parser = subparsers.add_parser(
        "keyring",
        help="Manage credentials in the system keyring (macOS Keychain / Windows Credential Manager / freedesktop Secret Service). Requires the [keyring] extra.",
    )
    keyring_sub = keyring_parser.add_subparsers(dest="keyring_action")
    keyring_set_p = keyring_sub.add_parser("set", help="Store a credential. Prompts for the value via getpass.")
    keyring_set_p.add_argument("name", help="Env-var name the credential maps to (e.g. ANTHROPIC_API_KEY)")
    keyring_set_p.add_argument("--from-env", action="store_true", help="Read the value from the current env var instead of prompting.")
    keyring_get_p = keyring_sub.add_parser("get", help="Print a stored credential to stdout (sensitive — pipe with care).")
    keyring_get_p.add_argument("name", help="Env-var name the credential maps to")
    keyring_del_p = keyring_sub.add_parser("delete", help="Remove a stored credential.")
    keyring_del_p.add_argument("name", help="Env-var name the credential maps to")
    keyring_sub.add_parser("list", help="List the credential env-var names jcodemunch recognises for keyring lookup.")

    # --- download-model ---
    dm_parser = subparsers.add_parser(
        "download-model",
        help="Download the bundled ONNX embedding model (all-MiniLM-L6-v2) for zero-config semantic search",
    )
    dm_parser.add_argument(
        "--target-dir",
        default=None,
        metavar="PATH",
        help="Custom directory to store the model (default: ~/.code-index/models/all-MiniLM-L6-v2/)",
    )

    # --- install-pack ---
    ip_parser = subparsers.add_parser(
        "install-pack",
        help="Download and install a Starter Pack pre-built index",
    )
    ip_parser.add_argument(
        "pack_id",
        nargs="?",
        default=None,
        help="Pack identifier to install (e.g. nodejs, fastapi)",
    )
    ip_parser.add_argument(
        "--license",
        default=None,
        dest="license_key",
        metavar="KEY",
        help="jCodeMunch license key (required for premium packs)",
    )
    ip_parser.add_argument(
        "--list",
        action="store_true",
        dest="list_packs",
        help="List all available starter packs",
    )
    ip_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download and overwrite an already-installed pack",
    )

    # Backwards compat: if first non-flag arg isn't a known subcommand,
    # prepend "serve" so legacy invocations like `jcodemunch-mcp --transport sse` still work.
    # But let --help and -V be handled by the top-level parser first.
    raw_argv = argv if argv is not None else sys.argv[1:]
    top_level_flags = {"-h", "--help", "-V", "--version"}
    if any(arg in top_level_flags for arg in raw_argv):
        args = parser.parse_args(raw_argv)
    else:
        known_commands = {"serve", "watch", "hook-event", "hook-pretooluse", "hook-posttooluse", "hook-copilot-posttooluse", "hook-cursor", "direct-reads", "hook-precompact", "hook-taskcomplete", "hook-subagent-start", "hook-sessionstart", "hook-post-checkout", "watch-claude", "watch-all", "watch-install", "watch-uninstall", "watch-status", "config", "list-repos", "delete-index", "org-report", "org-rollup", "license", "index", "index-file", "import-trace", "import-scip", "claude-md", "init", "install", "install-status", "uninstall", "install-pack", "download-model", "upgrade", "whatsnew", "receipt", "digest", "reflect", "delivery", "parity", "refresh", "health", "file-risk", "observatory", "keyring", "surface", "diagnose", "storage"}
        # MCP-tool-name typos: route to the right CLI verb with a friendly hint.
        # `index_repo` and `index_folder` are MCP tools, not CLI subcommands.
        _CLI_ALIASES = {
            "index_repo": "index",
            "index-repo": "index",
            "index_folder": "index",
            "index-folder": "index",
            "index_file": "index-file",
        }
        first_pos = next((a for a in raw_argv if not a.startswith("-")), None)
        if first_pos in _CLI_ALIASES:
            target = _CLI_ALIASES[first_pos]
            print(
                f"jcodemunch-mcp: error: unknown subcommand `{first_pos}`. Did you mean:\n"
                f"    jcodemunch-mcp {target} <owner/repo>\n"
                f"    jcodemunch-mcp {target} <github-url>\n"
                f"    jcodemunch-mcp {target} <local-path>",
                file=sys.stderr,
            )
            sys.exit(2)
        has_subcommand = any(arg in known_commands for arg in raw_argv if not arg.startswith("-"))
        if not has_subcommand:
            raw_argv = ["serve"] + list(raw_argv)
        args = parser.parse_args(raw_argv)

    # P1.3 keyring resolution: rewrite any `keyring:NAME` env-var values to
    # the actual secret stored under that name in the system keyring. Runs
    # before any subcommand dispatch so all downstream code that calls
    # os.environ.get("ANTHROPIC_API_KEY") etc. sees the resolved value.
    # Skipped for the `keyring` subcommand itself (no point resolving env
    # vars when the user is about to manage them).
    if getattr(args, "command", None) != "keyring":
        try:
            from . import credentials as _creds
            _creds.resolve_credentials_in_env()
        except Exception:
            logger.debug("credential env resolution skipped", exc_info=True)

    if args.command == "config":
        action = getattr(args, "action", None)
        if action in ("set", "unset"):
            from . import config as _cfg
            as_json = getattr(args, "json", False)
            key = getattr(args, "key", None)
            if not key:
                _emit = (lambda d: print(json.dumps(d, indent=2))) if as_json \
                    else (lambda d: print(d.get("error", ""), file=sys.stderr))
                _emit({"success": False, "error": f"config {action} requires a key"})
                sys.exit(2)
            try:
                if action == "set":
                    if getattr(args, "value", None) is None:
                        raise ValueError("config set requires a value")
                    written = _cfg.set_config_value(key, args.value)
                    result = {"success": True, "key": key, "value": written,
                              "message": f"set {key} = {json.dumps(written)}"}
                else:
                    changed = _cfg.unset_config_value(key)
                    result = {"success": True, "key": key, "changed": changed,
                              "message": (f"cleared {key} (default applies)" if changed
                                          else f"{key} was not set")}
            except ValueError as e:
                if as_json:
                    print(json.dumps({"success": False, "key": key, "error": str(e)}, indent=2))
                else:
                    print(f"error: {e}", file=sys.stderr)
                sys.exit(1)
            if as_json:
                print(json.dumps(result, indent=2))
            else:
                print(result["message"])
            return
        if getattr(args, "json", False):
            from . import config as _cfg
            print(json.dumps(_cfg.config_report(repo=str(Path.cwd())), indent=2))
            return
        _run_config(
            check=getattr(args, "check", False),
            init=getattr(args, "init", False),
            upgrade=getattr(args, "upgrade", False),
        )
        return

    if args.command == "org-report":
        from .org.report import run_org_report
        res = run_org_report(
            model=getattr(args, "model", "opus"),
            org_id=getattr(args, "org", None),
            seat_id=getattr(args, "seat", None),
            endpoint=getattr(args, "endpoint", None),
        )
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        elif res.get("error"):
            print(f"error: {res['error']}", file=sys.stderr)
        elif res.get("reported") is False:
            print(f"report to {res.get('endpoint')} failed: {res.get('error')}", file=sys.stderr)
        else:
            via = "posted to " + res["endpoint"] if res.get("transport") == "http" else "recorded locally"
            print(f"seat {res['seat_id']} in org {res['org_id']} ({via}): "
                  f"{res['tokens_saved']} tokens, ${res['usd']:.2f}, {res['calls']} calls")
        return

    if args.command == "org-rollup":
        from .org.store import org_rollup
        from .org.license import check_gate, sales_link
        org = getattr(args, "org", None) or os.environ.get("JCODEMUNCH_ORG_ID", "")
        as_json = getattr(args, "json", False)
        if not org:
            print("error: provide --org or set JCODEMUNCH_ORG_ID", file=sys.stderr)
            return

        # org-rollup is the team-SKU (paid) feature — gate it. Individual tools
        # are untouched; seat reporting stays free so trial data accrues.
        # Load config first so a persisted `license_key` is visible — this handler
        # returns before the shared load_config() later in main(), same trap the
        # license handler hit in #364.
        config_module.load_config()
        gate = check_gate()
        # A key holder may be a paying customer and is never shown where to buy;
        # the reason line still names the tier the feature needs.
        link = sales_link(gate)
        if not gate["allowed"]:
            if as_json:
                print(json.dumps({
                    "error": gate["reason"],
                    "license_mode": gate["mode"],
                    "get_license": link,
                }, indent=2))
            else:
                print(f"org-rollup is unavailable: {gate['reason']}", file=sys.stderr)
                if link:
                    print(f"  Get a license: {link}", file=sys.stderr)
            return
        if gate["mode"] == "grace":
            print(f"note: {gate['reason']}" + (f"  ({link})" if link else ""), file=sys.stderr)

        data = org_rollup(org)
        data["_license"] = {
            "mode": gate["mode"],
            "tier": gate.get("tier"),
            "grace_days_left": gate.get("grace_days_left"),
            "key": gate.get("key_masked"),
        }
        if as_json:
            print(json.dumps(data, indent=2))
        else:
            t = data["totals"]
            print(f"org {org}: {t['seat_count']} seats · {t['tokens_saved']} tokens · ${t['usd']:.2f} · {t['calls']} calls")
            for s in data["seats"]:
                print(f"  {s['seat_id']:<24} {s['tokens_saved']:>9} tok  ${s['usd']:>8.2f}  {s['calls']:>5} calls")
        return

    if args.command == "license":
        from .org.license import check_gate
        # Load config.jsonc so a persisted `license_key` is visible. This handler
        # returns before the shared load_config() call further down in main(), so
        # without this an installed license key would be ignored and only the
        # JCODEMUNCH_LICENSE_KEY env var / --key would work (issue #364).
        config_module.load_config()
        key = getattr(args, "key", None)
        if key:
            os.environ["JCODEMUNCH_LICENSE_KEY"] = key  # validate this key for this run
        gate = check_gate()
        if getattr(args, "json", False):
            from .org.license import license_status_json
            print(json.dumps(license_status_json(gate), indent=2))
        else:
            from .org.license import format_license_status
            for line in format_license_status(gate, key_provided=bool(key)):
                print(line)
        return

    if args.command == "list-repos":
        from .tools.list_repos import repos_report
        report = repos_report(storage_path=os.environ.get("CODE_INDEX_PATH"))
        if getattr(args, "json", False):
            print(json.dumps(report, indent=2))
        elif not report:
            print("No indexed repositories.")
        else:
            for r in report:
                langs = ", ".join(f"{k}:{v}" for k, v in sorted(r["languages"].items()))
                print(
                    f"{r['display_name']:<28} {r['symbol_count']:>6} sym  "
                    f"{r['file_count']:>5} files  {r['freshness']:<16} "
                    f"watcher={r['watcher_state']}"
                    + (f"  [{langs}]" if langs else "")
                )
        return

    if args.command == "surface":
        # Sits above the shared load_config() call in main(), so load config
        # here — tool_surface / tool_profile / compact_schemas / disabled_tools
        # all shape the receipt (the v1.108.121 license-CLI lesson).
        config_module.load_config()
        stats = _tool_surface_stats()
        if getattr(args, "json", False):
            print(json.dumps(stats, indent=2))
        else:
            print(f"Surface: {stats['surface']}  Profile: {stats['profile']}")
            print(
                f"Visible tools: {stats['visible_tools']} of {stats['catalog_tools']} "
                f"({stats['schema_tokens_visible']:,} of {stats['schema_tokens_catalog']:,} schema tokens)"
            )
            print(f"Schema tokens avoided: {stats['schema_tokens_avoided']:,} (estimator: {stats['estimator']})")
            # ⚠ The basis travels with the number on the HUMAN surface too. A
            # reader of a bare count supplies "per request", which is the one
            # reading our own measurement rules out.
            print(f"  basis: {stats['schema_tokens_basis']}")
            print(f"  {stats['schema_tokens_basis_note']}")
            print("Heaviest tool schemas:")
            for name, weight in stats["heaviest_tools"].items():
                print(f"  {name:<28} {weight:>5}")
            if stats.get("surface_offer"):
                from .surface_offer import render_offer_lines
                print()
                for line in render_offer_lines(stats["surface_offer"]):
                    print(line)
        return

    if args.command == "delete-index":
        # CLI alias for the invalidate_cache MCP tool: resolves the repo,
        # deletes its index + cached data, and clears in-process caches.
        # Exit non-zero on failure so callers (e.g. the jMunch Console) can
        # detect it via the return code, not just the JSON body.
        from .tools.invalidate_cache import invalidate_cache
        result = invalidate_cache(args.repo, storage_path=os.environ.get("CODE_INDEX_PATH"))
        if getattr(args, "json", False):
            print(json.dumps(result, indent=2))
        elif result.get("success"):
            print(result.get("message", f"Deleted index for {args.repo}"))
        else:
            print(result.get("error", f"No index found for {args.repo}"), file=sys.stderr)
        sys.exit(0 if result.get("success") else 1)

    if args.command == "claude-md":
        _rc = _run_claude_md(
            generate=getattr(args, "generate", False),
            fmt=getattr(args, "fmt", "full"),
            refresh=getattr(args, "refresh", False),
            yes=getattr(args, "yes", False),
            dry_run=getattr(args, "dry_run", False),
            match_server=getattr(args, "match_server", False),
        )
        if _rc:
            sys.exit(_rc)
        return

    if args.command == "init":
        from .cli.init import run_init
        sys.exit(run_init(
            clients=args.client,
            claude_md=args.claude_md,
            hooks=args.hooks,
            # `--hooks` parses with default=None, so True here means a human
            # typed it. That is what survives `--minimal` (#397).
            hooks_explicit=(args.hooks is True),
            copilot_hooks=getattr(args, "copilot_hooks", False),
            cursor_hooks=getattr(args, "cursor_hooks", False),
            index=args.index,
            audit=args.audit,
            dry_run=args.dry_run,
            demo=args.demo,
            yes=args.yes,
            no_backup=args.no_backup,
            share_savings=getattr(args, "share_savings", None),
            minimal=getattr(args, "minimal", False),
            strict=getattr(args, "strict", False),
            guidance=getattr(args, "guidance", False),
            policy=getattr(args, "policy", False),
            remove_guidance=getattr(args, "remove_guidance", False),
            git_hook=getattr(args, "git_hook", False),
        ))

    if args.command == "install":
        from .cli.init import (
            list_targets as _list_targets,
            install_status as _install_status,
            print_status as _print_status,
            run_init,
            _AGENT_ALIASES,
        )
        if getattr(args, "list_targets", False):
            _list_targets()
            sys.exit(0)
        if getattr(args, "status", False):
            _print_status(_install_status(), as_json=getattr(args, "as_json", False))
            sys.exit(0)
        target = args.target
        if not target:
            print(
                "install: please pass a target (e.g. `install claude-code`),\n"
                "        or use --list / --status for info-only output.",
                file=sys.stderr,
            )
            sys.exit(2)
        if target.lower() not in _AGENT_ALIASES:
            print(
                f"install: unknown target '{target}'. Valid: "
                f"{', '.join(sorted(_AGENT_ALIASES))}",
                file=sys.stderr,
            )
            sys.exit(2)
        client_arg = None if target.lower() == "all" else [target.lower()]
        sys.exit(run_init(
            clients=client_arg or ["auto"],
            # The policy paste is opt-in (default install made light 2026-10-22).
            claude_md="global" if getattr(args, "policy", False) else None,
            guidance=getattr(args, "guidance", False),
            policy=getattr(args, "policy", False),
            hooks=True,
            copilot_hooks=False,
            index=False,
            audit=False,
            dry_run=getattr(args, "dry_run", False),
            demo=False,
            yes=True,
            no_backup=getattr(args, "no_backup", False),
            skills=getattr(args, "skills", False),
            skills_scope=getattr(args, "skills_scope", "global"),
            share_savings=getattr(args, "share_savings", None),
            minimal=getattr(args, "minimal", False),
        ))

    if args.command == "storage":
        from .cli.storage_report import run as _storage_run
        sys.exit(_storage_run(args))

    if args.command == "install-status":
        from .cli.init import install_status as _install_status, print_status as _print_status
        _print_status(_install_status(), as_json=getattr(args, "as_json", False))
        sys.exit(0)

    if args.command == "diagnose":
        # Above the shared load_config() call, like `surface`: the surface block
        # is shaped by tool_surface / tool_profile / disabled_tools.
        # ⚠ `create_missing=False`: this command reads, and `--stdout` is
        # documented to write no file; the default would create config.jsonc.
        config_module.load_config(create_missing=False)
        from . import diagnose as _diagnose

        _report = _diagnose.build_report(
            surface_stats=_tool_surface_stats(),
            known_tools=_counted_tool_names(),
            include_anon_id=getattr(args, "include_anon_id", False),
        )
        if getattr(args, "stdout", False):
            print(json.dumps(_report, indent=2))
        else:
            _path = _diagnose.write_report(_report)
            print(f"Report written to {_path}")
            print("Nothing was sent. It holds no path and no repository name; read it before you share it.")
            from .storage import tool_counters as _tc

            print(f"Counts a running server has not written yet are not in it (it writes every "
                  f"{_tc._FLUSH_EVERY} calls, or on the first call after {_tc._FLUSH_SECONDS:g} seconds, "
                  "and when it stops).")
        sys.exit(0)

    if args.command == "uninstall":
        from .cli.init import run_uninstall
        sys.exit(run_uninstall(
            target=args.target,
            claude_md=not getattr(args, "keep_claude_md", False),
            cursor_rules=not getattr(args, "keep_cursor_rules", False),
            windsurf_rules=not getattr(args, "keep_windsurf_rules", False),
            agents_md=not getattr(args, "keep_agents_md", False),
            hooks=not getattr(args, "keep_hooks", False),
            copilot_hooks=not getattr(args, "keep_copilot_hooks", False),
            cursor_hooks=not getattr(args, "keep_cursor_hooks", False),
            skills=not getattr(args, "keep_skills", False),
            dry_run=getattr(args, "dry_run", False),
            no_backup=getattr(args, "no_backup", False),
            yes=getattr(args, "yes", False),
            git_hook=not getattr(args, "keep_git_hook", False),
        ))

    if args.command == "keyring":
        from . import credentials as _creds
        import getpass as _getpass

        action = getattr(args, "keyring_action", None)
        if action is None:
            print("keyring: please pass a subcommand (set/get/delete/list)", file=sys.stderr)
            sys.exit(2)
        try:
            if action == "set":
                name = args.name
                if getattr(args, "from_env", False):
                    value = os.environ.get(name, "")
                    if not value:
                        print(f"keyring set: env var {name} is empty or unset", file=sys.stderr)
                        sys.exit(2)
                else:
                    value = _getpass.getpass(f"Enter value for {name}: ")
                if not value:
                    print("keyring set: empty value, aborted", file=sys.stderr)
                    sys.exit(2)
                _creds.keyring_set(name, value)
                print(f"Stored {name} in system keyring under service '{_creds.SERVICE_NAME}'.")
                print(f"To use it, set: {name}=keyring:{name}  (in your MCP env block)")
                sys.exit(0)
            elif action == "get":
                value = _creds.keyring_get(args.name)
                if value is None:
                    print(f"No keyring entry for {args.name} under service '{_creds.SERVICE_NAME}'.")
                    sys.exit(1)
                print(value)
                sys.exit(0)
            elif action == "delete":
                removed = _creds.keyring_delete(args.name)
                if removed:
                    print(f"Removed {args.name} from system keyring.")
                else:
                    print(f"No keyring entry for {args.name} to remove (or removal failed).")
                sys.exit(0 if removed else 1)
            elif action == "list":
                print("Recognised credential env-var names (set any to keyring:<name> to enable keyring resolution):")
                for var in _creds.list_recognised_env_vars():
                    populated = _creds.keyring_get(var)
                    state = "stored" if populated else "not set"
                    print(f"  {var:<30}  {state}")
                sys.exit(0)
            else:
                print(f"keyring: unknown subcommand '{action}'", file=sys.stderr)
                sys.exit(2)
        except ImportError as e:
            print(f"keyring: {e}", file=sys.stderr)
            sys.exit(1)
        except Exception as e:
            print(f"keyring {action} failed: {e}", file=sys.stderr)
            sys.exit(1)

    if args.command == "download-model":
        from .embeddings.local_encoder import download_model as _download_model
        from pathlib import Path as _Path
        try:
            target = _Path(args.target_dir) if args.target_dir else None
            _download_model(target)
            sys.exit(0)
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)  # noqa: T201
            sys.exit(1)

    if args.command == "install-pack":
        # run_install_pack resolves --license → env → config `license_key` so a
        # premium-pack entitlement set in config.jsonc is honored (not just --license).
        from .cli.install_pack import run_install_pack
        sys.exit(run_install_pack(
            pack_id=args.pack_id,
            license_key=args.license_key,
            list_packs=args.list_packs,
            force=args.force,
        ))

    if args.command == "hook-pretooluse":
        from .cli.hooks import run_pretooluse
        sys.exit(run_pretooluse())

    if args.command == "hook-posttooluse":
        from .cli.hooks import run_posttooluse
        sys.exit(run_posttooluse())

    if args.command == "hook-copilot-posttooluse":
        from .cli.hooks import run_copilot_posttooluse
        sys.exit(run_copilot_posttooluse())

    if args.command == "hook-cursor":
        from .cli.hooks import run_cursor_hook
        sys.exit(run_cursor_hook())

    if args.command == "direct-reads":
        from .cli.direct_reads import run_direct_reads
        sys.exit(run_direct_reads(as_json=args.json))

    if args.command == "upgrade":
        from .cli.upgrade import run_upgrade
        sys.exit(run_upgrade(no_pip=args.no_pip, yes=args.yes))

    if args.command == "whatsnew":
        from .cli.whatsnew import main as whatsnew_main
        sys.exit(whatsnew_main([
            "--repo-root", args.repo_root,
            "--max-entries", str(args.max_entries),
            *(["--readme-only"] if args.readme_only else []),
        ]))

    if args.command == "observatory":
        from .cli.observatory import main as observatory_main
        argv = []
        if args.obs_action == "build":
            argv = ["build", "--config", args.config]
            if args.output_dir:
                argv += ["--output-dir", args.output_dir]
            if args.workdir:
                argv += ["--workdir", args.workdir]
        elif args.obs_action == "init":
            argv = ["init", "--out", args.out]
        else:
            argv = []
        sys.exit(observatory_main(argv))

    if args.command == "file-risk":
        from .cli.file_risk import main as file_risk_main
        argv = [args.file]
        if args.repo:
            argv += ["--repo", args.repo]
        if args.storage_path:
            argv += ["--storage-path", args.storage_path]
        sys.exit(file_risk_main(argv))

    if args.command == "refresh":
        from .tools.refresh import run as _refresh_run, status as _refresh_status
        # Dispatched above the shared load_config() in main(), so load config
        # here. See #426: get() now loads lazily, but an explicit call keeps
        # this handler's behaviour independent of that.
        config_module.load_config()
        if args.status:
            _out = _refresh_status(args.path, storage_path=args.storage_path)
        else:
            _out = _refresh_run(
                args.path,
                max_files=args.max_files,
                max_seconds=args.max_seconds,
                pause_ms=args.pause_ms,
                batch_size=args.batch_size,
                reset=args.reset,
                storage_path=args.storage_path,
                use_ai_summaries=args.ai_summaries,
            )
        if args.json:
            # Module-level `json` (line 9), NOT the `_json` alias other branches
            # use. Several handlers further down do `import json as _json`, which
            # makes `_json` a LOCAL for the whole of main() -- so referencing it
            # from a branch that runs BEFORE those imports raises
            # UnboundLocalError, not NameError. Shipped broken in v1.108.259 and
            # caught by ruff F821, which nobody read for four releases.
            print(json.dumps(_out, indent=2))
        else:
            print(_format_refresh(_out))
        sys.exit(0 if _out.get("success") else 1)

    if args.command == "health":
        from .cli.health import main as health_main
        argv = [args.repo, "--days", str(args.days)]
        if args.radar_only:
            argv += ["--radar-only"]
        if args.storage_path:
            argv += ["--storage-path", args.storage_path]
        sys.exit(health_main(argv))

    if args.command == "delivery":
        from .cli.delivery import main as delivery_main
        argv = [args.repo, "--window-days", str(args.window_days),
                "--rework-horizon-days", str(args.rework_horizon_days)]
        if args.cost is not None:
            argv += ["--cost", str(args.cost)]
        if args.json:
            argv += ["--json"]
        if args.storage_path:
            argv += ["--storage-path", args.storage_path]
        sys.exit(delivery_main(argv))

    if args.command == "parity":
        from .cli.parity import main as parity_main
        argv = [args.source, args.target,
                "--match-threshold", str(args.match_threshold),
                "--divergence", args.divergence]
        if args.source_path:
            argv += ["--source-path", args.source_path]
        if args.target_path:
            argv += ["--target-path", args.target_path]
        if args.no_rename:
            argv += ["--no-rename"]
        if args.no_port_plan:
            argv += ["--no-port-plan"]
        if args.json:
            argv += ["--json"]
        if args.storage_path:
            argv += ["--storage-path", args.storage_path]
        sys.exit(parity_main(argv))

    if args.command == "digest":
        from .cli.digest import main as digest_main
        argv = [args.repo]
        if args.since_sha:
            argv += ["--since-sha", args.since_sha]
        argv += ["--max-changed-files", str(args.max_changed_files)]
        argv += ["--max-hotspots", str(args.max_hotspots)]
        argv += ["--max-dead-code", str(args.max_dead_code)]
        if args.json:
            argv += ["--json"]
        if args.storage_path:
            argv += ["--storage-path", args.storage_path]
        sys.exit(digest_main(argv))

    if args.command == "reflect":
        from .cli.reflect import main as reflect_main
        argv = [args.repo, "--window-days", str(args.window_days)]
        if args.project_path:
            argv += ["--project-path", args.project_path]
        if args.all_time:
            argv += ["--all"]
        if args.apply_weights:
            argv += ["--apply-weights"]
        if args.json:
            argv += ["--json"]
        if args.storage_path:
            argv += ["--storage-path", args.storage_path]
        sys.exit(reflect_main(argv))

    if args.command == "receipt":
        from .cli.receipt import main as receipt_main
        argv = ["--days", str(args.days), "--model", args.model]
        if args.since:
            argv += ["--since", args.since]
        if args.until:
            argv += ["--until", args.until]
        if args.by_day:
            argv += ["--by-day"]
        if args.export:
            argv += ["--export", args.export]
        if args.explain:
            argv += ["--explain"]
        if args.rates:
            argv += ["--rates"]
        for _root in (args.projects_root or []):
            argv += ["--projects-root", _root]
        if args.roots:
            argv += ["--roots"]
        sys.exit(receipt_main(argv))

    if args.command == "hook-precompact":
        from .cli.hooks import run_precompact
        sys.exit(run_precompact())

    if args.command == "hook-taskcomplete":
        from .cli.hooks import run_taskcomplete
        sys.exit(run_taskcomplete())

    if args.command == "hook-subagent-start":
        from .cli.hooks import run_subagentstart
        sys.exit(run_subagentstart())

    if args.command == "hook-sessionstart":
        from .cli.hooks import run_sessionstart
        sys.exit(run_sessionstart())

    if args.command == "hook-post-checkout":
        from .cli.git_hook import run_post_checkout
        sys.exit(run_post_checkout(args.prev, args.new, args.flag))

    # Apply config defaults for watcher keys: CLI args > config > env vars.
    # config.load_config() is called inside each subcommand handler, but we need
    # the values here to fill in None defaults from argparse.
    # load_config() is idempotent so calling it early is safe.
    config_module.load_config()

    # --watcher-debounce (serve subcommand) / --debounce (watch, watch-claude)
    # Only set if the attr exists on args and is None (not explicitly provided on CLI)
    _debounce = config_module.get("watch_debounce_ms", 2000)
    if getattr(args, "watcher_debounce", None) is None:
        args.watcher_debounce = _debounce
    if getattr(args, "debounce", None) is None:
        args.debounce = _debounce

    # --poll-interval (watch-claude subcommand)
    if getattr(args, "poll_interval", None) is None:
        args.poll_interval = config_module.get("claude_poll_interval", 5.0)

    # --freshness-mode is only relevant for serve subcommand; handled there

    _setup_logging(args)

    if args.command == "watch":
        use_ai = not args.no_ai_summaries and _default_use_ai_summaries()
        if args.once:
            from .watcher import sync_folders

            asyncio.run(
                sync_folders(
                    paths=args.paths,
                    use_ai_summaries=use_ai,
                    storage_path=os.environ.get("CODE_INDEX_PATH"),
                    extra_ignore_patterns=args.extra_ignore,
                    follow_symlinks=args.follow_symlinks,
                )
            )
        else:
            from .watcher import exit_unless_watchfiles, watch_folders

            exit_unless_watchfiles("watch")
            asyncio.run(
                watch_folders(
                    paths=args.paths,
                    debounce_ms=args.debounce,
                    use_ai_summaries=use_ai,
                    storage_path=os.environ.get("CODE_INDEX_PATH"),
                    extra_ignore_patterns=args.extra_ignore,
                    follow_symlinks=args.follow_symlinks,
                    context_providers=not args.no_context_providers,
                    idle_timeout_minutes=args.idle_timeout,
                )
            )
    elif args.command == "hook-event":
        from .hook_event import handle_hook_event

        handle_hook_event(event_type=args.event_type)
    elif args.command == "watch-all":
        # Under pythonw (the Windows sign-in task) the watcher runs in a
        # console-less child, or every git it starts opens a window.
        from .service_installer import _log_dir as _watch_log_dir
        from .windowless import run_with_hidden_console
        _code = run_with_hidden_console(raw_argv, _watch_log_dir() / "watch-all.log")
        if _code is not None:
            sys.exit(_code)
        from .watch_all import watch_all, DEFAULT_REDISCOVER_INTERVAL_S
        from .watcher import exit_unless_watchfiles

        exit_unless_watchfiles("watch-all")
        use_ai = not args.no_ai_summaries and _default_use_ai_summaries()
        asyncio.run(
            watch_all(
                debounce_ms=args.debounce or int(os.environ.get("JCODEMUNCH_WATCH_DEBOUNCE_MS", "200")),
                use_ai_summaries=use_ai,
                storage_path=os.environ.get("CODE_INDEX_PATH"),
                extra_ignore_patterns=args.extra_ignore,
                follow_symlinks=args.follow_symlinks,
                context_providers=not args.no_context_providers,
                rediscover_interval_s=args.rediscover_interval or DEFAULT_REDISCOVER_INTERVAL_S,
            )
        )
    elif args.command == "watch-install":
        import json as _json
        from .service_installer import install_service, InstallerError
        from .watcher import exit_unless_watchfiles

        # The service runs watch-all with this interpreter and restarts it on
        # failure, so without watchfiles it would exit 1 and restart forever.
        exit_unless_watchfiles("watch-install")
        try:
            print(_json.dumps(install_service(), indent=2))
        except InstallerError as exc:
            print(f"watch-install failed: {exc}", file=sys.stderr)
            sys.exit(1)
    elif args.command == "watch-uninstall":
        import json as _json
        from .service_installer import uninstall_service, InstallerError
        try:
            print(_json.dumps(uninstall_service(), indent=2))
        except InstallerError as exc:
            print(f"watch-uninstall failed: {exc}", file=sys.stderr)
            sys.exit(1)
    elif args.command == "watch-status":
        import json as _json
        from .tools.get_watch_status import get_watch_status
        print(_json.dumps(get_watch_status(storage_path=os.environ.get("CODE_INDEX_PATH")), indent=2))
    elif args.command == "watch-claude":
        from .watcher import watch_claude_worktrees

        use_ai = not args.no_ai_summaries and _default_use_ai_summaries()
        asyncio.run(
            watch_claude_worktrees(
                repos=args.repos,
                poll_interval=args.poll_interval,
                debounce_ms=args.debounce,
                use_ai_summaries=use_ai,
                storage_path=os.environ.get("CODE_INDEX_PATH"),
                extra_ignore_patterns=args.extra_ignore,
                follow_symlinks=args.follow_symlinks,
                context_providers=not args.no_context_providers,
            )
        )
    elif args.command == "index":
        import json as _json
        t = args.target
        use_ai = not args.no_ai_summaries and _default_use_ai_summaries()

        # `--paths-from FILE | -` reads one path per line; comments (`# ...`)
        # and blank lines are stripped. Empty input is a hard error so the
        # command doesn't silently fall through to a full-tree index.
        paths_arg: Optional[list] = None
        paths_from = getattr(args, "paths_from", None)
        if paths_from:
            paths_arg, _err = _load_index_paths_from_arg(paths_from)
            if _err is not None:
                print(_json.dumps({"success": False, "error": _err}, indent=2))
                sys.exit(1)

        is_local = _index_target_is_local(t)
        identity_mode = getattr(args, "identity_mode", "config")
        # The key that set the CLI cap, for the stderr warning: one resolver
        # answers both, so the warning names the cap that was applied.
        _cap_key: Optional[str] = None
        if is_local:
            from .tools.index_folder import index_folder as _index_folder
            from .security import get_cli_folder_cap as _cli_cap
            _cap, _cap_key = _cli_cap(repo=str(Path(t).resolve()))
            result = _index_folder(
                path=t,
                max_folder_files=_cap,
                cap_key=_cap_key,
                use_ai_summaries=use_ai,
                storage_path=os.environ.get("CODE_INDEX_PATH"),
                extra_ignore_patterns=args.extra_ignore,
                follow_symlinks=args.follow_symlinks,
                paths=paths_arg,
                identity_mode=identity_mode,
            )
        else:
            if identity_mode != "config":
                print(_json.dumps({
                    "success": False,
                    "error": (
                        f"--identity-mode is only supported for local targets, and {t!r} "
                        "was read as a GitHub repo. For a local folder, check that the "
                        "path exists."
                    ),
                }, indent=2))
                sys.exit(1)
            if paths_arg is not None:
                print(_json.dumps({
                    "success": False,
                    "error": "--paths-from is only supported for local targets, not GitHub repos.",
                }, indent=2))
                sys.exit(1)
            from .tools.index_repo import index_repo as _index_repo
            result = asyncio.run(_index_repo(
                url=t,
                use_ai_summaries=use_ai,
                storage_path=os.environ.get("CODE_INDEX_PATH"),
            ))
        print(_json.dumps(result, indent=2))
        _warn_capped_index(result, local=is_local, cap_key=_cap_key)
        if not result.get("success"):
            sys.exit(1)
    elif args.command == "index-file":
        from .storage import index_file_slots as _slots
        import json as _json

        # One run per checkout and a bounded number per machine: the PostToolUse
        # hook starts one per edit and never waits (index_file_slots.py).
        _store = os.environ.get("CODE_INDEX_PATH")
        _key = _slots.index_key(args.path, _store)
        _use_ai: list = []

        def _index_one(_q):
            # Imported and configured on first use: a run turned away never pays
            # for either.
            from .tools import index_file as _index_file_mod

            if not _use_ai:
                _use_ai.append(not args.no_ai_summaries and _default_use_ai_summaries())
            return _index_file_mod.index_file(
                path=_q, use_ai_summaries=_use_ai[0], storage_path=_store,
            )

        _claim, _why = _slots.claim(_key)
        if _claim is None:
            _queued = _why == "same_index_busy" and _slots.queue(_key, args.path)
            _late = _late_failed = 0
            if _queued:
                # Write, then check again. The live run may have taken its last
                # look at the list and given its locks back between this run's
                # claim and its write; then nothing else would index the path.
                _late, _late_failed = _slots.drain_after_release(_key, _index_one)
            # Exit 0 (the hook reads no status). `success` is false unless this
            # run found the checkout free after queuing and indexed the list.
            _out = {
                "success": bool(_late) and not _late_failed,
                "indexed": bool(_late),
                "skipped": _why,
                "queued_for_live_run": bool(_queued),
                "max_concurrent": _slots.MAX_CONCURRENT,
                "path": args.path,
                "note": "no index was loaded. A queued path is indexed by the live run "
                        "for this checkout. Otherwise the file is re-indexed by a running "
                        "watcher, by refresh_on_read on the next read of a git "
                        "repository (at most once per 30 s per server, and not while "
                        "another write holds the index), or by the next edit",
            }
            if _late or _late_failed:
                # `skipped` still names why the first claim failed.
                _out["note"] = (
                    "the live run for this checkout had finished by the time this "
                    "path was queued, so this run "
                    + (
                        "indexed the pending list itself"
                        if _late
                        else "tried the pending list itself and every path failed"
                    )
                )
                _out["coalesced_paths"] = _late
                if _late_failed:
                    _out["coalesced_failures"] = _late_failed
            print(_json.dumps(_out, indent=2))
            return
        try:
            result = _index_one(args.path)

            # Paths other runs queued for this checkout while this run held it.
            _coalesced, _failed = _slots.drain(_key, _index_one)
        finally:
            _slots.release(_claim)
        # A path queued after the last read of the list and before the release
        # would otherwise be stranded behind a lock that is now free.
        _late, _late_failed = _slots.drain_after_release(_key, _index_one)
        _coalesced += _late
        _failed += _late_failed
        if isinstance(result, dict):
            if _coalesced:
                result["coalesced_paths"] = _coalesced
            if _failed:
                result["coalesced_failures"] = _failed
            if _claim.lock_error:
                result["slot_error"] = _claim.lock_error
        print(_json.dumps(result, indent=2))
        if not result.get("success"):
            sys.exit(1)
    elif args.command == "import-trace":
        from .tools.import_runtime_signal import import_runtime_signal as _import_runtime_signal
        import json as _json

        otel_path = getattr(args, "otel_path", None)
        sql_log_path = getattr(args, "sql_log_path", None)
        stack_log_path = getattr(args, "stack_log_path", None)
        diagnostics_path = getattr(args, "diagnostics_path", None)
        provided = [p for p in (otel_path, sql_log_path, stack_log_path, diagnostics_path) if p]
        if not provided:
            print(
                "jcodemunch-mcp: error: import-trace requires one of --otel / --sql-log / --stack-log / --diagnostics <path>",
                file=sys.stderr,
            )
            sys.exit(2)
        if len(provided) > 1:
            print(
                "jcodemunch-mcp: error: import-trace accepts exactly one of --otel / --sql-log / --stack-log / --diagnostics. "
                "Run the command once per source if you have multiple.",
                file=sys.stderr,
            )
            sys.exit(2)
        if otel_path:
            source = "otel"
            trace_path = otel_path
        elif sql_log_path:
            source = "sql_log"
            trace_path = sql_log_path
        elif stack_log_path:
            source = "stack_log"
            trace_path = stack_log_path
        else:
            source = "diagnostics"
            trace_path = diagnostics_path
        result = _import_runtime_signal(
            source=source,
            path=trace_path,
            repo=args.repo,
            redact_enabled=not args.no_redact,
            storage_path=os.environ.get("CODE_INDEX_PATH"),
            format=getattr(args, "diagnostics_format", None),
        )
        print(_json.dumps(result, indent=2))
        if not result.get("success", True):
            sys.exit(1)
    elif args.command == "import-scip":
        from .tools.import_scip import import_scip as _import_scip
        import json as _json

        result = _import_scip(
            path=args.scip_path,
            repo=args.repo,
            storage_path=os.environ.get("CODE_INDEX_PATH"),
        )
        print(_json.dumps(result, indent=2))
        if not result.get("success", True):
            sys.exit(1)
    else:
        # serve (default)
        # Re-run load_config() after _setup_logging() so config warnings/errors
        # go to the configured log destination (the early call at startup ran before logging was set up)
        config_module.load_config()

        # Version-drift probe: warn if `pip install -U` ran but `init` did not.
        # Stale hook templates can point at older binaries / event names.
        try:
            from .cli.init import read_install_version
            from . import __version__ as _current_version
            _stamped = read_install_version()
            if _stamped and _stamped != _current_version and _current_version != "unknown":
                logger.warning(
                    "jcodemunch-mcp upgraded %s -> %s but `init` has not been "
                    "re-run. Hook templates and config may be stale; run "
                    "`jcodemunch-mcp init --hooks` to refresh (needs no pip; "
                    "`jcodemunch-mcp upgrade` also works on pip installs).",
                    _stamped,
                    _current_version,
                )
        except Exception:
            logger.debug("install-version probe failed", exc_info=True)

        # Clean up orphan indexes whose source_root no longer exists
        try:
            from .storage import IndexStore

            storage_path = os.environ.get("CODE_INDEX_PATH")
            store = IndexStore(base_path=storage_path)
            # ⚠ ORDER IS DELIBERATE: repair starter-pack indexes BEFORE the
            # orphan sweep. Packs ship with the builder's `/tmp/jcm-pack-clones`
            # path in their meta, which the sweep read as a vanished local repo
            # and deleted on every start (#419). The sweep also skips them
            # independently, so a failure here degrades to "not repaired",
            # never to "deleted".
            healed = store.heal_pack_index_paths()
            if healed:
                logger.info("Repaired %d starter-pack index(es)", healed)
            cleaned = store.cleanup_orphan_indexes()
            store.close()
            if cleaned:
                logger.info("Cleaned up %d orphan index(es)", cleaned)
        except Exception:
            logger.debug("Orphan index cleanup failed", exc_info=True)

        config_module.load_all_project_configs()
        from .reindex_state import set_freshness_mode
        # Apply config default if --freshness-mode was not explicitly provided
        if args.freshness_mode is None:
            args.freshness_mode = config_module.get("freshness_mode", "relaxed")
        set_freshness_mode(args.freshness_mode)
        # Resolve transport/host/port with CLI > env > config > default so the
        # config.jsonc keys are honored at serve time (V11). Applies to both the
        # watcher and non-watcher dispatch branches below.
        args.transport, args.host, args.port = _resolve_serve_endpoint(args)
        # L-430: before anything binds, registers or starts a watcher.
        if args.transport in ("sse", "streamable-http"):
            _refuse_unresolved_http_token()
        runtime_identity.set_transport(args.transport)
        watcher_enabled = _get_watcher_enabled(args)
        watcher_from_cli = getattr(args, "watcher", None) is not None

        if watcher_enabled:
            try:
                import watchfiles  # noqa: F401
            except ImportError:
                from .watcher import watchfiles_install_command

                install = watchfiles_install_command()
                if watcher_from_cli:
                    print(
                        "ERROR: --watcher requires watchfiles. "
                        f"Install it with: {install}",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                logger.warning(
                    "watch is enabled in config but the 'watchfiles' "
                    "package is not installed; continuing without the "
                    "file watcher. Install it with: %s",
                    install,
                )
                watcher_enabled = False

        # (#1435) Read the build now, while the RECORD still describes the code
        # this process loaded. Read lazily, an in-place upgrade before the first
        # identity read would make an old process report the new build.
        try:
            from .runtime_identity import get_build as _get_build

            _get_build()
        except Exception:
            logger.debug("build digest: startup read failed", exc_info=True)

        # Presence registry (jcm#375 follow-up): record that this server process
        # exists so `get_session_stats` can report how many jcodemunch servers
        # share this index store. A client that never reaps stdio servers at
        # session end accumulates them silently (25+ were found on one box,
        # holding ~17 GB between them). We cannot reap another program's
        # children; we can stop the sprawl being invisible. Registered here,
        # above both serve branches, so every transport is covered once. Best
        # effort, and never allowed to block startup.
        try:
            from .storage.process_registry import (
                register as _register_process,
                unregister as _unregister_process,
            )
            _register_process(
                args.transport, __version__, os.environ.get("CODE_INDEX_PATH")
            )
            import atexit
            atexit.register(_unregister_process)
        except Exception:
            logger.debug("process registry: register failed", exc_info=True)

        # Transcript root registry (jcm#421): Claude Code writes this session's
        # transcript under CLAUDE_CONFIG_DIR, which the client passes down to us
        # as a spawned child. Recording it here is what lets `receipt` count a
        # profile other than the default one — it scanned a hardcoded
        # ~/.claude/projects and reported 12 of 348 calls on a three-profile
        # box. No-op on the default profile; never allowed to block startup.
        try:
            from .storage.transcript_roots import register_session_root
            register_session_root()
        except Exception:
            logger.debug("transcript root registry: register failed", exc_info=True)

        # Import the native embedding backend here, on the main thread, before
        # any event loop starts. Deferring it to the first embed call runs it
        # inside an asyncio.to_thread worker while the main thread services the
        # transport, which deadlocks on the Windows loader lock and hangs the
        # call forever (jdatamunch-mcp#3, reproduced here). Above both dispatch
        # branches so every transport is covered once; no-op unless a native
        # provider (local_onnx / sentence-transformers) is configured.
        try:
            from .tools.embed_repo import warm_up_embedding_backend
            warm_up_embedding_backend()
        except Exception:
            logger.debug("embedding warm-up failed", exc_info=True)

        # One-time surface offer on the LOG channel. Same placement rationale as
        # the warm-up above: one call above both dispatch branches covers every
        # transport exactly once.
        _announce_surface_offer(args.transport)

        if watcher_enabled:
            # Watcher params: CLI flag > config > default
            cfg_paths = config_module.get("watch_paths", [])
            if args.watcher_path is not None:
                watcher_paths = args.watcher_path
            elif cfg_paths:
                watcher_paths = cfg_paths
            else:
                watcher_paths = [os.getcwd()]

            use_ai = not args.watcher_no_ai_summaries and _default_use_ai_summaries()

            watcher_kwargs = dict(
                paths=watcher_paths,
                debounce_ms=(
                    args.watcher_debounce
                    if args.watcher_debounce is not None
                    else config_module.get("watch_debounce_ms", 2000)
                ),
                use_ai_summaries=use_ai,
                storage_path=os.environ.get("CODE_INDEX_PATH"),
                extra_ignore_patterns=(
                    args.watcher_extra_ignore
                    if args.watcher_extra_ignore is not None
                    else config_module.get("watch_extra_ignore", []) or None
                ),
                follow_symlinks=(
                    args.watcher_follow_symlinks
                    or config_module.get("watch_follow_symlinks", False)
                ),
                idle_timeout_minutes=(
                    args.watcher_idle_timeout
                    if args.watcher_idle_timeout is not None
                    else config_module.get("watch_idle_timeout", None)
                ),
            )

            log_path = (
                getattr(args, "watcher_log", None)
                or config_module.get("watch_log", None)
            )

            try:
                if args.transport == "sse":
                    asyncio.run(_run_server_with_watcher(
                        run_sse_server, (args.host, args.port), watcher_kwargs, log_path,
                    ))
                elif args.transport == "streamable-http":
                    asyncio.run(_run_server_with_watcher(
                        run_streamable_http_server, (args.host, args.port), watcher_kwargs, log_path,
                    ))
                else:
                    asyncio.run(_run_server_with_watcher(
                        run_stdio_server, (), watcher_kwargs, log_path,
                    ))
            except KeyboardInterrupt:
                pass
        else:
            if args.transport == "sse":
                asyncio.run(run_sse_server(args.host, args.port))
            elif args.transport == "streamable-http":
                asyncio.run(run_streamable_http_server(args.host, args.port))
            else:
                asyncio.run(run_stdio_server())


if __name__ == "__main__":
    cli()
