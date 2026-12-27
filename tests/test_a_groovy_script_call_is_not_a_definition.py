"""A Groovy script's calls are not definitions, and a span ends at its own text (L-477).

tree-sitter-groovy spells a call `f(x)` exactly as it spells the name of a
declaration, and the method rule did not ask for a body. So a script's
`println f(x)`, `def r = f(x)`, `assert f(x)` and `println(f(x))` were each
indexed as one more definition of `f`, and the real `f` read
`safe_to_delete` at 1.0 with every caller in plain sight. Every Groovy
symbol also ended at the start of the next line, because a `command` owns
the line break after it, so a call on the line right after a definition sat
inside that definition's span, where the delete check reads it as the
symbol's own text.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.parser.extractor import parse_file

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")


@pytest.fixture(autouse=True)
def _all_languages_enabled(monkeypatch):
    """Answer the parser, not the developer's config file (#411)."""
    import jcodemunch_mcp.config as config

    monkeypatch.setattr(config, "is_language_enabled", lambda *a, **k: True)


def _symbols(source, filename="script.groovy"):
    return parse_file(source, filename, "groovy")


DEF_F = "def f(x) {\n    x\n}\n"


CALLS = {
    "command_call": "println f('x')\n",
    "command_call_no_args": "println f()\n",
    "parenthesized_call": "println(f('x'))\n",
    "assigned": "def r = f('x')\n",
    "assert": "assert f('z')\n",
    "qualified": "Helper.f()\n",
}


@pytest.mark.parametrize("call", list(CALLS.values()), ids=list(CALLS))
def test_a_script_call_is_not_a_definition(call):
    syms = _symbols(DEF_F + call)
    assert [(s.name, s.line) for s in syms] == [("f", 1)], [
        (s.name, s.kind, s.line) for s in syms
    ]


def test_a_call_names_no_other_symbol_either():
    """`println(f(x))` indexed a function named `println`."""
    syms = _symbols("println(f('x'))\nlog.info(g())\n")
    assert syms == [], [(s.name, s.kind) for s in syms]


@pytest.mark.parametrize(
    "source,name,line,end_line",
    [
        ("def f(x) {\n    x\n}\nprintln f(1)\n", "f", 1, 3),
        ("String h(String a) { a }\nprintln h('a')\n", "h", 1, 1),
        ("void g() throws IOException { }\ng()\n", "g", 1, 1),
        ("void k() throws IOException, InterruptedException { }\nk()\n", "k", 1, 1),
        ("class Helper {\n    static go() { 1 }\n}\nHelper.go()\n", "Helper", 1, 3),
        ("def f(x)\n{\n    x\n}\nf(1)\n", "f", 1, 4),
        ("int last() { 2 }", "last", 1, 1),
    ],
    ids=[
        "def",
        "typed",
        "throws_one",
        "throws_two",
        "class",
        "brace_next_line",
        "no_final_newline",
    ],
)
def test_a_definition_ends_at_its_own_text(source, name, line, end_line):
    sym = next(s for s in _symbols(source) if s.name == name)
    assert (sym.line, sym.end_line) == (line, end_line)
    text = source.encode()[sym.byte_offset : sym.byte_offset + sym.byte_length].decode()
    assert not text.endswith("\n"), repr(text)
    assert name in text


def test_declarations_keep_their_names():
    """A `throws` clause sits between the name and the body; the name is the method's."""
    source = (
        "void g() throws IOException { }\n"
        "void k() throws IOException, InterruptedException { }\n"
        "String h(String a) { a }\n"
        "static void main(String[] args) { }\n"
        "List<String> names() { [] }\n"
    )
    assert [s.name for s in _symbols(source)] == ["g", "k", "h", "main", "names"]


def test_class_members_are_unchanged_and_a_call_initializer_is_a_field():
    source = (
        "interface Svc {\n    void run()\n    String name(int a) throws IOException\n}\n"
        "class A {\n    def total = compute()\n    static final int MAX = 3\n"
        "    @Override\n    String toString() { 'a' }\n    def compute() { 1 }\n}\n"
    )
    got = [
        (s.name, s.kind, s.line, s.end_line, list(s.decorators or []))
        for s in _symbols(source, "A.groovy")
    ]
    assert got == [
        ("Svc", "type", 1, 4, []),
        ("run", "method", 2, 2, []),
        ("name", "method", 3, 3, []),
        ("A", "class", 5, 11, []),
        ("total", "field", 6, 6, []),
        ("MAX", "constant", 7, 7, []),
        ("toString", "method", 9, 9, ["@Override"]),
        ("compute", "method", 10, 10, []),
    ]


def test_an_annotated_method_with_arguments_is_still_indexed():
    """L-453 must hold: the annotation's arguments are blanked to parse."""
    source = 'class Ctl {\n    @GetMapping("/x")\n    String x() { "x" }\n}\n'
    got = {
        s.name: (s.line, s.end_line, list(s.decorators or []))
        for s in _symbols(source, "Ctl.groovy")
    }
    assert got["x"] == (3, 3, ['@GetMapping("/x")'])


def _index(tmp_path, files):
    from jcodemunch_mcp.tools.index_folder import index_folder

    root = tmp_path / "app"
    for rel, src in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")
    storage = str(tmp_path / "store")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)[
        "repo"
    ], storage


def _verdict(repo, storage, name):
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    index = IndexStore(base_path=storage).load_index(*repo.split("/", 1))
    ids = [s["id"] for s in index.symbols if s["name"] == name]
    assert len(ids) == 1, (name, [(s["name"], s["kind"]) for s in index.symbols])
    return check_delete_safe(repo, ids[0], cross_repo=False, storage_path=storage)[
        "verdict"
    ]


@pytest.mark.parametrize("call", list(CALLS.values()), ids=list(CALLS))
def test_the_delete_check_sees_a_script_call(tmp_path, call):
    repo, storage = _index(tmp_path, {"script.groovy": DEF_F + call})
    assert _verdict(repo, storage, "f") != "safe_to_delete"


def test_the_delete_check_sees_a_use_on_the_line_after_a_class(tmp_path):
    repo, storage = _index(
        tmp_path,
        {"script.groovy": "class Helper {\n    static go() { 1 }\n}\nHelper.go()\n"},
    )
    assert _verdict(repo, storage, "Helper") != "safe_to_delete"


def test_a_gradle_task_does_not_hide_a_call_to_a_same_named_function(tmp_path):
    """`task copy(...) { }` is still indexed as `copy` (noted, not fixed): the
    delete check excludes only the target's own span (L-91), so a call inside
    the task's body still counts."""
    repo, storage = _index(
        tmp_path,
        {
            "lib.groovy": "def copy() {\n    1\n}\n",
            "build.gradle": "task copy(type: Copy) {\n    copy()\n}\n",
        },
    )
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    index = IndexStore(base_path=storage).load_index(*repo.split("/", 1))
    real = next(
        s["id"]
        for s in index.symbols
        if s["name"] == "copy" and s["file"] == "lib.groovy"
    )
    assert (
        check_delete_safe(repo, real, cross_repo=False, storage_path=storage)["verdict"]
        != "safe_to_delete"
    )


def test_with_no_caller_the_definition_is_still_deletable(tmp_path):
    """Non-vacuity: the fix must not block everything."""
    repo, storage = _index(tmp_path, {"script.groovy": DEF_F + "println 'done'\n"})
    assert _verdict(repo, storage, "f") == "safe_to_delete"


def test_the_parser_generation_moves_so_old_indexes_re_parse():
    from jcodemunch_mcp.storage.index_store import PARSER_GENERATION

    assert PARSER_GENERATION >= 48
