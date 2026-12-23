"""Tests for register_edit (Feature 4)."""

import pytest
from pathlib import Path


class TestRegisterEdit:
    """Tests for register_edit function."""

    def test_clears_bm25_cache(self, tmp_path: Path):
        """After register_edit, BM25 cache is cleared."""
        from jcodemunch_mcp.tools.search_symbols import search_symbols, _result_cache_get, _result_cache_put, _result_cache_lock, _result_cache
        from tests.conftest_helpers import create_mini_index, get_index
        repo, storage_path = create_mini_index(tmp_path)

        # Do a search to populate BM25 cache
        result = search_symbols(repo=repo, query="my_func", storage_path=storage_path)
        assert result["result_count"] >= 1

        # Get the index and verify BM25 cache exists
        index = get_index(repo, storage_path)
        assert len(index._bm25_cache) > 0

        # Register edit
        from jcodemunch_mcp.tools.register_edit import register_edit
        edit_result = register_edit(
            repo=repo,
            file_paths=["test_module.py"],
            storage_path=storage_path,
        )

        # BM25 cache should be cleared
        assert edit_result["bm25_cache_cleared"] is True

    def test_records_in_journal(self, tmp_path: Path):
        """Register edit records in session journal."""
        from jcodemunch_mcp.tools.session_journal import SessionJournal
        from jcodemunch_mcp.tools.register_edit import register_edit
        from tests.conftest_helpers import create_mini_index

        # Create fresh journal for test
        journal = SessionJournal()
        journal._edits.clear()

        repo, storage_path = create_mini_index(tmp_path)

        # Register edit with journal
        register_edit(
            repo=repo,
            file_paths=["test_module.py"],
            storage_path=storage_path,
            _journal=journal,  # inject for testing
        )

        ctx = journal.get_context()
        assert len(ctx["files_edited"]) == 1
        assert ctx["files_edited"][0]["file"] == "test_module.py"

    def test_invalidates_search_result_cache(self, tmp_path: Path):
        """After register_edit, search result cache is invalidated for repo."""
        from jcodemunch_mcp.tools.search_symbols import search_symbols, _result_cache, _result_cache_lock
        from jcodemunch_mcp.tools.register_edit import register_edit
        from tests.conftest_helpers import create_mini_index

        repo, storage_path = create_mini_index(tmp_path)

        # Do a search to populate cache
        search_symbols(repo=repo, query="my_func", storage_path=storage_path)

        # Verify cache has entries
        with _result_cache_lock:
            cache_count_before = len(_result_cache)

        # Register edit
        register_edit(
            repo=repo,
            file_paths=["test_module.py"],
            storage_path=storage_path,
        )

        # Cache should be invalidated for this repo
        with _result_cache_lock:
            # Check that entries for this repo are gone
            remaining_for_repo = sum(1 for k in _result_cache if k[0] == repo)
        assert remaining_for_repo == 0

    def test_nonexistent_repo_returns_error(self):
        """Nonexistent repo returns error dict."""
        from jcodemunch_mcp.tools.register_edit import register_edit
        result = register_edit(
            repo="nonexistent/repo",
            file_paths=["test.py"],
            storage_path=None,
        )
        assert "error" in result

    def test_nonexistent_file_no_crash(self, tmp_path: Path):
        """File not in index doesn't crash, invalidated_symbols == 0."""
        from jcodemunch_mcp.tools.register_edit import register_edit
        from tests.conftest_helpers import create_mini_index

        repo, storage_path = create_mini_index(tmp_path)

        result = register_edit(
            repo=repo,
            file_paths=["nonexistent_file.py"],
            storage_path=storage_path,
        )

        # Should succeed but with 0 invalidated symbols
        assert "error" not in result
        assert result["invalidated_symbols"] == 0

    def test_returns_meta_with_timing(self, tmp_path: Path):
        """Result includes _meta with timing_ms."""
        from jcodemunch_mcp.tools.register_edit import register_edit
        from tests.conftest_helpers import create_mini_index

        repo, storage_path = create_mini_index(tmp_path)

        result = register_edit(
            repo=repo,
            file_paths=["test_module.py"],
            storage_path=storage_path,
        )

        assert "_meta" in result
        assert "timing_ms" in result["_meta"]

    def test_reports_a_failed_reindex(self, tmp_path: Path):
        """A reindex that fails is named in the result, not only in a log (#1794)."""
        from jcodemunch_mcp.tools.register_edit import register_edit
        from tests.conftest_helpers import create_mini_index
        repo, storage_path = create_mini_index(tmp_path)

        missing = str(tmp_path / "gone.py")
        result = register_edit(
            repo=repo, file_paths=[missing], reindex=True, storage_path=storage_path
        )
        assert [f["file"] for f in result["reindex_failed"]] == [missing]
        assert result["reindex_failed_total"] == 1
        assert result["reindex_failed_truncated"] is False

    def test_a_reindex_that_raises_is_reported(self, tmp_path: Path, monkeypatch):
        """The lock timeout of #1794 arrives as an exception from index_file."""
        from jcodemunch_mcp.tools import index_file as index_file_mod
        from jcodemunch_mcp.tools.register_edit import register_edit
        from tests.conftest_helpers import create_mini_index
        repo, storage_path = create_mini_index(tmp_path)

        def raises(**_kwargs):
            raise RuntimeError("Could not acquire index-write lock")

        monkeypatch.setattr(index_file_mod, "index_file", raises)
        target = str(tmp_path / "test_module.py")
        result = register_edit(
            repo=repo, file_paths=[target], reindex=True, storage_path=storage_path
        )
        assert result["reindex_failed"] == [
            {"file": target, "error": "Could not acquire index-write lock"}
        ]

    def test_a_successful_reindex_adds_no_field(self, tmp_path: Path):
        from jcodemunch_mcp.tools.register_edit import register_edit
        from tests.conftest_helpers import create_mini_index
        repo, storage_path = create_mini_index(tmp_path)

        result = register_edit(
            repo=repo,
            file_paths=[str(tmp_path / "test_module.py")],
            reindex=True,
            storage_path=storage_path,
        )
        assert "reindex_failed" not in result
        assert "reindex_failed_total" not in result
        assert "reindex_failed_truncated" not in result

    def test_a_long_error_is_cut(self, tmp_path: Path, monkeypatch):
        from jcodemunch_mcp.tools import index_file as index_file_mod
        from jcodemunch_mcp.tools import register_edit as register_edit_mod
        from tests.conftest_helpers import create_mini_index
        repo, storage_path = create_mini_index(tmp_path)

        def raises(**_kwargs):
            raise RuntimeError("x" * 5000)

        monkeypatch.setattr(index_file_mod, "index_file", raises)
        result = register_edit_mod.register_edit(
            repo=repo, file_paths=[str(tmp_path / "test_module.py")], reindex=True,
            storage_path=storage_path,
        )
        (entry,) = result["reindex_failed"]
        assert len(entry["error"]) == register_edit_mod.REINDEX_ERROR_MAX_CHARS
        assert entry["error"].endswith("...")

    def test_a_refused_file_is_listed_without_a_warning(self, tmp_path: Path, caplog):
        """A file the index never takes is named with its reason, logged below WARNING."""
        import logging

        from jcodemunch_mcp.tools.register_edit import register_edit
        from tests.conftest_helpers import create_mini_index
        repo, storage_path = create_mini_index(tmp_path)

        notes = tmp_path / "notes.unknownext"
        notes.write_text("text\n", encoding="utf-8")
        with caplog.at_level(logging.DEBUG, logger="jcodemunch_mcp.tools.register_edit"):
            result = register_edit(
                repo=repo, file_paths=[str(notes)], reindex=True, storage_path=storage_path
            )
        (entry,) = result["reindex_failed"]
        assert entry["file"] == str(notes)
        assert entry["skipped"]
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_the_failure_list_is_capped(self, tmp_path: Path):
        from jcodemunch_mcp.tools import register_edit as register_edit_mod
        from tests.conftest_helpers import create_mini_index
        repo, storage_path = create_mini_index(tmp_path)

        cap = register_edit_mod.REINDEX_FAILED_CAP
        missing = [str(tmp_path / f"gone{i}.py") for i in range(cap + 3)]
        result = register_edit_mod.register_edit(
            repo=repo, file_paths=missing, reindex=True, storage_path=storage_path
        )
        assert len(result["reindex_failed"]) == cap
        assert result["reindex_failed_total"] == cap + 3
        assert result["reindex_failed_truncated"] is True