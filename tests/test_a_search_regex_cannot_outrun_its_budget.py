"""A caller's regex stops at its time budget, on one line as on many.

The budget was read between lines, so one match that never came back was never
stopped: `(a|aa)+$` on a long line, and also plain `\\w+zz` on a line of the
length a minified file has. `search_ast` had no budget at all.

⚠ Each slow case runs in a child process with its own time limit: a test that
called the tool directly would hang the suite against the defect it names.
"""

import json
import re
import subprocess
import sys
import time

import pytest

from jcodemunch_mcp import bounded_regex
from jcodemunch_mcp.bounded_regex import BoundedRegex, RegexBudgetExceeded
from jcodemunch_mcp.encoding.schemas import search_ast as search_ast_wire
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.search_ast import search_ast
from jcodemunch_mcp.tools.search_text import search_text

LONG = "a" * 300_000
#: A search that never ends uses its whole budget. The tests that only ask what a
#: cut answer says give it this many seconds; one test per tool keeps the shipped 2.
SHORT = "1.0"


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    base = tmp_path_factory.mktemp("budget")
    root = base / "p"
    root.mkdir()
    (root / "app.py").write_text(
        f"first = 1  # early\n# {LONG}!\nword = '{'a' * 400}!'\nlast = 2\n", encoding="utf-8"
    )
    store = str(base / "s")
    done = index_folder(str(root), use_ai_summaries=False, storage_path=store)
    assert done["success"], done
    return done["repo"], store


def _apart(code, *args):
    """Run *code* in a process that is stopped after 30 s; its printed JSON."""
    done = subprocess.run(
        [sys.executable, "-c", code, *args], capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


_TEXT = """
import json, sys, time
import jcodemunch_mcp.tools.search_text
tool = sys.modules["jcodemunch_mcp.tools.search_text"]
if len(sys.argv) > 4:
    tool._REGEX_BUDGET_SEC = float(sys.argv[4])
began = time.perf_counter()
got = tool.search_text(sys.argv[1], sys.argv[3], is_regex=True, storage_path=sys.argv[2])
print(json.dumps([time.perf_counter() - began, got]))
"""
_AST = """
import json, sys, time
import jcodemunch_mcp.tools.search_ast
tool = sys.modules["jcodemunch_mcp.tools.search_ast"]
if len(sys.argv) > 4:
    tool.REGEX_BUDGET_SEC = float(sys.argv[4])
began = time.perf_counter()
got = tool.search_ast(sys.argv[1], pattern=sys.argv[3], storage_path=sys.argv[2])
print(json.dumps([time.perf_counter() - began, got]))
"""


@pytest.mark.parametrize("query", ["(a|aa)+$", r"\w+zz", "a.*a.*zz", r"(?:\w|a)*zz", r"(?:\b){4000000000}zz"])
def test_search_text_answers_and_says_it_was_cut(project, query):
    seconds, got = _apart(_TEXT, *project, query, SHORT)
    assert got["timed_out"] is True and got["result_count"] == 0, got
    assert seconds < 10
    # An answer that was cut proves nothing about what is not there.
    assert got.get("absence_citable") is not True and "absent:" not in json.dumps(got)


@pytest.mark.parametrize("pattern", ["string:/(a|aa)+$/", "string:/(a+)+$/", r"comment:/\w+zz/"])
def test_search_ast_answers_and_says_it_was_cut(project, pattern):
    seconds, got = _apart(_AST, *project, pattern, SHORT)
    assert got["timed_out"] is True and "not complete" in got["note"], got
    assert seconds < 10
    text, _meta = search_ast_wire.encode("search_ast", got)
    back = search_ast_wire.decode(text)
    assert back["timed_out"] is True and back["note"] == got["note"]


def test_what_was_found_before_the_cut_is_kept(project):
    # `early` is on the first line; the second line is the one that never ends.
    # Both calls run with the shipped budget.
    seconds, got = _apart(_TEXT, *project, r"early|\w+zz")
    assert got["timed_out"] is True and 1.9 < seconds < 10
    assert [m["line"] for r in got["results"] for m in r["matches"]] == [1]
    seconds, got = _apart(_AST, *project, r"comment:/early|\w+zz/")
    assert 1.9 < seconds < 10
    assert got["timed_out"] is True and [m["line"] for m in got["matches"]] == [1]


def test_a_search_that_ends_says_nothing_about_a_budget(project):
    repo, store = project
    got = search_text(repo, r"fir\w+ = \d", is_regex=True, storage_path=store)
    assert (got["result_count"], got["timed_out"]) == (1, False)
    got = search_ast(repo, pattern="comment:/EARLY/i", storage_path=store)
    assert got["total_matches"] == 1 and "timed_out" not in got and "note" not in got


# ── The two routes give one answer ─────────────────────────────────────────

PATTERNS = [
    "abc", "a.c", "^x", "x$", r"\bfoo\b", "foo|bar", "(foo|bar)+", r"(\w+\s)*z", r"a{2,3}b?", r"(a)(b)\1",
    r"(?<=x)y", r"x(?!y)", r"[^a-z]+", r"(?i:FOO)", r"(?:ab|ac)+d", "é+", r"\d+(?:\.\d+)?", "", "(x)?(?(1)y|z)",
]
TEXTS = ["", "abc", "xy", "xz", "foo bar foo", "FOO", "aab", "aaab", "aba", "abaca d", "abacd", "é é", "3.14", "z z z", "y", "a\u2028b"]


@pytest.mark.parametrize("source", PATTERNS)
@pytest.mark.parametrize("flags", [0, re.IGNORECASE])
def test_the_helper_and_this_process_agree_with_re(source, flags, monkeypatch):
    want = [i for i, t in enumerate(TEXTS) if re.search(source, t, flags)]
    for limit in (float("inf"), -1.0):  # never the helper, always the helper
        monkeypatch.setattr(bounded_regex, "_INLINE_STEPS", limit)
        pattern = BoundedRegex(source, flags, seconds=30)
        try:
            assert pattern.matching(TEXTS) == want, limit
            assert (pattern._child is not None) == (limit < 0)
        finally:
            pattern.close()


@pytest.mark.parametrize("source", [
    r"foo\s*=\s*\w+", r"def \w+\(", "TODO|FIXME", r"(?:get|post|put)+\(", r"import\s+\{[^}]*\}", r"^\s*class\s",
])
def test_an_ordinary_search_of_ordinary_lines_starts_no_process(source, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("started a process"))
    lines = ["    def helper(value):  # one line of code of an ordinary length, in an ordinary file"] * 1000
    BoundedRegex(source, re.IGNORECASE, seconds=30).matching(lines)


@pytest.mark.parametrize("source, grows", [
    ("abc", 1), (r"\w+z", 2), (r"a.*b.*c", 3), ("(a|b)*c", 2), ("(foo|bar)+c", 2), (r"foo\s*=\s*\w+", 2),
])
def test_the_worst_case_follows_the_length(source, grows):
    pattern = BoundedRegex(source)
    ratio = pattern.steps(20_000) / pattern.steps(10_000)
    assert 2 ** grows * 0.9 < ratio < 2 ** grows * 1.1


@pytest.mark.parametrize("source", [
    # `re` has other rules inside a scoped flag, and for ASCII-only classes.
    r"(?:(?a:\W)|\w)*zz", r"(?a)(?:\W|\w)*zz", "(?:(?i:a)|A)*zz", "(?:(?-i:a)|a)*zz",
    # `re` reads U+0131 as "i" and U+017F as "s"; `str.casefold` does not agree on both.
    "(?:ix|\u0131x)*zz", "(?:sx|\u017fx)*zz", "(?:[\u0130-\u0131]x|ix)*zz",
    # Every turn that is asked for is taken, though it uses no text.
    r"(?:\b){4000000000}x", "(){900000000}x", "(?=a){900000000}x", r"(?:(?:\b){30000}){30000}x",
    # Tried at every place `\w*` can give back.
    r"\w*" + r"\B" * 990 + "!", r"\w*(?:" + "(?:-)?" * 160 + ")!" + "!" * 9 + r"(?:\w*" + r"\B" * 5 + ")*",
    "(a|aa)+", "(a+)+", r"(\w+\s?)*x", "(a|a)*b", "(?:a?){40}b", r"(a*)*\1", "(ab|AB)*c", r"(?i)(?:kx|\u212ax)+b",
    r"(?:\d+|\w)+z", "(?=(a|aa)+$)b", r"(?:ab|a|b)+c", r"(.*)*x", r"(?:a*b?)*c", r"(\s*\w*)*;",
])
def test_a_repeat_of_something_ambiguous_is_never_run_here(source):
    assert BoundedRegex(source, re.IGNORECASE).steps(200) > bounded_regex._INLINE_STEPS


def test_what_takes_no_character_is_paid_at_every_place():
    """`\\B` runs once for each character `\\w*` gives back, not once in all."""
    few, many = (BoundedRegex(r"\w*" + r"\B" * n + "!").steps(3000) for n in (30, 300))
    assert many > 8 * few


def test_a_very_long_pattern_is_not_costed_here(monkeypatch):
    monkeypatch.setattr(bounded_regex, "_Cost", lambda *_a: pytest.fail("costed"))
    assert BoundedRegex(r"\B" * 10_000).steps(10) == float("inf")


# ── The helper process ends ────────────────────────────────────────────────

def test_the_helper_ends_itself_in_the_middle_of_a_match():
    """Nobody has to stop it, so it cannot outlive a server that was closed."""
    pattern = BoundedRegex("(a|aa)+$")
    began = time.perf_counter()
    child = None
    original = pattern.close
    pattern.close = lambda: None  # what a server that is gone would do
    try:
        with pytest.raises(RegexBudgetExceeded):
            list(pattern.hits(["a" * 200 + "!"], began + 1.0))
        child = pattern._child
        assert child.wait(timeout=20) != 0
    finally:
        pattern.close = original
        pattern.close()


def test_a_pattern_no_other_process_can_print_still_reaches_the_helper(monkeypatch):
    """A lone surrogate has no UTF-8 form."""
    monkeypatch.setattr(bounded_regex, "_INLINE_STEPS", 0)
    pattern = BoundedRegex("\ud800+x\x00\n?")
    try:
        assert list(pattern.hits(["a", "\ud800x\x00"], time.perf_counter() + 20)) == [1]
    finally:
        pattern.close()


def test_an_answer_that_is_not_one_is_a_cut_search(monkeypatch):
    monkeypatch.setattr(bounded_regex, "_INLINE_STEPS", 0)
    monkeypatch.setattr(bounded_regex, "_CHILD", "print('hello', flush=True); input()")
    pattern = BoundedRegex("x")
    with pytest.raises(RegexBudgetExceeded):
        list(pattern.hits(["x"], time.perf_counter() + 20))
    assert pattern._child is None


def test_a_program_that_neither_answers_nor_ends_is_stopped(monkeypatch):
    """`sys.executable` can be an application that embeds Python."""
    monkeypatch.setattr(bounded_regex, "_INLINE_STEPS", 0)
    monkeypatch.setattr(bounded_regex, "_GRACE", 0.2)
    monkeypatch.setattr(bounded_regex, "_CHILD", "import time; time.sleep(600)")
    pattern = BoundedRegex("x")
    began = time.perf_counter()
    with pytest.raises(RegexBudgetExceeded):
        # More than a pipe holds: the write blocks as well as the read.
        list(pattern.hits(["x" * 1_000_000], began + 0.3))
    assert time.perf_counter() - began < 15 and pattern._child is None


def test_a_page_that_stops_early_leaves_the_helper_usable(monkeypatch):
    """The page takes one match and the count that follows asks the same helper."""
    monkeypatch.setattr(bounded_regex, "_INLINE_STEPS", 0)
    pattern = BoundedRegex("x")
    try:
        deadline = time.perf_counter() + 20
        assert next(pattern.hits(["x", "x", "x"], deadline)) == 0
        assert list(pattern.hits(["y", "x"], deadline)) == [1]
    finally:
        pattern.close()


# TypeError: an embedded Python has no `sys.executable` to start.
@pytest.mark.parametrize("error", [OSError, TypeError])
def test_a_helper_that_cannot_start_is_a_cut_search(project, monkeypatch, error):
    def refuse(*_a, **_k):
        raise error("no")

    monkeypatch.setattr(bounded_regex.subprocess, "Popen", refuse)
    repo, store = project
    got = search_text(repo, "(a|aa)+$", is_regex=True, storage_path=store)
    assert got["timed_out"] is True


_WINNOW = """
import json, sys, time
import jcodemunch_mcp.tools.winnow_symbols
tool = sys.modules["jcodemunch_mcp.tools.winnow_symbols"]
if len(sys.argv) > 4:
    tool.REGEX_BUDGET_SEC = float(sys.argv[4])
criteria = [{"axis": "name", "op": "matches", "value": v} for v in json.loads(sys.argv[3])]
began = time.perf_counter()
got = tool.winnow_symbols(sys.argv[1], criteria, rank_by="name", order="asc", storage_path=sys.argv[2])
print(json.dumps([time.perf_counter() - began, got]))
"""


@pytest.fixture(scope="module")
def functions(tmp_path_factory):
    base = tmp_path_factory.mktemp("names")
    root = base / "p"
    root.mkdir()
    names = ("a_1", "b_" + "x" * 60, "c_2")
    (root / "app.py").write_text("".join(f"def {n}():\n    return 1\n\n\n" for n in names), encoding="utf-8")
    store = str(base / "s")
    done = index_folder(str(root), use_ai_summaries=False, storage_path=store)
    assert done["success"], done
    return done["repo"], store


def test_winnow_symbols_answers_and_says_it_was_cut(functions):
    """A long ordinary name is enough: `^(\\w+)+-` on 60 letters never ends."""
    seconds, got = _apart(_WINNOW, *functions, json.dumps([r"_1$|^(\w+)+-"]))
    assert got["timed_out"] is True and "not complete" in got["note"], got
    assert [r["name"] for r in got["results"]] == ["a_1"], "what was found before the cut is kept"
    assert 1.9 < seconds < 10  # the shipped budget
    # Cut in the first of two patterns: no name is known to match both.
    _seconds, got = _apart(_WINNOW, *functions, json.dumps([r"_1$|^(\w+)+-", "a"]), SHORT)
    assert got["timed_out"] is True and got["results"] == [], got


def test_a_name_pattern_that_ends_answers_as_before(functions):
    from jcodemunch_mcp.tools.winnow_symbols import winnow_symbols

    repo, store = functions

    def names(*patterns, **more):
        criteria = [{"axis": "name", "op": "matches", "value": v} for v in patterns]
        got = winnow_symbols(repo, criteria + more.get("also", []), rank_by="name", order="asc", storage_path=store)
        assert "timed_out" not in got and "note" not in got
        assert got["matched"] == len(got["results"]) and got["total_scanned"] == 3
        return [r["name"] for r in got["results"]]

    assert names(r"_\d$") == ["a_1", "c_2"]
    assert names(r"_\d$", "^c") == ["c_2"]
    assert names("[") == [] and names("a", "[") == [], "a pattern that is no regex matches nothing"
    assert names(r"_\d$", also=[{"axis": "name", "op": "eq", "value": "a_1"}]) == ["a_1"]


#: Functions that put a name into a pattern with its special characters quoted.
_QUOTING = {"re.escape", "word_pattern", "word_left", "word_right"}

#: Every place that gives `re` a pattern not written out in the call, by file,
#: function and name, with where the pattern comes from. None is the text of a
#: caller or of an indexed project: that goes to BoundedRegex.
_WHERE_IT_COMES_FROM = {
    ("bounded_regex.py", "__init__", "source"): "compiled only to report a bad one; searched within the budget",
    ("diagnose.py", "_matches", "pattern"): "written in the code",
    ("parser/context/nuxt.py", "_build_auto_import_edges", "n"): "quoted before it goes in",
    ("parser/context/nuxt.py", "_build_auto_import_edges", "names"): "quoted before it goes in",
    ("parser/extractor.py", "", "pattern"): "written in the code",
    ("parser/imports.py", "", "name"): "written in the code",
    ("parser/racket_reader.py", "_number_re", "cplx"): "written in the code",
    ("parser/racket_reader.py", "_number_re", "real"): "written in the code",
    ("parser/racket_reader.py", "_read_text", "at"): "quoted before it goes in",
    ("parser/racket_reader.py", "_read_text", "closer"): "quoted before it goes in",
    ("parser/racket_reader.py", "_read_text", "opener"): "quoted before it goes in",
    ("parser/racket_reader.py", "_read_text", "s"): "quoted before it goes in",
    ("parser/sql_preprocessor.py", "", "c"): "written in the code",
    ("parser/sql_preprocessor.py", "", "chr"): "written in the code",
    ("parser/sql_preprocessor.py", "", "word"): "written in the code",
    ("parser/sql_preprocessor.py", "_directive_pattern", "alternation"): "quoted before it goes in",
    ("path_glob.py", "_compiled", "sources"): "`fnmatch.translate`, which never goes back over an earlier star",
    ("redact.py", "__init__", "begin"): "quoted before it goes in",
    ("redact.py", "__init__", "rest"): "written in the code",
    ("tools/audit_agent_config.py", "_check_scope_leaks", "pattern"): "written in the code",
    ("tools/_rename_reach.py", "_name", "before"): "written in the code",
    ("tools/_rename_reach.py", "_name", "gets"): "written in the code around `word_pattern` of the name",
    ("tools/_rename_reach.py", "_name", "word"): "`word_pattern` of the name",
    ("tools/check_references.py", "_calls_beyond_declarations", "word"): "`word_pattern` of the name",
    ("tools/index_folder.py", "", "p"): "quoted before it goes in",
    ("tools/index_folder.py", "_build_skip_dirs_regex", "dirs"): "our own list of directory names",
    ("tools/package_registry.py", "_extract_from_csproj", "tag"): "written in the code",
    ("tools/plan_refactoring.py", "_check_qualified_import_used", "qualified_pattern"): "quoted before it goes in",
    ("tools/plan_refactoring.py", "_classify_line", "def_pat"): "written in the code",
    ("tools/plan_refactoring.py", "_classify_line", "fill_name_template"): "the function that quotes the name",
    ("tools/plan_refactoring.py", "_classify_line", "old_name"): "quoted before it goes in",
    ("tools/plan_refactoring.py", "_py_spec_written", "pattern"): "quoted before it goes in",
    ("tools/search_text.py", "validate_query_args", "query"): "compiled only to report a bad one, never searched with",
}


def _patterns_not_written_out(package):
    """(file, function, name) of each pattern `re` is given that the call does not spell."""
    import ast

    ours = {"compile", "search", "match", "fullmatch", "finditer", "findall", "sub", "subn", "split"}
    found = set()

    def visit(node, where, file):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            where = node.name
        if isinstance(node, ast.ImportFrom) and node.module == "re" and file != "bounded_regex.py":
            found.add((file, where, "from re import"))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ours and ast.unparse(node.func.value) in ("re", "_re"):
                given = node.args[:1] or [k.value for k in node.keywords if k.arg in ("pattern", None)]
                quoted = {
                    id(inner)
                    for call in ast.walk(node)
                    if isinstance(call, ast.Call) and ast.unparse(call.func) in _QUOTING
                    for inner in ast.walk(call)
                }
                names = {
                    n.id
                    for part in given
                    for n in ast.walk(part)
                    if isinstance(n, ast.Name) and id(n) not in quoted and not n.id.lstrip("_").isupper()
                }
                found.update((file, where, name) for name in names)
        for child in ast.iter_child_nodes(node):
            visit(child, where, file)

    for path in sorted(package.rglob("*.py")):
        visit(ast.parse(path.read_text(encoding="utf-8")), "", path.relative_to(package).as_posix())
    return found


def test_nothing_runs_a_callers_regex_by_itself():
    from pathlib import Path

    import jcodemunch_mcp

    assert _patterns_not_written_out(Path(jcodemunch_mcp.__file__).parent) == set(_WHERE_IT_COMES_FROM)


@pytest.mark.parametrize(
    "line",
    [
        "re.search(str(value), name)",
        "re.compile(query, re.IGNORECASE)",
        "re.search(pattern=value, string=name)",
        "re.compile(parsed['regex'])",
        "_re.findall('a' + value, name)",
    ],
)
def test_the_list_would_name_a_callers_regex(tmp_path, line):
    (tmp_path / "tool.py").write_text(f"def tool(value, name, query, parsed):\n    return {line}\n", encoding="utf-8")
    assert {(f, w) for f, w, _n in _patterns_not_written_out(tmp_path)} == {("tool.py", "tool")}
    (tmp_path / "tool.py").write_text("from re import search\n", encoding="utf-8")
    assert _patterns_not_written_out(tmp_path) == {("tool.py", "", "from re import")}
