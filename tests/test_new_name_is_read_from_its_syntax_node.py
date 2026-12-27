"""A new name is "already in use" by its syntax node, never by its text.

`name_in_use` first counted every text match outside a one-line string. On this
project's own tree that turned 148 of 886 safe renames to null and 377 of 1793
on a second Python repository: the name stood in a comment, a docstring, a
keyword argument, a member of some other object, or a local of the very
function being renamed.

Both directions are pinned. A filter that drops too much answers `safe: true`
over a real conflict, which is worse than the null it removes, so every kind of
occurrence that is dropped here has a neighbour that must still count.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools import _name_nodes
from jcodemunch_mcp.tools._name_nodes import BARE, MEMBER, occurrences
from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe
from jcodemunch_mcp.tools.index_folder import index_folder

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

UTIL = "def helper():\n    return 42\n"


def _rename(tmp_path, files, symbol, new):
    src = tmp_path / "proj"
    src.mkdir(parents=True)
    for rel, text in files.items():
        (src / rel).write_text(text, encoding="utf-8")
    store = str(tmp_path / "store")
    res = index_folder(str(src), use_ai_summaries=False, storage_path=store)
    assert res["success"] is True, res
    return check_rename_safe(res["repo"], symbol, new, storage_path=store)


def _in_use(result):
    u = result.get("unresolvable") or {}
    return (u.get("file"), u.get("line")) if u.get("reason") == "name_in_use" else None


# --- what each node is -----------------------------------------------------

TEXT_ONLY_MENTIONS = [
    ("python", "# count\n"),
    ("python", 'def f():\n    """one\n    count\n    """\n'),
    ("python", 'x = "count"\n'),
    ("python", "f(count=2)\n"),
    ("python", "f(\n    count=2,\n)\n"),
    ("python", "match x:\n    case P(count=1): pass\n"),
    ("python", "import count as c\n"),
    ("python", "from count import c\n"),
    ("python", "from m import count as c\n"),
    ("python", "import os.count\n"),
    ("javascript", "/* a\n count */\n"),
    ("javascript", "f('count');\n"),
    ("javascript", "f({ count: 1 });\n"),
    ("javascript", "const { count: c } = x;\n"),
    ("javascript", 'import { count as c } from "m";\n'),
    ("typescript", "f({ count: 1 } as T);\n"),
    ("tsx", "const e = <A b='count' />;\n"),
    ("ruby", "# count\n"),
    ("ruby", 'x = "count"\n'),
    ("ruby", "f(count: 2)\n"),
    ("go", "package p\n// count\n"),
    ("go", 'package p\nvar x = "count"\n'),
    ("go", "package p\ntype T struct{ a int }\nvar x = T{count: 1}\n"),
    ("rust", "// count\n"),
    ("rust", 'fn f() { g("count"); }\n'),
    ("rust", 'fn f() { println!("{{count}}"); }\n'),
    ("rust", "fn f() { let s = S { count: 1 }; }\n"),
]

USES = [
    ("python", "count = 1\n"),
    ("python", "f(\n    a,\n    count,\n)\n"),
    ("python", "def f(count=1): pass\n"),
    ("python", "f(a=count)\n"),
    ("python", 'x = f"{count}"\n'),
    ("python", "import a as count\n"),
    ("python", "from a import b as count\n"),
    ("python", "from a import count\n"),
    ("python", "import count\n"),
    ("python", "x = {count: 1}\n"),
    ("python", "count.total()\n"),
    ("python", "for count in x: pass\n"),
    ("javascript", "const count = 1;\n"),
    ("javascript", "f({ count });\n"),
    ("javascript", "f({ [count]: 1 });\n"),
    ("javascript", "f({ a: count });\n"),
    ("javascript", "const { count } = x;\n"),
    ("javascript", "f(`${count}`);\n"),
    ("javascript", 'import { a as count } from "m";\n'),
    ("javascript", 'import { count } from "m";\n'),
    ("javascript", "export { a as count };\n"),
    ("typescript", "function f(count: number) {}\n"),
    ("tsx", "const e = <A b={count} />;\n"),
    ("ruby", "count = 1\n"),
    ("ruby", 'x = "#{count}"\n'),
    ("ruby", "f({ count: })\n"),
    ("ruby", "def f(count:); end\n"),
    ("go", "package p\nvar count = 1\n"),
    ("go", "package p\nfunc f(count int) {}\n"),
    ("go", "package p\nvar x = map[string]int{count: 1}\n"),
    ("go", "package p\ntype M map[string]int\nvar x = M{count: 1}\n"),
    ("rust", "fn f(count: u8) {}\n"),
    ("rust", "fn f() { let s = S { count }; }\n"),
    ("rust", 'fn f() { println!("{count}"); }\n'),
    ("rust", 'fn f() { println!("{:>count$}", x); }\n'),
    ("rust", 'fn f() { println!("{}", count); }\n'),
    ("rust", "use m::count;\n"),
]

MEMBERS = [
    ("python", "other.count\n"),
    ("python", "self.count = 1\n"),
    ("javascript", "other.count;\n"),
    ("typescript", "interface T { count: number }\n"),
    ("ruby", "other.count\n"),
    ("ruby", "def f; @count; end\n"),
    ("go", "package p\nfunc f() { other.count() }\n"),
    ("rust", "fn f() { other.count; }\n"),
    ("rust", 'fn f() { println!("{}", other.count); }\n'),
    ("rust", "fn f() { T::count(); }\n"),
]


def test_an_occurrence_that_neither_binds_nor_reads_the_name_is_dropped():
    wrong = [(lang, text, occurrences(text, lang, "count")) for lang, text in TEXT_ONLY_MENTIONS
             if occurrences(text, lang, "count")]
    assert not wrong, wrong


def test_an_occurrence_that_binds_or_reads_the_name_counts():
    wrong = [(lang, text) for lang, text in USES
             if [(o.kind, o.certain) for o in occurrences(text, lang, "count")] != [(BARE, True)]]
    assert not wrong, wrong


def test_a_member_of_something_is_not_the_bare_name():
    wrong = [(lang, text, occurrences(text, lang, "count")) for lang, text in MEMBERS
             if [o.kind for o in occurrences(text, lang, "count")] != [MEMBER]]
    assert not wrong, wrong


def test_a_line_number_survives_non_ascii_text_above_it():
    text = 'x = "\u00e9\u4e2d\U0001f600"\n# count\ncount = 1\n'
    assert [o.line for o in occurrences(text, "python", "count")] == [3]


def test_a_file_without_a_tree_counts_every_match(monkeypatch):
    text = "# count\nother.count\n"
    assert [o.kind for o in occurrences(text, "python", "count")] == [MEMBER]
    monkeypatch.setattr(_name_nodes, "_parse", lambda *a: None)
    assert [(o.line, o.kind, o.certain) for o in occurrences(text, "python", "count")] == [
        (1, BARE, False), (2, BARE, False),
    ]


def test_a_grammar_that_fails_to_load_counts_every_match(monkeypatch):
    from jcodemunch_mcp.parser import grammar_pack

    def boom(name):
        raise LookupError(name)

    monkeypatch.setattr(grammar_pack, "get_parser", boom)
    assert [o.certain for o in occurrences("# count\n", "python", "count")] == [False]


def test_a_language_without_a_grammar_here_counts_every_match():
    assert [o.kind for o in occurrences("<!-- count -->", "vue", "count")] == [BARE]


def test_an_occurrence_inside_a_parse_error_counts():
    text = "def f(:\n    ) other.count ((\n"
    assert [(o.kind, o.certain) for o in occurrences(text, "python", "count")] == [(BARE, False)]


# --- a function ------------------------------------------------------------

IMPORT = "from util import helper\n"


@pytest.mark.parametrize(
    "consumer",
    [
        IMPORT + "# result\nhelper()\n",
        IMPORT + 'def f():\n    """Return\n    result.\n    """\n    return helper()\n',
        IMPORT + "def f():\n    return g(helper(), result=1)\n",
        IMPORT + "def f():\n    return helper(), other.result\n",
        "import util\ndef f():\n    result = util.helper()\n    return result\n",
        "from util import helper as h\ndef f():\n    result = h()\n    return result\n",
    ],
    ids=["comment", "docstring", "keyword", "attribute", "qualified_use", "alias_use"],
)
def test_a_rename_that_meets_no_use_of_the_new_name_stays_safe(tmp_path, consumer):
    r = _rename(tmp_path, {"util.py": UTIL, "consumer.py": consumer}, "helper", "result")
    assert r["safe"] is True, r


@pytest.mark.parametrize(
    "consumer,line",
    [
        (IMPORT + "def f(result):\n    return helper()\n", 2),
        (IMPORT + 'def f():\n    return f"{result}{helper()}"\n', 3),
        (IMPORT + "from m import x as result\n", 2),
        (IMPORT + "x = [\n    result,\n]\n", 3),
    ],
    ids=["parameter", "f_string", "import_alias", "module_level"],
)
def test_a_real_use_of_the_new_name_beside_the_old_one_is_found(tmp_path, consumer, line):
    r = _rename(tmp_path, {"util.py": UTIL, "consumer.py": consumer}, "helper", "result")
    assert r["safe"] is None and _in_use(r) == ("consumer.py", line), r


@pytest.mark.parametrize(
    "body,safe",
    [
        ("def helper():\n    result = 1\n    return result\n", True),
        ("def helper(n):\n    result = n\n    return helper(result)\n", None),
        ("def helper(n): result = n; return helper(result)\n", None),
        ("def helper(n): result = n; return result\n", True),
    ],
    ids=["own_local", "recursive", "recursive_one_line", "one_line"],
)
def test_the_targets_own_definition_is_not_a_use_but_recursion_is(tmp_path, body, safe):
    r = _rename(tmp_path, {"util.py": body}, "helper", "result")
    assert r["safe"] is safe, r


def test_two_functions_on_one_line_are_both_asked(tmp_path):
    text = "function helper() {}\nfunction a() { let z; } function b() { let result = helper(); }\n"
    r = _rename(tmp_path, {"m.js": text}, "helper", "result")
    assert r["safe"] is None and _in_use(r) == ("m.js", 2), r


def test_a_match_that_cannot_be_read_counts_wherever_it_is(tmp_path, monkeypatch):
    consumer = IMPORT + "def other():\n    # result\n    return 1\n\nhelper()\n"
    r = _rename(tmp_path, {"util.py": UTIL, "consumer.py": consumer}, "helper", "result")
    assert r["safe"] is True, r
    monkeypatch.setattr(_name_nodes, "_parse", lambda *a: None)
    r = check_rename_safe(_repo(tmp_path), "helper", "result", storage_path=str(tmp_path / "store"))
    assert r["safe"] is None and _in_use(r) == ("consumer.py", 3), r


def _drop_spans(tmp_path, where):
    import sqlite3

    from jcodemunch_mcp.storage.sqlite_store import _cache_clear

    for db in (tmp_path / "store").rglob("*.db"):
        con = sqlite3.connect(db)
        con.execute(where)
        con.commit()
        con.close()
    _cache_clear()


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_symbol_without_a_span_does_not_open_the_whole_file(tmp_path):
    """The doubt covers what no known span holds, not a local of another function."""
    consumer = IMPORT + "def lost():\n    return 0\n\ndef other():\n    result = 1\n    return result\n\nhelper()\n"
    r = _rename(tmp_path, {"util.py": UTIL, "consumer.py": consumer}, "helper", "result")
    assert r["safe"] is True, r
    _drop_spans(tmp_path, "UPDATE symbols SET line = NULL, end_line = NULL WHERE name = 'lost'")
    r = check_rename_safe(_repo(tmp_path), "helper", "result", storage_path=str(tmp_path / "store"))
    assert r["safe"] is True, r


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_file_the_index_has_no_symbols_for_counts_every_use(tmp_path):
    consumer = IMPORT + "def other():\n    result = 1\n    return result\n\nhelper()\n"
    r = _rename(tmp_path, {"util.py": UTIL, "consumer.py": consumer}, "helper", "result")
    assert r["safe"] is True, r
    _drop_spans(tmp_path, "DELETE FROM symbols WHERE file = 'consumer.py'")
    r = check_rename_safe(_repo(tmp_path), "helper", "result", storage_path=str(tmp_path / "store"))
    assert r["safe"] is None and _in_use(r) == ("consumer.py", 3), r
    assert "no symbols for consumer.py" in r["unresolvable"]["note"], r


def _repo(tmp_path):
    from jcodemunch_mcp.tools._utils import resolve_repo

    return "/".join(resolve_repo(str(tmp_path / "proj"), str(tmp_path / "store")))


# --- the scope a Python name means ---------------------------------------------

# (source, what each `count` in it means: True for the module-level or built-in name)
SCOPES = [
    ("def f(xs):\n    return count(xs)\n", [True]),
    ("def f():\n    global count\n    count = 1\n", [True, True]),
    ("def f(count):\n    return count\n", [False, False]),
    ("def f(a: int = 1, *count): return count\n", [False, False]),
    ("def f(a, count: int): return count\n", [False, False]),
    ("def f(a, count=1): return count\n", [False, False]),
    ("def f(a=count): pass\n", [True]),
    ("def f(a: count): pass\n", [True]),
    ("def f(a: count = 1): pass\n", [True]),
    ("def f() -> count: pass\n", [True]),
    ("def f(count) -> count: pass\n", [False, True]),
    ("def f(): return [count for count in count]\n", [False, False, True]),
    ("def f(xs): return [count for x in xs for count in count]\n", [False, False, False]),
    ("def f(count=count): return count\n", [False, True, False]),
    ("def f():\n    count = 1\n    def g(): return count\n", [False, False]),
    ("def f():\n    count = 1\n    def g():\n        nonlocal count\n        count = 2\n", [False] * 3),
    ("def f():\n    global count\n    def g(): return count\n", [True, True]),
    ("def f():\n    def g(): return count\n", [True]),
    ("def f():\n    def count(): pass\n    count()\n", [False, False]),
    ("def f():\n    import count\n    count()\n", [False, False]),
    ("def f():\n    from m import x as count\n    count()\n", [False, False]),
    ("class C:\n    count = 1\n    x = count\n    def m(self): return count\n", [False, False, True]),
    ("def f(xs): return [count for count in xs]\n", [False, False]),
    ("def f(xs): return [x for x in count]\n", [True]),
    ("def f(xs):\n    [count for count in xs]\n    return count\n", [False, False, True]),
    ("def f(xs): return [y for x in xs for y in count]\n", [True]),
    ("def f(xs):\n    [(count := x) for x in xs]\n    return count\n", [False, False]),
    ("def f():\n    for a, (b, count) in x: pass\n    return count\n", [False, False]),
    ("def f():\n    with x as (a, count): pass\n    return count\n", [False, False]),
    ("def f():\n    try: pass\n    except E as count: pass\n", [False]),
    ("def f():\n    count += 1\n", [False]),
    ("def f():\n    count.x = 1\n    count[0] = 1\n", [True, True]),
    ("f = lambda count: count\n", [False, False]),
    ("f = lambda x=count: count\n", [True, True]),
    ("def f(v):\n    match v:\n        case count: return count\n", [False, False]),
    ("def f(v):\n    match v:\n        case count(): pass\n", [True]),
    ("def f(v):\n    match v:\n        case [a, *count]: pass\n        case P() as count: pass\n", [False, False]),
    ("count = 1\n", [True]),
]


def test_a_python_name_is_resolved_in_the_scope_python_would_use():
    wrong = [
        (text, [o.module_name for o in occurrences(text, "python", "count")], want)
        for text, want in SCOPES
        if [o.module_name for o in occurrences(text, "python", "count")] != want
    ]
    assert not wrong, wrong


def test_the_scope_table_agrees_with_pythons_own():
    """The table above is typed by hand, so Python's compiler checks it."""
    import symtable

    def means_module(table):
        out = [
            s.is_global() or table.get_type() == "module"
            for s in table.get_symbols() if s.get_name() == "count"
        ]
        return out + [x for child in table.get_children() for x in means_module(child)]

    for text, want in SCOPES:
        got = means_module(symtable.symtable(text, "t", "exec"))
        # Python 3.12 folds a comprehension into the function around it, and the
        # local there goes unlisted, so only "does any scope" is compared.
        assert any(got) == any(want), (text, got, want)


@pytest.mark.parametrize(
    "files",
    [
        {"util.py": UTIL + "\ndef size(xs):\n    return len(xs)\n"},
        {"util.py": UTIL + "\ndef size(xs):\n    global len\n    len = 1\n"},
        {"util.py": "from m import *\n\n" + UTIL + "\ndef size(xs):\n    return len(xs)\n"},
        {"util.py": UTIL, "consumer.py": IMPORT + "def size(xs):\n    return len(xs)\n"},
        {"util.py": UTIL, "consumer.py": "from util import *\ndef size(xs):\n    return len(xs)\n"},
        {"util.py": "def helper(xs):\n    return len(xs)\n"},
    ],
    ids=["builtin", "global", "star_name", "importer", "star_importer", "own_body"],
)
def test_a_function_that_means_the_new_name_at_module_level_is_a_conflict(tmp_path, files):
    r = _rename(tmp_path, files, "helper", "len")
    assert r["safe"] is None and _in_use(r), r


@pytest.mark.parametrize(
    "consumer",
    [
        "import util\nlen = 3\ndef size(xs):\n    return len(xs), util.helper()\n",
        "from util import helper as h\nlen = 3\ndef size(xs):\n    return len(xs), h()\n",
        "def go():\n    from util import helper\n    return helper()\n\ndef size(xs):\n    return len(xs)\n",
        IMPORT + "def size(len):\n    return [len for x in len]\n",
    ],
    ids=["qualified", "aliased", "imported_in_a_function", "bound_there"],
)
def test_a_file_the_new_name_never_enters_is_no_conflict(tmp_path, consumer):
    r = _rename(tmp_path, {"util.py": UTIL, "consumer.py": consumer}, "helper", "len")
    assert r["safe"] is True, r


# --- a method --------------------------------------------------------------

MEMBER_HITS = {
    "python_self": ("s.py", "class Store:\n    def load(self):\n        return self.count\n"),
    "python_cls": ("s.py", "class Store:\n    def load(cls):\n        return cls.count\n"),
    "python_class_name": ("s.py", "class Store:\n    def load(self):\n        return Store.count\n"),
    "python_super": ("s.py", "class Store(Base):\n    def load(self):\n        return super().count\n"),
    "python_class_body": ("s.py", "class Store:\n    for count in range(3): pass\n    def load(self): pass\n"),
    "javascript_this": ("s.js", "class Store {\n  load() { return this.count; }\n}\n"),
    "javascript_unnamed": ("s.js", "const Store = class {\n  load() { return this.count; }\n};\n"),
    "typescript_this": ("s.ts", "class Store {\n  load() { return this.count; }\n}\n"),
    "ruby_self": ("s.rb", "class Store\n  def load\n    self.count\n  end\nend\n"),
    "ruby_ivar": ("s.rb", "class Store\n  def load\n    @count\n  end\nend\n"),
    "go_receiver": ("s.go", "package p\ntype Store struct{ Base }\nfunc (s *Store) load() int { return s.count }\n"),
    "rust_self": ("s.rs", "struct Store;\nimpl Store {\n  fn load(&self) -> u8 { self.count }\n}\n"),
}

MEMBER_MISSES = {
    "python_other": ("s.py", "class Store:\n    def load(self, trip):\n        return trip.count\n"),
    "python_local": ("s.py", "class Store:\n    def load(self):\n        count = 1\n        return count\n"),
    "python_other_class": (
        "s.py",
        "class Store:\n    def load(self): pass\nclass Shop:\n    def go(self):\n        return self.count\n",
    ),
    "python_comment": ("s.py", "class Store:\n    # self.count\n    def load(self): pass\n"),
    "javascript_other": ("s.js", "class Store {\n  load(trip) { return trip.count; }\n}\n"),
    "javascript_other_named_expression": (
        "s.js",
        "class Store { load() {} }\nconst Shop = class {\n  go() { return this.count; }\n};\n",
    ),
    "ruby_other": ("s.rb", "class Store\n  def load(trip)\n    trip.count\n  end\nend\n"),
    "go_other": ("s.go", "package p\ntype Store struct{}\nfunc (s *Store) load(t Trip) int { return t.count }\n"),
    "go_other_receiver": (
        "s.go",
        "package p\ntype Store struct{}\nfunc (s *Store) load() {}\nfunc (s *Shop) go2() int { return s.count }\n",
    ),
    "rust_other": ("s.rs", "struct Store;\nimpl Store {\n  fn load(&self, t: Trip) -> u8 { t.count }\n}\n"),
}


@pytest.mark.parametrize("case", MEMBER_HITS)
def test_a_method_meets_a_member_of_its_own_class(tmp_path, case):
    rel, text = MEMBER_HITS[case]
    r = _rename(tmp_path, {rel: text}, "load", "count")
    assert r["safe"] is None and _in_use(r), r


@pytest.mark.parametrize("case", MEMBER_MISSES)
def test_a_method_does_not_meet_a_member_of_anything_else(tmp_path, case):
    rel, text = MEMBER_MISSES[case]
    r = _rename(tmp_path, {rel: text}, "load", "count")
    assert r["safe"] is True, r


def test_a_method_in_a_file_that_does_not_parse_meets_every_match_in_its_class(tmp_path, monkeypatch):
    text = "# count\nclass Store:\n    # count\n    def load(self): pass\n"
    monkeypatch.setattr(_name_nodes, "_parse", lambda *a: None)
    r = _rename(tmp_path, {"s.py": text}, "load", "count")
    assert r["safe"] is None and _in_use(r) == ("s.py", 3), r


def test_a_parameter_property_is_a_member_of_its_class():
    text = "class Store { constructor(private count: number) {} }\n"
    assert [(o.kind, o.class_body) for o in occurrences(text, "typescript", "count")] == [(BARE, "Store")]


def test_a_method_is_not_measured_against_a_class_of_that_name_in_another_file(tmp_path):
    other = "import s\n\nclass Store:\n    def go(self):\n        return self.count\n"
    files = {"s.py": "class Store:\n    def load(self): pass\n", "other.py": other}
    r = _rename(tmp_path, files, "load", "count")
    assert r["safe"] is True and r["checked_files"] == 2, r
