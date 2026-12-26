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
import re
import subprocess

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
    ("find_dead_code", "entry_point_patterns"): "globs; the answer names each one that matched no file",
    ("get_dead_code_v2", "entry_point_patterns"): "globs; the answer names each one that matched no file",
    ("get_layer_violations", "rules"): "paths inside rule objects (LEDGER L-503)",
    ("winnow_symbols", "criteria"): "a file pattern inside a criterion (LEDGER L-503)",
    ("finalize_handoff", "evidence_refs"): "what the session's own answers gave, compared with those",
    ("get_context_bundle", "symbol_ids"): "symbol ids",
    ("get_endpoint_impact", "handler_symbol_id"): "a symbol id",
    ("import_runtime_signal", "repo"): "a project",
    ("audit_agent_config", "repo"): "a project",
}


def _commit(root):
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "one"]):
        done = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            cwd=root, capture_output=True, text=True, timeout=60,
        )
        assert done.returncode == 0, done.stderr


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    base = tmp_path_factory.mktemp("paths")
    root = base / "p"
    (root / "pkg" / "sub").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "sub" / "other.py").write_text("def other():\n    return 2\n", encoding="utf-8")
    (root / "pkg" / "gen.py").write_text(
        "import functools\n\n\n@functools.cache\ndef send():\n    return len('a')\n", encoding="utf-8"
    )
    (root / "main.py").write_text("from pkg.gen import send\n\nsend()\n", encoding="utf-8")
    # A name that starts the same way, and a name that starts with the `.` that means "here".
    (root / "pkg2").mkdir()
    (root / "pkg2" / "two.py").write_text("def make_two():\n    return 2\n", encoding="utf-8")
    # The same file name at the top and in a folder, and a folder with a glob's letters.
    (root / "gen.py").write_text("def top():\n    return 4\n", encoding="utf-8")
    (root / "app" / "[id]").mkdir(parents=True)
    (root / "app" / "[id]" / "page.py").write_text("def page():\n    return 5\n", encoding="utf-8")
    (root / "empty").mkdir()
    (root / "empty" / "blank.py").write_text("# nothing here\n", encoding="utf-8")
    (root / ".tool").mkdir()
    (root / ".tool" / "hook.py").write_text("def hook():\n    return 3\n", encoding="utf-8")
    _commit(root)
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
    """(tool, parameter) for every published parameter whose name or description speaks of a file or a folder."""
    import asyncio

    looks = ("path", "file", "scope", "folder", "dir", "target", "module")
    not_a_path = ("profile", "direction", "_repo", "target_type", "target_language")
    speaks = re.compile(r"\b(paths?|files?|folders?|(sub)?director)")
    found = set()
    for tool, schema in asyncio.run(server._ensure_tool_schemas()).items():
        for name, shape in schema.get("properties", {}).items():
            kinds = {shape.get("type")} | {s.get("type") for s in shape.get("anyOf", [])}
            if not kinds & {"string", "array"} or "enum" in shape or any(w in name for w in not_a_path):
                continue
            if any(w in name for w in looks) or speaks.search(shape.get("description", "").lower()):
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
PATTERN_TOOLS = {
    "search_symbols": {"query": "send"},
    "search_text": {"query": "def send"},
    "search_ast": {"pattern": "call:len"},
    "get_untested_symbols": {},
    "get_dead_code_v2": {},
}


def test_every_published_path_parameter_is_accounted_for():
    mapped = path_arguments.FILES | path_arguments.FOLDERS | path_arguments.PATTERNS | path_arguments.NEW_FILES
    published = _path_parameters()
    assert len(published) > 20
    unknown = {(t, p) for t, p in published if p not in mapped or t in path_arguments.ON_DISK}
    assert unknown == {(t, p) for t, p in NOT_MAPPED if (t, p) in published}
    # And each mapped one is asked below, or takes something else as well.
    asked = {*FILE_TOOLS, *LIST_TOOLS, *FOLDER_TOOLS, *((t, "file_pattern") for t in PATTERN_TOOLS)}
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
        forms.append("\\\\?\\" + str(root / "pkg" / "gen.py"))
        forms.append(str(root / "pkg" / "gen.py").replace("\\", "\\\\"))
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

    def answer(form):
        got = _plain(ask(tool, **more, **{name: form}))
        got.pop(name, None)  # the parameter itself, given back
        return got

    expected = answer("pkg/")
    assert "path_not_found" not in expected, expected
    assert re.search(r"gen\.py|functools\.cache", json.dumps(expected)) or tool == "find_similar_symbols", expected
    assert "two.py" not in json.dumps(expected)
    for form in ("./pkg/", "pkg\\", "main/../pkg/", str(project[2] / "pkg") + os.sep):
        assert answer(form) == expected, form
    without = answer("pkg")
    for form in ("./pkg", "main/../pkg", str(project[2] / "pkg")):
        assert answer(form) == without, form
    for missing in ("nope", "../pkg", "//server/share/pkg"):
        got = ask(tool, **more, **{name: missing})
        assert repr(missing) in got["path_not_found"], got


@pytest.mark.parametrize("tool, name", [t for t in FOLDER_TOOLS if t[0] != "get_file_tree"])
def test_part_of_a_folders_name_is_not_the_folder(ask, tool, name):
    """`get_file_tree` alone takes any start of a path."""
    more = {"query": "send"} if tool == "get_ranked_context" else {}
    assert "'pk'" in ask(tool, **more, **{name: "pk"})["path_not_found"]
    assert "path_not_found" not in ask("get_file_tree", path_prefix="pk")


@pytest.mark.parametrize("tool, name", [("get_file_tree", "path_prefix"), ("get_decorator_census", "scope_path")])
def test_a_tool_that_takes_no_glob_says_that_one_matched_nothing(ask, tool, name):
    assert "'pkg/*.py'" in ask(tool, **{name: "pkg/*.py"})["path_not_found"]


@pytest.mark.parametrize("fusion", [False, True])
@pytest.mark.parametrize("scope, found", [("pkg", True), ("pkg/", True), ("pkg/**", True), ("nope", False), ("pk", False)])
def test_ranked_context_reads_a_folder_and_never_cites_an_empty_one(ask, monkeypatch, fusion, scope, found):
    from jcodemunch_mcp import config

    monkeypatch.setitem(config._GLOBAL_CONFIG, "meta_fields", None)
    got = ask("get_ranked_context", query="send", scope=scope, fusion=fusion)
    assert bool(got["context_items"]) is found, got
    assert ("path_not_found" in got) is not found
    if not found:
        assert got["_meta"]["verdict"]["incomplete"]["reason"] == "empty_scope"
        assert got["_meta"]["verdict"]["state"] != "absent" and "negative_evidence" not in got
        assert "Do not claim" not in json.dumps(got)


@pytest.mark.parametrize("tool", PATTERN_TOOLS)
def test_a_pattern_in_any_spelling_and_one_that_matches_no_file(project, ask, tool):
    more = PATTERN_TOOLS[tool]

    def answer(pattern):
        got = _plain(ask(tool, file_pattern=pattern, **more))
        got.pop("file_pattern", None)
        return got

    expected = answer("pkg/**")
    assert "path_not_found" not in expected and re.search(r"(gen|other)\.py", json.dumps(expected)), expected
    for form in ("./pkg/**", "pkg\\**", "main/../pkg/**", str(project[2] / "pkg" / "**")):
        assert answer(form) == expected, form
    top = str(project[2] / "gen.py")
    for missing in ("nope/**", "../pkg/**", top, "pkg/../gen.py"):  # the last two: never `pkg/gen.py`
        got = ask(tool, file_pattern=missing, **more)
        said = got["note"] if tool == "search_text" else got["path_not_found"]
        assert repr(missing) in said, got


def test_a_message_says_what_a_pattern_is_relative_to(project, ask):
    said = ask("search_symbols", query="send", file_pattern=str(project[2] / "gen.py"))["path_not_found"]
    assert said.endswith("Write it relative to the project.")
    assert "relative" not in ask("search_symbols", query="send", file_pattern="nope/**")["path_not_found"]
    assert "path_not_found" not in ask("search_text", query="send", file_pattern="{pkg,nope}/*.py")


@pytest.mark.parametrize("tool", ["get_ranked_context", "get_repo_map"])
def test_a_scope_that_names_a_file_at_the_top_is_not_that_name_in_any_folder(project, ask, tool):
    more = {"query": "send"} if tool == "get_ranked_context" else {}
    for scope in (str(project[2] / "gen.py"), "pkg/../gen.py", "./pkg/../gen.py"):
        got = ask(tool, scope=scope, **more)
        assert repr(scope) in got["path_not_found"], got
        got.pop("scope", None)
        assert "pkg/gen.py" not in json.dumps(got), got


def test_ranked_context_keeps_an_exact_name_from_outside_the_scope_out(ask):
    assert ask("get_ranked_context", query="make_two", scope="pkg2")["context_items"]
    assert "make_two" not in json.dumps(ask("get_ranked_context", query="make_two send", scope="pkg")["context_items"])


def test_an_absence_is_proven_only_by_a_scope_that_holds_symbols(ask, monkeypatch):
    from jcodemunch_mcp import config

    monkeypatch.setitem(config._GLOBAL_CONFIG, "meta_fields", None)
    read = ask("get_ranked_context", query="zzqqxx", scope="pkg")["_meta"]["verdict"]
    assert read["state"] == "absent" and "incomplete" not in read, read
    blank = ask("get_ranked_context", query="send", scope="empty")
    assert blank["_meta"]["verdict"]["incomplete"]["reason"] == "empty_scope" and "negative_evidence" not in blank


@pytest.mark.parametrize(
    "path, scope, inside",
    [
        ("app/[id]/page.py", "app/[id]", True),
        ("app/i/page.py", "app/[id]/*", True),
        ("pkg/a.py", "pkg", True),
        ("pkg2/a.py", "pkg", False),
        ("x/pkg/a.py", "**/pkg", True),
        ("pkg/a.py", "*.py", True),
    ],
)
def test_one_rule_for_every_scope(path, scope, inside):
    from jcodemunch_mcp.path_glob import in_scope
    from jcodemunch_mcp.retrieval.subject_state import _in_scope

    assert in_scope(path, scope) is inside
    assert _in_scope(path, scope) is inside, "an uncommitted edit there counts for a scan of that scope"


@pytest.mark.parametrize(
    "path, pattern, found",
    [
        ("app/[id]/page.ts", "app/[id]/page.ts", True),
        ("app/[id]/page.ts", "app/[id]/*", True),
        ("app/[id]/page.ts", "app/**/[id]/*.ts", True),
        ("app/[...slug]/page.ts", "app/[...slug]/page.ts", True),
        ("app/[id]/[[...tab]]/page.ts", "app/[id]/[[...tab]]/page.ts", True),
        ("app/[id].ts", "[id].ts", True),
        ("app/i/page.ts", "app/[id]/page.ts", True),  # as before: one of the letters
        ("app/x/page.ts", "app/[id]/page.ts", False),
        ("app/id/page.ts", "app/[id]/page.ts", False),
        ("other/app/[id]/page.ts", "app/[id]/page.ts", False),
    ],
)
def test_brackets_in_a_pattern_are_also_a_name(path, pattern, found):
    from jcodemunch_mcp import path_glob

    assert path_glob.matches(path, pattern) is found
    assert path_glob.any_match([path], pattern) is found
    assert path_glob.in_scope(path, pattern) is found


@pytest.mark.parametrize(
    "tool, key", [("search_symbols", "file_pattern"), ("search_text", "file_pattern"), ("get_ranked_context", "scope")]
)
def test_a_file_with_brackets_in_its_path_is_found_by_that_path(project, ask, tool, key):
    """A Next.js route has such a path. "No indexed file matches" was not true of it."""
    here = project[2] / "app" / "[id]" / "page.py"
    for form in ("app/[id]/page.py", "app/[id]/*", "./app/[id]/page.py", str(here)):
        got = ask(tool, query="page", **{key: form})
        said = json.dumps(got)
        assert "No indexed file" not in said and "path_not_found" not in got, (form, got)
        got.pop(key, None)
        assert "app/[id]/page.py" in json.dumps(got), (form, got)


@pytest.mark.parametrize("fusion", [False, True])
def test_a_symbol_search_over_no_file_is_not_an_absence(ask, monkeypatch, fusion):
    from jcodemunch_mcp import config

    monkeypatch.setitem(config._GLOBAL_CONFIG, "meta_fields", None)
    got = ask("search_symbols", query="send", file_pattern="nope/**", fusion=fusion)
    verdict = got["_meta"]["verdict"]
    assert verdict["incomplete"]["reason"] == "empty_scope" and verdict["state"] != "absent", verdict
    assert "Do not claim" not in json.dumps(got)


def test_the_project_folder_itself_is_the_whole_project(project, ask):
    everything = _plain(ask("get_file_tree"))
    assert "hook.py" in json.dumps(everything) and "two.py" in json.dumps(everything)
    for form in (".", "./", str(project[2]), str(project[2]) + os.sep):
        assert _plain(ask("get_file_tree", path_prefix=form)) == everything, form


def test_a_glob_scope_is_left_as_it_is(ask):
    assert "path_not_found" not in ask("get_repo_map", scope="pkg/*.py")
    assert "path_not_found" not in ask("get_repo_map", scope="**/gen.py")
    assert "path_not_found" in ask("get_repo_map", scope="nope/*.py")


class _Index:
    """An index as Linux can hold it: a backslash inside a file's own name."""

    source_files = ["a\\b.py", "a/b.py", "dir\\x/c.py", "dir/x/d.py", "top.py", "a/top.py"]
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
        ("path_prefix", "./dir/x/", "dir/x/"),
        ("path_prefix", "/home/me/p/dir/x/", "dir/x/"),
        ("path_prefix", ".", ""),
        ("file_path", "/home//me/p//a/b.py", "a/b.py"),
        ("file_pattern", "/home/me/p/a/*.py", "a/*.py"),
        ("file_pattern", "/home/me/p/none/*.py", "none/*.py"),
        ("file_pattern", "/home/me/p", "/home/me/p"),
        ("file_pattern", "/home/me/p/b.py", "/home/me/p/b.py"),
        ("scope", "/home/me/p/b.py", "/home/me/p/b.py"),
        ("scope", "/home/me/p/a", "a"),
        ("scope", "/home/me/p/top.py", "/home/me/p/top.py"),
        ("scope", "a/../top.py", "a/../top.py"),
        ("file_pattern", "/home/me/p/top.py", "/home/me/p/top.py"),
        ("file_pattern", "{a,b/../x}/*.py", "{a,b/../x}/*.py"),
        ("file_pattern", "./{a,b}/*.py", "{a,b}/*.py"),
        ("path_prefix", "a//", "a/"),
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

    given = {
        "repo": "r", "file_paths": ["pkg/gen.py", "a b/c-d.ts"], "path_prefix": "pkg/",
        "scope": "src/**/*.py", "file_pattern": "**/*.py",
    }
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
    churn = _plain(ask("get_churn_rate", target="pkg/gen.py"))
    assert churn["commits"] == 1, churn
    for form in ("./pkg/gen.py", str(project[2] / "pkg" / "gen.py")):
        assert _plain(ask("get_churn_rate", target=form)) == churn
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


class _LeftOut:
    """An index that left a file out for its size, and one that holds no import data."""

    def __init__(self, imports):
        self.imports = imports

    source_files = ["a.py"]
    symbols: list = []
    alias_map: dict = {}
    source_root = ""
    coverage = {"withheld_files": {"big/data.py": {"size": 9, "limit": 1}}}

    def has_source_file(self, path):
        return path in self.source_files


@pytest.mark.parametrize("imports", [None, {}])
def test_importers_of_a_file_that_is_not_in_the_index(imports):
    from jcodemunch_mcp.tools.find_importers import _not_indexed

    index = _LeftOut(imports)
    empty = {"file_path": "x", "importers": []}
    assert _not_indexed(empty, index, "a.py") is empty
    missing = _not_indexed(empty, index, "nope.py")
    assert "nope.py" in missing["error"] and "importers" not in missing and "withheld" not in missing
    assert _not_indexed(empty, index, "big/data.py")["withheld"]["reason"] == "too_large"
    found = {"file_path": "x", "importers": [{"file": "a.py"}]}
    assert _not_indexed(found, index, "nope.py") is found, "an importer that was found stays found"


def test_an_index_without_import_data_still_says_the_file_is_missing():
    import importlib

    tool = importlib.import_module("jcodemunch_mcp.tools.find_importers")
    one = tool._find_importers_single("nope.py", _LeftOut(None), 10, "o", "n", 0.0)
    there, missing = tool._find_importers_batch(["a.py", "nope.py"], _LeftOut(None), 10, "o", "n", 0.0)["results"]
    assert "error" in one and "error" in missing and "note" in there and "error" not in there


def test_a_missing_file_keeps_what_the_refresh_said(tmp_path, monkeypatch):
    """The refresh may be why the file is missing, so an error carries its report too."""
    import asyncio

    from jcodemunch_mcp import refresh_on_read

    root = tmp_path / "p"
    root.mkdir()
    (root / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    store = str(tmp_path / "s")
    repo = index_folder(str(root), use_ai_summaries=False, storage_path=store)["repo"]
    monkeypatch.setenv("CODE_INDEX_PATH", store)
    monkeypatch.setattr(refresh_on_read, "refresh_before_read", lambda *a, **k: {"refreshed": None, "reason": "busy"})
    for tool in ("get_file_outline", "find_importers"):
        done = asyncio.run(server.call_tool(tool, {"repo": repo, "format": "json", "file_path": "nope.py"}))
        got = json.loads((done if isinstance(done, list) else done.content)[0].text)
        assert "error" in got and got["index_refresh"]["reason"] == "busy", got


def test_what_ran_in_a_file_the_index_does_not_hold_is_still_told(project, ask, monkeypatch):
    import importlib
    import sqlite3

    tool = importlib.import_module("jcodemunch_mcp.tools.get_runtime_coverage")
    repo, store, _root = project
    from jcodemunch_mcp.storage import IndexStore

    db = IndexStore(base_path=store)._sqlite._db_path(*repo.split("/", 1))
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO runtime_unmapped (file_path, line_no, function_name, source, count, last_seen) "
        "VALUES ('gone.py', 1, 'f', 'otel', 3, '2026-01-01')"
    )
    conn.commit()
    conn.close()
    assert tool.get_runtime_coverage(repo, file_path="gone.py", storage_path=store)["unmapped_runtime"]
    monkeypatch.setattr(tool, "withheld_file_info", lambda index, path: {"reason": "too_large"})
    got = tool.get_runtime_coverage(repo, file_path="big.py", storage_path=store)
    assert "error" in got and got["withheld"] == {"reason": "too_large"}
