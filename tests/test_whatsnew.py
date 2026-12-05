"""Tests for the whatsnew CLI helper (v1.84.0)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jcodemunch_mcp.cli.whatsnew import (
    parse_changelog,
    render_readme_block,
    update_readme,
    write_whatsnew_json,
)


_SAMPLE_CHANGELOG = """\
# Changelog

All notable changes to jcodemunch-mcp are documented here.

## [1.84.0] — 2026-05-09 — One-click install badges + auto-recency block

Top-of-fold UX wins. Three additive surfaces, zero behaviour change.

### Added
- One-click install badges.

## [1.83.2] — 2026-05-08 — Docs: Codex CLI install workaround

### Changed
- README — Codex CLI config block rewritten.

## [1.83.1] — 2026-05-08 — Reference-tool response shapes

### Added
- find_references matches now carry line.

## [1.83.0] — 2026-05-08 — get_file_outline no longer drops nested symbols

### Fixed
- get_file_outline silently dropped every nested symbol.
"""


class TestParseChangelog:
    def test_returns_top_n_entries(self, tmp_path: Path):
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_text(_SAMPLE_CHANGELOG, encoding="utf-8")
        entries = parse_changelog(changelog, max_entries=3)

        assert len(entries) == 3
        assert entries[0]["version"] == "1.84.0"
        assert entries[0]["date"] == "2026-05-09"
        assert "install badges" in entries[0]["title"].lower()
        assert entries[1]["version"] == "1.83.2"
        assert entries[2]["version"] == "1.83.1"

    def test_summary_captures_first_paragraph(self, tmp_path: Path):
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_text(_SAMPLE_CHANGELOG, encoding="utf-8")
        entries = parse_changelog(changelog, max_entries=1)

        assert "Top-of-fold UX wins" in entries[0]["summary"]

    def test_returns_empty_when_changelog_missing(self, tmp_path: Path):
        assert parse_changelog(tmp_path / "missing.md") == []


class TestRenderReadmeBlock:
    def test_renders_markdown_list_with_links(self):
        entries = [
            {"version": "1.84.0", "date": "2026-05-09", "title": "thing one", "summary": ""},
            {"version": "1.83.2", "date": "2026-05-08", "title": "thing two", "summary": ""},
        ]
        block = render_readme_block(entries, "jgravelle/jcodemunch-mcp")

        assert "What's new" in block
        assert "v1.84.0" in block
        assert "releases/tag/v1.84.0" in block
        assert "thing one" in block

    def test_empty_entries_returns_empty(self):
        assert render_readme_block([], "j/repo") == ""


class TestUpdateReadme:
    def test_replaces_content_between_markers(self, tmp_path: Path):
        readme = tmp_path / "README.md"
        readme.write_text(
            "head\n<!-- WHATSNEW:START -->\nold content\n<!-- WHATSNEW:END -->\ntail\n",
            encoding="utf-8",
        )
        changed = update_readme(readme, "new content")

        assert changed is True
        text = readme.read_text(encoding="utf-8")
        assert "old content" not in text
        assert "new content" in text
        assert text.startswith("head\n")
        assert text.rstrip().endswith("tail")

    def test_no_change_when_markers_missing(self, tmp_path: Path):
        readme = tmp_path / "README.md"
        readme.write_text("no markers here\n", encoding="utf-8")
        assert update_readme(readme, "anything") is False

    def test_idempotent_when_block_already_current(self, tmp_path: Path):
        readme = tmp_path / "README.md"
        readme.write_text(
            "<!-- WHATSNEW:START -->\nthe content\n<!-- WHATSNEW:END -->\n",
            encoding="utf-8",
        )
        update_readme(readme, "the content")
        # Second call with identical content should be a no-op
        assert update_readme(readme, "the content") is False


class TestWriteWhatsnewJson:
    def test_writes_valid_json_payload(self, tmp_path: Path):
        out = tmp_path / "whatsnew.json"
        entries = [
            {"version": "1.84.0", "date": "2026-05-09", "title": "x", "summary": "y"},
        ]
        write_whatsnew_json(out, entries, current_version="1.84.0")

        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["current"] == "1.84.0"
        assert payload["entries"] == entries


class TestReadmeOnly:
    """`--readme-only` renders the README block from whatsnew.json and leaves the JSON alone.

    whatsnew.json is curated per release and carries every entry since 1.108.378;
    the default mode rewrites it from CHANGELOG.md with three generated entries.
    So release step 6 could not run the default mode, and the README block
    stopped at v1.108.400 while main moved on (2026-12-05).
    """

    def _tree(self, tmp_path: Path, n: int = 5) -> dict:
        payload = {
            "current": "1.0.5",
            "entries": [
                {"version": f"1.0.{i}", "date": f"2026-01-0{i}", "title": f"title {i}", "summary": "s"}
                for i in range(n, 0, -1)
            ],
        }
        (tmp_path / "whatsnew.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        (tmp_path / "README.md").write_text(
            "head\n<!-- WHATSNEW:START -->\nstale\n<!-- WHATSNEW:END -->\ntail\n", encoding="utf-8"
        )
        return payload

    def test_renders_the_newest_json_entries(self, tmp_path: Path):
        from jcodemunch_mcp.cli.whatsnew import main

        self._tree(tmp_path)
        assert main(["--repo-root", str(tmp_path), "--readme-only"]) == 0
        text = (tmp_path / "README.md").read_text(encoding="utf-8")
        assert "stale" not in text
        assert [m for m in __import__("re").findall(r"\*\*\[v([\d.]+)\]", text)] == ["1.0.5", "1.0.4", "1.0.3"]

    def test_leaves_whatsnew_json_byte_identical(self, tmp_path: Path):
        from jcodemunch_mcp.cli.whatsnew import main

        self._tree(tmp_path)
        before = (tmp_path / "whatsnew.json").read_bytes()
        main(["--repo-root", str(tmp_path), "--readme-only"])
        assert (tmp_path / "whatsnew.json").read_bytes() == before

    def test_needs_no_changelog(self, tmp_path: Path):
        from jcodemunch_mcp.cli.whatsnew import main

        self._tree(tmp_path)
        assert not (tmp_path / "CHANGELOG.md").exists()
        assert main(["--repo-root", str(tmp_path), "--readme-only"]) == 0

    def test_refuses_when_the_markers_are_missing(self, tmp_path: Path):
        from jcodemunch_mcp.cli.whatsnew import main

        self._tree(tmp_path)
        (tmp_path / "README.md").write_text("no markers\n", encoding="utf-8")
        assert main(["--repo-root", str(tmp_path), "--readme-only"]) == 1

    def test_the_documented_command_forwards_the_flag(self, tmp_path: Path):
        """`jcodemunch-mcp whatsnew --readme-only` goes through `server.main`.

        The tests above call `cli.whatsnew.main` directly, so a dispatcher that
        dropped the flag would run the default mode (which rewrites whatsnew.json)
        and they would stay green.
        """
        from jcodemunch_mcp import server

        self._tree(tmp_path)
        before = (tmp_path / "whatsnew.json").read_bytes()
        with pytest.raises(SystemExit) as exit_info:
            server.main(["whatsnew", "--repo-root", str(tmp_path), "--readme-only"])
        assert exit_info.value.code == 0
        assert (tmp_path / "whatsnew.json").read_bytes() == before
        text = (tmp_path / "README.md").read_text(encoding="utf-8")
        assert "stale" not in text
        assert "**[v1.0.5]" in text
