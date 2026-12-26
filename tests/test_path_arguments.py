"""A path may be written in any usual form, and a path the index does not hold is an error (#1807).

`./pkg/gen.py`, `pkg/x/../gen.py`, `pkg\\gen.py` and the full path missed the
indexed `pkg/gen.py`. Two tools hid it: `get_file_outline` answered an empty
list, `find_importers` answered 0 importers for a file that is imported.

The mapping is one step in the dispatcher, so these tests ask the server, and
they read the parameters from the published schemas: a tool added later is
covered, or named here, or fails.
"""

from __future__ import annotations

import json
import os

import pytest

from jcodemunch_mcp import path_arguments, server
from jcodemunch_mcp.tools.index_folder import index_folder

#: Path parameters the step leaves alone, with the reason.
NOT_MAPPED = {
    ("index_folder", "path"): "a folder on disk",
    ("index_folder", "paths"): "files and folders on disk",
    ("index_file", "path"): "a file on disk",
    ("import_runtime_signal", "path"): "a trace file on disk",
    ("resolve_repo", "path"): "a place on disk",
    ("audit_agent_config", "project_path"): "a folder on disk",
    ("suggest_corrections", "project_path"): "a folder on disk",
    ("register_edit", "file_paths"): "files on disk; the tool finds the indexed form itself",
    ("get_project_intel", "scope_path"): "a folder on disk, which may hold no indexed file; checked by the tool",
}


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    base = tmp_path_factory.mktemp("paths")
    root = base / "p"
    (root / "pkg" / "sub").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "sub" / "other.py").write_text("def other():\n    return 2\n", encoding="utf-8")
    (root / "pkg" / "gen.py").write_text(
        "import functools\n\n\n@functools.cache\ndef send():\n    return 1\n", encoding="utf-8"
    )
    (root / "main.py").write_text("from pkg.gen import send\n\nsend()\n", encoding="utf-8")
    store = str(base / "s")
    done = index_folder(str(root), use_ai_summaries=False, storage_path=store)
    assert done["success"], done
    return done["repo"], store, root


@pytest.fixture
def ask(project, monkeypatch):
    import asyncio

    repo, store, _root = project
    monkeypatch.setenv("CODE_INDEX_PATH", store)

    def call(tool, **arguments):
        done = asyncio.run(server.call_tool(tool, {"repo": repo, "format": "json", **arguments}))
        return json.loads((done if isinstance(done, list) else done.content)[0].text)

    return call


def _path_parameters():
    """(tool, parameter) for every published parameter that names a file or a folder."""
    import asyncio

    looks = ("path", "file", "scope", "folder", "dir", "target", "module")
    not_a_path = ("max_", "pattern", "per_file", "profile", "direction", "_repo", "target_type", "target_language")
    found = set()
    for tool, schema in asyncio.run(server._ensure_tool_schemas()).items():
        for name, shape in schema.get("properties", {}).items():
            kinds = {shape.get("type")} | {s.get("type") for s in shape.get("anyOf", [])}
            if kinds & {"string", "array"} and any(w in name for w in looks) and not any(w in name for w in not_a_path):
                found.add((tool, name))
    return found


FILE_TOOLS = [
    ("get_file_content", "file_path"),
    ("get_file_outline", "file_path"),
    ("find_importers", "file_path"),
    ("get_file_risk", "file_path"),
    ("get_extraction_candidates", "file_path"),
    ("get_runtime_coverage", "file_path"),
    ("get_coupling_metrics", "module_path"),
    ("get_dependency_graph", "file"),
]
LIST_TOOLS = [("get_file_outline", "file_paths"), ("find_importers", "file_paths")]
FOLDER_TOOLS = [
    ("get_file_tree", "path_prefix"),
    ("get_decorator_census", "scope_path"),
    ("get_symbol_importance", "scope"),
    ("get_repo_map", "scope"),
    ("find_similar_symbols", "scope"),
    ("get_ranked_context", "scope"),
]


def test_every_published_path_parameter_is_accounted_for():
    mapped = path_arguments.FILES | path_arguments.FOLDERS | path_arguments.NEW_FILES
    published = _path_parameters()
    assert len(published) > 20
    unknown = {(t, p) for t, p in published if p not in mapped or t in path_arguments.ON_DISK}
    assert unknown == {(t, p) for t, p in NOT_MAPPED if (t, p) in published}
    # And each mapped one is asked below, or takes something else as well.
    asked = {*FILE_TOOLS, *LIST_TOOLS, *FOLDER_TOOLS}
    assert published - unknown - asked == {
        ("get_churn_rate", "target"),
        ("plan_refactoring", "new_file"),
        ("get_parity_map", "source_path"),
        ("get_parity_map", "target_path"),
    }


def _spellings(root):
    forms = ["./pkg/gen.py", "pkg/sub/../gen.py", "pkg\\gen.py", "pkg//gen.py", str(root / "pkg" / "gen.py")]
    if os.name == "nt":
        forms.append(str(root / "pkg" / "gen.py").upper().replace("PKG\\GEN.PY", "pkg/gen.py"))
    return forms


def _plain(answer):
    """The answer without what differs from call to call."""
    if isinstance(answer, dict):
        return {k: _plain(v) for k, v in answer.items() if k not in ("_meta", "license_notice", "index_refresh")}
    return [_plain(v) for v in answer] if isinstance(answer, list) else answer


@pytest.mark.parametrize("tool, name", FILE_TOOLS)
def test_every_spelling_of_a_file_gives_the_same_answer(project, ask, tool, name):
    expected = _plain(ask(tool, **{name: "pkg/gen.py"}))
    assert "error" not in expected, expected
    for form in _spellings(project[2]):
        assert _plain(ask(tool, **{name: form})) == expected, form


@pytest.mark.parametrize("tool, name", LIST_TOOLS)
def test_every_spelling_in_a_list_gives_the_same_answer(project, ask, tool, name):
    forms = _spellings(project[2])
    expected = _plain(ask(tool, **{name: ["pkg/gen.py"]}))["results"]
    assert _plain(ask(tool, **{name: forms}))["results"] == expected * len(forms)


@pytest.mark.parametrize("tool, name", FILE_TOOLS)
@pytest.mark.parametrize("path", ["nope.py", "../pkg/gen.py", "pkg/../../p/pkg/gen.py", "//server/share/pkg/gen.py"])
def test_a_file_the_index_does_not_hold_is_an_error(ask, tool, name, path):
    got = ask(tool, **{name: path})
    assert path in got.get("error", "").replace("\\\\", "\\"), got
    assert not {"symbols", "importers", "importer_count", "total_symbols"} & got.keys()


@pytest.mark.parametrize("tool, name", LIST_TOOLS)
def test_a_missing_file_in_a_list_is_an_error_beside_the_others(ask, tool, name):
    missing, there = ask(tool, **{name: ["nope.py", "./pkg/gen.py"]})["results"]
    assert "nope.py" in missing["error"] and not {"symbols", "importers", "importer_count"} & missing.keys()
    assert "error" not in there and (there.get("symbols") or there.get("importers"))


@pytest.mark.parametrize("tool, name", FOLDER_TOOLS)
def test_a_folder_in_any_spelling_and_a_folder_that_is_not_there(project, ask, tool, name):
    more = {"query": "send"} if tool == "get_ranked_context" else {}
    expected = _plain(ask(tool, **more, **{name: "pkg"}))
    assert "path_not_found" not in expected, expected
    for form in ("./pkg", "pkg\\", "main/../pkg", str(project[2] / "pkg")):
        got = _plain(ask(tool, **more, **{name: form}))
        assert "path_not_found" not in got, form
        if tool != "get_ranked_context":  # it echoes the scope as written for a form it reads itself
            assert got == expected, form
    got = ask(tool, **more, **{name: "nope"})
    assert "'nope'" in got["path_not_found"], got


def test_the_project_folder_itself_is_the_whole_project(project, ask):
    everything = _plain(ask("get_file_tree"))
    for form in (".", "./", str(project[2])):
        assert _plain(ask("get_file_tree", path_prefix=form)) == everything, form


def test_a_glob_scope_is_left_as_it_is(ask):
    assert "path_not_found" not in ask("get_repo_map", scope="pkg/*.py")
    assert "path_not_found" not in ask("get_repo_map", scope="**/gen.py")
    assert "path_not_found" in ask("get_repo_map", scope="nope/*.py")


class _Index:
    """An index as Linux can hold it: a backslash inside a file's own name."""

    source_files = ["a\\b.py", "a/b.py", "dir\\x/c.py", "dir/x/d.py"]
    source_root = "/home/me/p"
    coverage = {"withheld_files": {"big/data.py": {"size": 9, "limit": 1}}}

    def has_source_file(self, path):
        return path in self.source_files


@pytest.mark.parametrize(
    "key, path, expected",
    [
        ("file_path", "a\\b.py", "a\\b.py"),
        ("file_path", "./a/b.py", "a/b.py"),
        ("file_path", "./nope.py", "./nope.py"),
        ("file_path", "/home/me/p/a/b.py", "a/b.py"),
        ("file_path", "/home/me/p2/a/b.py", "/home/me/p2/a/b.py"),
        ("file_path", "/home/me/p/../q/a/b.py", "/home/me/p/../q/a/b.py"),
        ("file_path", "/home/me/p", "/home/me/p"),
        ("file_path", "", ""),
        ("path_prefix", "dir\\x", "dir\\x"),
        ("path_prefix", "./dir/x", "dir/x"),
        ("path_prefix", "./nope", "./nope"),
        ("new_file", "./new/e.py", "new/e.py"),
        ("new_file", "new\\e.py", "new/e.py"),
        ("new_file", "../e.py", "../e.py"),
        ("target", "a/b.py::f#function", "a/b.py::f#function"),
    ],
)
def test_what_the_caller_wrote_wins_when_the_index_holds_it(key, path, expected):
    given = {"repo": "r", key: path}
    assert path_arguments.respell("t", given, lambda _repo: _Index())[key] == expected
    assert given == {"repo": "r", key: path}, "the caller's own arguments are not changed"


def test_a_file_left_out_for_its_size_is_found_by_its_other_spellings():
    from jcodemunch_mcp.retrieval.verdict import WITHHELD_FILES_KEY

    assert WITHHELD_FILES_KEY in _Index.coverage
    got = path_arguments.respell("t", {"repo": "r", "file_path": ".\\big\\data.py"}, lambda _repo: _Index())
    assert got["file_path"] == "big/data.py"


def test_an_ordinary_path_loads_no_index():
    def loaded(_repo):
        raise AssertionError("an index was loaded")

    given = {"repo": "r", "file_paths": ["pkg/gen.py", "a b/c-d.ts"], "path_prefix": "pkg", "scope": "src/**/*.py"}
    assert path_arguments.respell("t", given, loaded) is given


def test_the_parity_map_reads_each_path_in_its_own_project():
    asked = []

    def index_of(repo):
        asked.append(repo)
        return _Index()

    given = {"source_repo": "one", "target_repo": "two", "source_path": "./a", "target_path": "./dir/x"}
    got = path_arguments.respell("get_parity_map", given, index_of)
    assert (got["source_path"], got["target_path"]) == ("a", "dir/x") and sorted(asked) == ["one", "two"]


def test_an_edit_named_by_its_full_path_refreshes_the_files_symbols(project, ask):
    plain = ask("register_edit", file_paths=["pkg/gen.py"])["invalidated_symbols"]
    assert plain > 0
    assert ask("register_edit", file_paths=[str(project[2] / "pkg" / "gen.py")])["invalidated_symbols"] == plain


def test_a_churn_target_and_a_destination_are_mapped_too(project, ask):
    assert ask("get_churn_rate", target="./pkg/gen.py") == ask("get_churn_rate", target="pkg/gen.py")
    move = {"symbol": "pkg/gen.py::send#function", "refactor_type": "move"}
    expected = _plain(ask("plan_refactoring", new_file="pkg/new.py", **move))
    assert "error" not in expected, expected
    assert _plain(ask("plan_refactoring", new_file=".\\pkg\\new.py", **move)) == expected


@pytest.mark.parametrize("tool, name", [*FOLDER_TOOLS, *FILE_TOOLS, *LIST_TOOLS])
def test_the_compact_form_keeps_the_message(ask, tool, name):
    from jcodemunch_mcp.encoding import encode_response
    from jcodemunch_mcp.encoding.decoder import decode

    more = {"query": "send"} if tool == "get_ranked_context" else {}
    got = ask(tool, **more, **{name: ["nope.py", "pkg/gen.py"] if name == "file_paths" else "nope.py"})
    text, _meta = encode_response(tool, got, "compact")
    back = json.dumps(decode(text) if isinstance(text, str) else text)
    for said in ("path_not_found", "error"):
        if f'"{said}"' in json.dumps(got):
            assert "nope.py" in back and said in back, back[:500]
