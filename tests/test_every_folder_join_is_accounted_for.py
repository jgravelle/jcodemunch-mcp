"""A folder joined with a name asks another computer when the name is a share.

`path_names.join_local` refuses such a name. This reads `src/` and fails on a
join that does not go through it and is not listed below with the reason it is
safe. A new one: use `join_local`, or add the function here and say who chose
the name. The lists name functions, so a second join in a listed function is
not seen; `test_no_project_text_asks_another_host.py` runs every tool.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "jcodemunch_mcp"

#: reason -> functions. The reason says who chose the name.
ALLOWED: dict[str, tuple[str, ...]] = {
    "The rule itself, or checked against it before the disk is asked.": (
        "key_files.py::_behind_a_link",
        "key_files.py::_is_own_file",
        "parser/context/django.py::_resolve_include_module",
        "parser/context/nuxt.py::_build_auto_import_map",
        "parser/context/nuxt.py::_parse_pages",
        "parser/context/nuxt.py::_parse_server_api",
        "parser/context/nuxt.py::_resolve_src_dir",
        "parser/context/nuxt.py::detect",
        "path_names.py::join_local",
        "refresh_on_read.py::_changes",
        "runtime/_calls_store.py::observed_hashes",
        "security.py::resolve_within",
        "storage/listing_stat.py::stat",
        "storage/text_filter.py::content_stat",
        "tools/index_folder.py::_scan_package_json_forced_paths",
        "tools/index_folder.py::indexable_paths",
        "tools/index_folder.py::resolve_explicit_paths",
        "tools/list_workspaces.py::_expand_glob",
        "watch_scope.py::tree_changed_since",
    ),
    "A path of an index. The store does not serve an index that holds one that leaves its folder (`any_row_leaves`), and does not write one.": (
        "enrichment/lsp_bridge.py::enrich_call_graph_with_lsp",
        "enrichment/lsp_bridge.py::enrich_dispatch_edges",
        "parser/imports.py::go_modules",
        "parser/imports.py::rust_workspace_crates",
        "refresh_on_read.py::_disk_changes",
        "refresh_on_read.py::_live_tree_check",
        "refresh_on_read.py::_moved_over",
        "refresh_on_read.py::_spelled_on_disk",
        "retrieval/freshness.py::_file_mtime",
        "retrieval/freshness.py::stat_chunk",
        "retrieval/subject_state.py::_unreflected_in_index",
        "tools/get_context_bundle.py::get_context_bundle",
        "tools/get_file_outline.py::_get_file_outline_single",
        "tools/get_file_tree.py::get_file_tree",
        "tools/get_repo_outline.py::get_repo_outline",
        "tools/get_symbol.py::_verify_against_git_sha",
        "tools/get_symbol.py::get_symbol_source",
        "tools/index_file.py::ignored_since",
        "tools/index_file.py::left_out",
        "tools/index_file.py::on_disk",
        "tools/index_folder.py::_kept_as_unread",
        "tools/search_ast.py::search_ast",
    ),
    "A path in the project's own Git data. Git follows it itself on every call: SECURITY.md says to index only a project whose Git data you trust.": (
        "retrieval/freshness.py::_head_signature",
        "retrieval/freshness.py::_resolve_git_dir",
        "tools/resolve_repo.py::_git_common_dir_cheap",
        "watcher.py::_git_dirs",
        "watcher.py::_git_head_signature",
    ),
    "A folder this product recorded when the user indexed it.": (
        "refresh_on_read.py::_by_walk",
        "refresh_on_read.py::_reindex",
        "tools/index_file.py::_folder_on_disk",
        "tools/index_file.py::_walk_root_for",
        "tools/index_folder.py::_should_index_file",
        "tools/index_repo.py::_say_folder",
    ),
    "A name the file system gave: a listing, a walk, or a path already under the folder.": (
        "tools/index_dependency.py::_copy_checked",
        "cli/storage_report.py::_walk_bytes",
        "parser/context/_route_utils.py::iter_source_files",
        "parser/context/decorator_routes.py::_find_nestjs_controller",
        "security.py::is_nuget_packages_directory",
        "tools/get_project_intel.py::_discover_intel_files",
        "tools/index_dependency.py::_copy_snapshot",
        "tools/index_folder.py::_directory_prune_reason",
        "tools/index_folder.py::_fast_gitignore_specs_for",
        "tools/index_folder.py::_gitignore_specs_on_path",
        "tools/index_folder.py::_listed_dir_scopes",
        "tools/index_folder.py::_load_all_gitignores",
        "tools/index_folder.py::_record_is_older",
        "tools/index_folder.py::discover_local_files",
        "tools/index_folder.py::get_filtered_files",
        "tools/index_folder.py::is_ignored",
        "watcher.py::_place_under_root",
    ),
    "A name from a fixed list, or a name checked for its characters first.": (
        "embeddings/local_encoder.py::download_model",
        "exe_path.py::_search",
        "exe_path.py::windows_program",
        "parser/context/_route_utils.py::has_dependency",
        "parser/context/express.py::_find_router_file",
        "parser/context/framework_profiles.py::_has_file",
        "parser/context/nextjs.py::_parse_app_router",
        "parser/context/nextjs.py::_parse_middleware",
        "parser/context/nextjs.py::detect",
        "parser/imports.py::_load_tsconfig_aliases",
        "tools/audit_agent_config.py::_discover_files",
        "tools/index_dependency.py::_metadata_in_repo",
        "tools/index_dependency.py::_resolve_npm",
        "tools/index_dependency.py::_resolve_pypi",
        "tools/index_dependency.py::_site_packages_dirs",
        "tools/index_dependency.py::_store_roots",
        "tools/index_dependency.py::index_dependency",
    ),
    "The name stands behind a fixed folder, or lost its leading separators.": (
        "parser/context/laravel.py::_build_inertia_imports",
        "tools/audit_agent_config.py::_check_dead_paths",
    ),
    "Text only: the result names a path and no question is asked about it.": (
        "checkout_boundary.py::dotgit_kind",
        "storage/git_root.py::is_linked_worktree",
    ),
    "The user, the agent or the user's own git gave the path, which may be on a share.": (
        "cli/git_hook.py::_hooks_dir",
        "cli/hooks/grep_answer.py::_translate",
        "cli/hooks/steering.py::_grep_search_root",
        "hook_event.py::_resolve_worktree_path",
        "tools/_git_history.py::history_coverage",
        "tools/get_project_intel.py::_scope_crosses_checkout_boundary",
        "tools/get_project_intel.py::get_project_intel",
    ),
    "This product's own files, under names it makes.": (
        "cli/hooks/steering.py::_separate_copy_marker",
        "cli/init.py::_expand_appdata",
        "cli/install_pack.py::_install_pack",
        "diagnose.py::write_report",
        "groq/explainer.py::_composite_video",
        "groq/explainer.py::generate_explainer",
        "savings_tokenizer.py::_cached_copy",
        "server.py::_run_server_with_watcher",
        "service_installer.py::_launchd_plist_path",
        "service_installer.py::_systemd_unit_path",
        "storage/bm25_stats.py::_relative_imports",
        "storage/bm25_stats.py::semantics_fingerprint",
        "storage/index_file_slots.py::_lock_target",
        "storage/index_file_slots.py::queue",
        "storage/index_file_slots.py::slot_dir",
        "storage/index_store.py::_content_dir",
        "storage/index_store.py::_index_path",
        "storage/index_store.py::_lock_path",
        "storage/index_store.py::_meta_path",
        "storage/index_store.py::_slot",
        "storage/index_store.py::_try_json_fallback",
        "storage/index_store.py::list_repos",
        "storage/process_locks.py::lock_path",
        "storage/process_locks.py::target_lock_path",
        "storage/process_registry.py::register",
        "storage/sqlite_store.py::_content_dir",
        "storage/sqlite_store.py::_db_path",
        "storage/sqlite_store.py::_migrate_from_json_locked",
        "storage/token_tracker.py::_merge_batch",
        "storage/tool_counters.py::_merge_into_file",
        "surface_offer.py::notice_marker_path",
        "tools/analyze_perf.py::_baseline_path",
        "tools/digest.py::_state_path",
        "tools/mermaid_viewer.py::open_diagram",
        "tools/observatory.py::history_path",
        "tools/observatory.py::run_pipeline",
        "tools/observatory_render.py::render_index_page",
        "tools/observatory_render.py::render_repo_page",
        "tools/package_registry.py::_get_newest_index_mtime",
        "tools/refresh.py::_state_path",
        "tools/resolve_repo.py::_read_repo_metadata",
        "tools/session_state.py::_live_journal_path",
        "watcher.py::watch_folders",
    ),
    "A division of two numbers.": (
        "bounded_regex.py::hits",
        "cli/delivery.py::_render_human",
        "cli/delivery.py::main",
        "cli/receipt.py::render_text",
        "embeddings/local_encoder.py::_mean_pool",
        "embeddings/local_encoder.py::encode_batch",
        "groq/explainer.py::_render_tts",
        "progress.py::update",
        "redact.py::_shannon_entropy",
        "retrieval/embed_drift.py::_cosine",
        "retrieval/entropy_prune.py::_token_entropy",
        "retrieval/regret.py::_detect_inflation",
        "retrieval/signal_fusion.py::fuse",
        "runtime_identity.py::_linux_process_start",
        "savings_tokenizer.py::credit",
        "storage/process_locks.py::_process_create_time",
        "storage/token_tracker.py::_build_stats_locked",
        "storage/token_tracker.py::_revalidated_block",
        "storage/token_tracker.py::_yield_locked",
        "storage/token_tracker.py::cache_stats",
        "storage/token_tracker.py::latency_bucket",
        "storage/token_tracker.py::record_turn_estimate",
        "summarizer/batch_summarize.py::_warn_if_degraded",
        "tools/analyze_perf.py::_ledger_summary",
        "tools/analyze_perf.py::_rank_by_total",
        "tools/audit_agent_config.py::_best_subtree",
        "tools/find_similar_symbols.py::_byte_ratio",
        "tools/find_similar_symbols.py::_cosine",
        "tools/get_coupling_metrics.py::get_coupling_metrics",
        "tools/get_dead_code_v2.py::_informative_signals",
        "tools/get_dead_code_v2.py::_signal_diagnostics",
        "tools/get_delivery_metrics.py::get_delivery_metrics",
        "tools/get_ranked_context.py::get_ranked_context",
        "tools/get_repo_health.py::_count_unstable_modules",
        "tools/get_repo_health.py::get_repo_health",
        "tools/get_symbol_importance.py::get_symbol_importance",
        "tools/get_tectonic_map.py::_analyze_plates",
        "tools/get_tectonic_map.py::_behavioral_edges",
        "tools/get_tectonic_map.py::_structural_edges",
        "tools/get_tectonic_map.py::_temporal_edges",
        "tools/get_watch_status.py::_repo_completeness",
        "tools/health_radar.py::_score_coupling",
        "tools/pagerank.py::compute_pagerank",
        "tools/search_symbols.py::_search_symbols_semantic",
        "tools/turn_budget.py::percent_used",
        "tools/turn_budget.py::record_output",
    ),
}


def _is_constant(node) -> bool:
    name = getattr(node, "id", getattr(node, "attr", ""))
    return isinstance(node, ast.Constant) or name.lstrip("_").isupper()


def _is_number(node) -> bool:
    """Certainly a number, so the division is one: `len(x)`, `2 * y`, `a + b`."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float))
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, (ast.Mult, ast.Sub, ast.Pow)) or (
            _is_number(node.left) or _is_number(node.right)
        )
    called = ast.unparse(node.func) if isinstance(node, ast.Call) else ""
    return called in ("len", "sum", "max", "min", "float") or called.startswith("math.")


def unrouted_joins(tree: ast.AST) -> set[str]:
    """The functions that join a folder with a name that is not a constant."""
    found = set()

    def walk(node, function):
        for child in ast.iter_child_nodes(node):
            names = []
            if isinstance(child, ast.BinOp) and isinstance(child.op, ast.Div):
                if not (_is_number(child.left) or _is_number(child.right)):
                    names = [child.right]
            elif isinstance(child, ast.Call):
                called = ast.unparse(child.func)
                if called in ("os.path.join", "ntpath.join", "Path", "PurePath"):
                    names = child.args[1:]
                elif called.endswith(".joinpath"):
                    names = child.args
            if any(not _is_constant(name) for name in names):
                found.add(function)
            inner = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            walk(child, child.name if inner else function)

    walk(tree, "<module>")
    return found


def _all() -> set[str]:
    return {
        f"{file.relative_to(SRC).as_posix()}::{function}"
        for file in SRC.rglob("*.py")
        for function in unrouted_joins(ast.parse(file.read_text(encoding="utf-8")))
    }


def test_every_join_goes_through_the_rule_or_says_why_not():
    listed = [name for names in ALLOWED.values() for name in names]
    assert len(listed) == len(set(listed)), "listed twice"
    found = _all()
    assert not found - set(listed), (
        "join a name from a project or an index with path_names.join_local: "
        f"{sorted(found - set(listed))}"
    )
    assert not set(listed) - found, f"gone: {sorted(set(listed) - found)}"


def test_the_scan_sees_each_spelling():
    for line, seen in {
        "root / name": True,
        "Path(root) / folder / name": True,
        "os.path.join(root, name)": True,
        "os.path.join(root, *parts)": True,
        "Path(root, name)": True,
        "root.joinpath(name)": True,
        "root / f'{name}.js'": True,
        "root / 'package.json'": False,
        "root / CONFIG_NAME": False,
        "join_local(root, name)": False,
        "total / len(rows)": False,
        "(a - b) / c": False,
    }.items():
        assert bool(unrouted_joins(ast.parse(f"def f():\n    {line}"))) is seen, line
