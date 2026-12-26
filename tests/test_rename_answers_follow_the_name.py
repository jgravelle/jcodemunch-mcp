"""A rename answer covers every file that meets the name, however it gets there.

Released 1.108.564 answered `safe: true` over files it had not opened: a use
behind a re-export (`check_rename_safe` read direct importers only), a use two
re-exports away (`plan_refactoring` left the file out of its edits, with no
warning), another file of the same Go package, an imported Go package of the
new name, and a Ruby call with no receiver beside a local of the new name.

`check_rename_safe` and the plan are asked together in every case: they share
one walk, and two walks is how they came to disagree.
"""

import time

import pytest

from jcodemunch_mcp.tools import _name_nodes
from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring


class Answer:
    def __init__(self, check, plan):
        self.check, self.plan = check, plan
        self.safe = check["safe"]
        self.plan_safe = plan["collision_check"]["safe"]
        self.why = (check.get("unresolvable") or {}).get("reason")
        self.plan_why = (plan["collision_check"].get("unresolvable") or {}).get("reason")
        self.edited = {e["file"] for e in plan["edits"]}


@pytest.fixture
def ask(tmp_path):
    def _ask(files, symbol="helper", new="compute", depth=2):
        root, store = tmp_path / "p", str(tmp_path / "s")
        for name, body in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(body, encoding="utf-8")
        done = index_folder(str(root), use_ai_summaries=False, storage_path=store)
        assert done["success"], done
        check = check_rename_safe(done["repo"], symbol, new, storage_path=store)
        assert "error" not in check, check
        plan = plan_refactoring(
            done["repo"], symbol, "rename", new_name=new, depth=depth, storage_path=store
        )
        return Answer(check, plan)

    return _ask


# ── Re-exports ─────────────────────────────────────────────────────────────

PY = "def helper():\n    return 1\n"
JS = "export function helper() { return 1; }\n"
CJS = "function helper() { return 1; }\nmodule.exports = { helper };\n"
CJS_ID = "a/b/c.js::helper#function"

PY_APP = "from pkg import helper\n\n{taken}\n\ndef run():\n    return helper()\n"
JS_APP = "import {{ helper }} from './a/index.js';\n\n{taken}\n\nexport function run() {{ return helper(); }}\n"
CJS_APP = "const {{ helper }} = require('./a');\n\n{taken}\n\nfunction run() {{ return helper(); }}\n"

CHAINS = {
    "py one": ({"pkg/__init__.py": "from .core import helper\n", "pkg/core.py": PY}, "helper"),
    "py two": (
        {"pkg/__init__.py": "from .sub import helper\n", "pkg/sub/__init__.py": "from .core import helper\n",
         "pkg/sub/core.py": PY}, "helper"),
    "py four": (
        {"pkg/__init__.py": "from .a import helper\n", "pkg/a.py": "from .b import helper\n",
         "pkg/b.py": "from .c import helper\n", "pkg/c.py": "from .core import helper\n",
         "pkg/core.py": PY}, "helper"),
    "py star": (
        {"pkg/__init__.py": "from .sub import *\n", "pkg/sub/__init__.py": "from .core import *\n",
         "pkg/sub/core.py": PY}, "helper"),
    "py fallback": (
        {"pkg/__init__.py": "from .sub import helper\n",
         "pkg/sub/__init__.py": "try:\n    from .core import helper\nexcept ImportError:\n    helper = None\n",
         "pkg/sub/core.py": PY}, "helper"),
    "js one": ({"a/index.js": "export { helper } from './c.js';\n", "a/c.js": JS}, "helper"),
    "js two": (
        {"a/index.js": "export { helper } from './b/index.js';\n",
         "a/b/index.js": "export { helper } from './c.js';\n", "a/b/c.js": JS}, "helper"),
    "js star": (
        {"a/index.js": "export * from './b/index.js';\n", "a/b/index.js": "export * from './c.js';\n",
         "a/b/c.js": JS}, "helper"),
    "js import then export": (
        {"a/index.js": "import { helper } from './b/index.js';\nexport { helper };\n",
         "a/b/index.js": "import { helper } from './c.js';\nexport { helper };\n", "a/b/c.js": JS}, "helper"),
    "cjs whole module": (
        {"a/index.js": "module.exports = require('./b');\n", "a/b/index.js": "module.exports = require('./c');\n",
         "a/b/c.js": CJS}, CJS_ID),
    "cjs spread": (
        {"a/index.js": "module.exports = { ...require('./b') };\n",
         "a/b/index.js": "const c = require('./c');\nmodule.exports = { ...c, other: 1 };\n", "a/b/c.js": CJS}, CJS_ID),
}


def _app(chain, taken):
    if chain.startswith("py"):
        return "app.py", PY_APP.format(taken=taken[0])
    template = CJS_APP if chain.startswith("cjs") else JS_APP
    return "app.js", template.format(taken=taken[1])


@pytest.mark.parametrize("chain", CHAINS)
def test_a_name_taken_behind_a_chain_is_never_safe(ask, chain):
    files, symbol = CHAINS[chain]
    for taken in (
        ("def compute():\n    return 2", "function compute() { return 2; }"),
        ("compute = 7", "const compute = 7;"),
    ):
        app, body = _app(chain, taken)
        got = ask({**files, app: body}, symbol)
        assert got.safe is not True and got.plan_safe is not True, (taken, got.check)
        named = [c["file"] for c in got.check["conflicts"]] + [(got.check.get("unresolvable") or {}).get("file")]
        assert app in named, got.check


@pytest.mark.parametrize("chain", CHAINS)
def test_a_free_name_stays_safe_and_every_file_is_edited(ask, chain):
    files, symbol = CHAINS[chain]
    app, body = _app(chain, ("", ""))
    for depth in (1, 3):
        got = ask({**files, app: body}, symbol, "brand_new", depth)
        assert got.safe is True and got.plan_safe is True, got.check
        writes = {f for f, t in {**files, app: body}.items() if "helper" in t}
        assert got.edited == writes, (depth, got.edited)


def test_a_module_held_by_name_carries_the_name(ask):
    core = {"pkg/sub/__init__.py": "from .core import helper\n", "pkg/sub/core.py": PY}
    for init, use in (
        ("from .sub import helper\n", "import pkg\n\npkg.helper()\n"),
        ("from .sub import helper\n", "import pkg as p\n\np.helper()\n"),
        ("from . import sub\n", "import pkg\n\npkg.sub.helper()\n"),
        ("from . import sub as s\n", "from pkg import s\n\ns.helper()\n"),
    ):
        got = ask({**core, "pkg/__init__.py": init, "app.py": use}, "helper", "brand_new", 1)
        assert "app.py" in got.edited, (init, use, got.edited)


def test_a_name_beside_a_qualified_use_is_no_clash(ask):
    chain = {"a/b/index.js": "export { helper } from './c.js';\n", "a/b/c.js": JS}
    app = "import * as b from './b/index.js';\n\nexport function compute() { return b.helper(); }\n"
    got = ask({**chain, "a/app.js": app})
    # The plan counts every name in an importer two hops away, and did before.
    assert got.safe is True, got.check
    assert "a/app.js" in got.edited
    star = "export * from './b/index.js';\n\nexport function compute() { return 1; }\n"
    got = ask({**chain, "a/b/index.js": "export * from './c.js';\n", "a/app.js": star,
               "main.js": "import { helper } from './a/app.js';\n\nhelper();\n"})
    assert got.safe is False and got.plan_safe is False, got.check


def test_a_function_inside_a_method_is_met_nowhere_else(ask):
    got = ask({
        "pkg/__init__.py": "from .sub import A\n",
        "pkg/sub/__init__.py": "from .core import A\n",
        "pkg/sub/core.py": "class A:\n    def run(self):\n        def helper():\n            return 1\n        return helper()\n",
        "app.py": "from pkg import A\n\n\ndef compute():\n    return A().run()\n",
    })
    assert got.safe is True and got.edited == {"pkg/sub/core.py"}, got.check


def test_a_javascript_namespace_carries_the_name(ask):
    got = ask({
        "a/index.js": "export * as ns from './b/index.js';\n",
        "a/b/index.js": "export { helper } from './c.js';\n",
        "a/b/c.js": JS,
        "app.js": "import { ns } from './a/index.js';\n\nns.helper();\n",
    }, "helper", "brand_new")
    assert "app.js" in got.edited


def test_a_method_is_edited_behind_its_re_exported_class(ask):
    got = ask({
        "pkg/__init__.py": "from .sub import A\n",
        "pkg/sub/__init__.py": "from .core import A\n",
        "pkg/sub/core.py": "class A:\n    def helper(self):\n        return 1\n",
        "app.py": "from pkg import A\n\nA().helper()\n",
    })
    assert got.edited == {"pkg/sub/core.py", "app.py"}


@pytest.mark.parametrize("files, symbol", [
    ({"pkg/__init__.py": "import importlib\n\n_LAZY = {'helper': '.core'}\n\n\ndef __getattr__(name):\n"
                         "    return getattr(importlib.import_module(_LAZY[name], __name__), name)\n",
      "pkg/core.py": PY, "app.py": PY_APP.format(taken="")}, "helper"),
    ({"a/index.js": "const fs = require('fs');\nfs.readdirSync(__dirname).forEach((f) => {\n"
                    "  Object.assign(exports, require('./' + f));\n});\n",
      "a/c.js": CJS, "app.js": CJS_APP.format(taken="")}, "a/c.js::helper#function"),
], ids=["module __getattr__", "directory scan"])
def test_a_chain_that_cannot_be_read_is_undecided_and_says_so(ask, files, symbol):
    got = ask(files, symbol, "brand_new")
    assert (got.safe, got.why) == (None, "reexport_not_followed"), got.check
    assert (got.plan_safe, got.plan_why) == (None, "reexport_not_followed")
    assert got.plan["affected_files_unresolvable"]["reason"] == "reexport_not_followed"
    assert got.check["unresolvable"]["file"].startswith("app.")


@pytest.mark.parametrize("other", [
    {"pkg/other.py": "def helper():\n    return 2\n", "app.py": "from pkg.other import helper\n\ncompute = helper()\n"},
    {"pkg/other.py": "from outside import helper\n", "app.py": "from pkg.other import helper\n\ncompute = helper()\n"},
    {"pkg/other.py": "from .core import helper as _h\n\n\ndef wrap():\n    return _h()\n",
     "app.py": "from pkg.other import wrap\n\ncompute = wrap()\n"},
], ids=["another definition", "another library", "wrapped"])
def test_a_file_that_never_takes_this_name_is_not_asked(ask, other):
    files = {"pkg/__init__.py": "", "pkg/core.py": PY, "m.py": "from pkg.core import helper\n\nhelper()\n", **other}
    got = ask(files, "pkg/core.py::helper#function")
    assert got.safe is True, got.check
    assert "app.py" not in got.edited


# ── Go ─────────────────────────────────────────────────────────────────────

ORDER = "package main\n\nfunc order(x []int) {}\n"


def _go(ask, files, new, symbol="order"):
    return ask({"go.mod": "module m\n\ngo 1.21\n", **files}, symbol, new)


def test_a_go_function_used_in_another_file_of_its_package_is_edited_there(ask):
    got = _go(ask, {"a.go": ORDER, "b.go": "package main\n\nfunc main() { order(nil) }\n"}, "rank")
    assert got.safe is True and got.edited == {"a.go", "b.go"}


def test_a_go_edit_leaves_another_things_member_alone(ask):
    got = _go(ask, {
        "a.go": "package main\n\nfunc Order() {}\n",
        "b.go": 'package main\n\nimport "m/cfg"\n\nfunc main() {\n\tprintln(cfg.X.Order)\n\tOrder()\n}\n',
        "cfg/cfg.go": "package cfg\n\ntype T struct{ Order int }\n\nvar X T\n",
    }, "Rank", "a.go::Order#function")
    blocks = [b for e in got.plan["edits"] if e["file"] == "b.go" for b in e["blocks"]]
    assert [b["new_text"].strip() for b in blocks] == ["Rank()"], blocks


@pytest.mark.parametrize("path, new", [
    ("sort", "sort"), ("math/rand/v2", "rand"), ("gopkg.in/yaml.v3", "yaml"),
    ("github.com/x/go-odd", "odd"), ("github.com/x/unlike", "odd"),
])
def test_a_go_name_an_import_already_has_is_undecided(ask, path, new):
    use = f'package main\n\nimport "{path}"\n\nfunc main() {{ {new}.Do(1) }}\n'
    for files in ({"a.go": use + "\nfunc order(x []int) {}\n"}, {"a.go": ORDER, "b.go": use}):
        got = _go(ask, files, new)
        assert (got.safe, got.why) == (None, "name_in_use"), (path, got.check)
        assert got.plan_safe is None


def test_a_go_function_of_the_new_name_in_the_package_is_a_conflict(ask):
    got = _go(ask, {"a.go": ORDER, "b.go": "package main\n\nfunc rank() {}\n\nfunc main() { order(nil) }\n"}, "rank")
    assert got.safe is False and got.plan_safe is False


@pytest.mark.parametrize("b", [
    'package main\n\nimport "math/rand"\n\nfunc main() { order(nil); rand.Int() }\n',
    'package main\n\nimport s "sort"\n\nfunc main() { order(nil); s.Ints(nil) }\n',
    "package main\n\ntype T struct{}\n\nfunc (t T) sort() {}\n\nfunc main() { order(nil) }\n",
    "package main\n\ntype T struct{ X int }\n\nfunc main() { order(nil) }\n\nfunc f(sort T) int { return sort.X }\n",
    "package main_test\n\nfunc sort() {}\n",
], ids=["another package", "alias", "a method", "a parameter elsewhere", "another package clause"])
def test_a_go_name_nothing_in_the_package_takes_stays_safe(ask, b):
    got = _go(ask, {"a.go": ORDER, "b.go": b}, "sort")
    assert got.safe is True and got.plan_safe is True, got.check


def test_a_go_method_does_not_meet_an_import(ask):
    got = _go(ask, {
        "a.go": 'package main\n\nimport "sort"\n\ntype T struct{}\n\nfunc (t T) order() { sort.Ints(nil) }\n',
    }, "sort", "order")
    assert got.safe is True, got.check


# ── Ruby ───────────────────────────────────────────────────────────────────

def _ruby(ask, run):
    return ask({"a.rb": f"class A\n  def helper\n    1\n  end\n\n{run}\nend\n"})


@pytest.mark.parametrize("run", [
    "  def run\n    compute = 5\n    helper + compute\n  end",
    "  def run(compute)\n    helper + compute\n  end",
    "  def run(compute: 1)\n    helper + compute\n  end",
    "  def run(xs)\n    xs.map { |compute| helper + compute }\n  end",
    "  def run\n    a, compute = 1, 2\n    helper + compute\n  end",
    "  def run\n    compute\n  end",
], ids=["local", "parameter", "keyword", "block", "pair", "call answered by another method"])
def test_a_bare_ruby_call_that_would_read_something_else_is_undecided(ask, run):
    got = _ruby(ask, run)
    assert (got.safe, got.why) == (None, "name_in_use"), got.check
    assert got.plan_safe is None


@pytest.mark.parametrize("run", [
    "  def run\n    compute = 5\n    compute + 1\n  end\n\n  def go\n    helper\n  end",
    "  def run\n    compute = 5\n    self.helper + compute\n  end",
    "  def run\n    puts(:compute)\n    helper\n  end",
    "  def run\n    other(compute: 1)\n    helper\n  end",
    "  def run(x)\n    x.compute\n    helper\n  end",
], ids=["a local elsewhere", "a call on self", "a symbol", "a key", "another object"])
def test_a_ruby_name_the_call_does_not_meet_stays_safe(ask, run):
    got = _ruby(ask, run)
    assert got.safe is True and got.plan_safe is True, got.check


M = "module M\n  def helper\n    1\n  end\nend\n"
CLASH = "  def run\n    compute = 5\n    helper + compute\n  end\n"
FREE = "  def run\n    helper\n    self.helper\n    helper(1)\n  end\n"
TAKERS = {
    "include": {"b.rb": "class B\n  include M\n\n{run}end\n"},
    "extend, two at once": {"b.rb": "class B\n  extend Other, M\n\n{run}end\n"},
    "prepend with brackets": {"b.rb": "class B\n  prepend(M)\n\n{run}end\n"},
    "a full name": {"b.rb": "class B\n  include ::M\n\n{run}end\n"},
    "beside it in the same module": {
        "m.rb": f"module Deep\n{M}end\n", "b.rb": "module Deep\n  class B\n    include M\n{run}  end\nend\n"},
    "from outside": {"b.rb": "class B\n{run}end\n", "c.rb": "B.include M\n"},
    "sent": {"b.rb": "class B\n{run}end\n", "c.rb": "B.send(:include, M)\n"},
    "a subclass of a taker": {"c.rb": "class C\n  include M\nend\n", "b.rb": "class B < C\n{run}end\n"},
    "opened again": {"b.rb": "module M\n{run}end\n"},
}


@pytest.mark.parametrize("how", TAKERS)
def test_a_ruby_method_is_met_in_every_class_that_has_it(ask, how):
    for run, safe in ((CLASH, None), (FREE, True)):
        got = ask({"m.rb": M, **{f: t.replace("{run}", run) for f, t in TAKERS[how].items()}})
        assert (got.safe, got.plan_safe) == (safe, safe), (run, got.check)
        assert got.edited == {"m.rb", "b.rb"}, (run, got.edited)
        if safe is None:
            assert (got.why, got.check["unresolvable"]["file"]) == ("name_in_use", "b.rb")
    text = FREE
    for block in next(e["blocks"] for e in got.plan["edits"] if e["file"] == "b.rb"):
        old, new = (block[k].replace("\r\n", "\n") for k in ("old_text", "new_text"))
        assert old in text, (block, text)
        text = text.replace(old, new, 1)
    assert text == FREE.replace("helper", "compute")


@pytest.mark.parametrize("b", [
    "class B\n{run}end\n",
    "class B\n  include Other\n\n{run}end\n",
    "class B\n  include M\n\n  def helper\n    2\n  end\n\n{run}end\n",
    "class C\n  include M\nend\n\nclass B\n{run}end\n",
    "module X\n  module M\n  end\n\n  class B\n    include M\n{run}  end\nend\n",
    "class C\n  include M\n\n  def helper\n    2\n  end\nend\n\nclass B < C\n{run}end\n",
    "class C\n  include M\n\n  class B\n{run}  end\nend\n",
], ids=["no relation", "another module", "a method of its own", "the class beside it", "a nearer module of that name",
        "the parent's own", "a class inside the taker"])
def test_a_ruby_class_without_the_method_is_not_asked(ask, b):
    got = ask({"m.rb": M, "b.rb": b.replace("{run}", CLASH)}, "m.rb::M.helper#method")
    assert got.safe is True and got.plan_safe is True, got.check
    assert got.edited == {"m.rb"}


def test_a_ruby_call_on_something_else_is_not_edited(ask):
    b = "class B\n  include M\n\n  def run(x)\n    x.helper\n    helper?\n    self.helper?\n    helper\n  end\nend\n"
    got = ask({"m.rb": M, "b.rb": b}, "m.rb::M.helper#method")
    blocks = next(e["blocks"] for e in got.plan["edits"] if e["file"] == "b.rb")
    assert len(blocks) == 1 and blocks[0]["new_text"].splitlines()[-1].strip() in ("compute", "end"), blocks


def test_a_subclass_in_the_same_file_is_asked_too(ask):
    got = ask({"a.rb": f"class A\n  def helper\n    1\n  end\nend\n\nclass B < A\n{CLASH}end\n"})
    assert (got.safe, got.why, got.plan_safe) == (None, "name_in_use", None)


def test_a_go_method_used_in_another_file_is_named_not_edited(ask):
    files = {"a.go": "package main\n\ntype T struct{}\n\nfunc (t T) Order() {}\n",
             "b.go": "package main\n\nfunc f(t T, o Other) {\n\tt.Order()\n\to.Order()\n}\n",
             "c.go": "package main\n\nfunc g() {}\n"}
    got = _go(ask, files, "Rank", "a.go::T.Order#method")
    assert got.edited == {"a.go"}
    named = [w for w in got.plan["warnings"] if w["reason"] == "method_uses_not_followed"]
    assert [(w["files"], w["files_total"]) for w in named] == [(["b.go"], 1)]


def test_each_go_file_keeps_its_own_init(ask):
    init = "package main\n\nfunc init() {}\n"
    assert _go(ask, {"a.go": init, "b.go": init}, "setup", "a.go::init#function").edited == {"a.go"}


# ── The signature plan lists calls from the same files ─────────────────────

@pytest.mark.parametrize("files, signature, wanted", [
    ({**CHAINS["py four"][0], "app.py": PY_APP.format(taken="")}, "helper(a)", {"app.py"}),
    ({"go.mod": "module m\n", "a.go": "package main\n\nfunc helper() {}\n",
      "b.go": 'package main\n\nimport "m/cfg"\n\nfunc main() {\n\tcfg.helper()\n\thelper()\n}\n'},
     "func helper(a int)", {"b.go"}),
    ({"m.rb": M, "b.rb": "class B\n  include M\n\n  def run\n    helper(1)\n  end\nend\n"}, "helper(a)", {"b.rb"}),
], ids=["re-exports", "go package", "ruby module"])
def test_a_signature_plan_lists_the_calls_no_import_leads_to(tmp_path, files, signature, wanted):
    root, store = tmp_path / "p", str(tmp_path / "s")
    for name, body in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")
    repo = index_folder(str(root), use_ai_summaries=False, storage_path=store)["repo"]
    plan = plan_refactoring(repo, "helper", "signature", new_signature=signature, storage_path=store)
    assert [c["file"] for c in plan["call_sites"]] == sorted(wanted), plan


# ── Speed, with the answers unchanged ──────────────────────────────────────

def _by_children(node):
    parent = node.parent
    if parent is None:
        return None
    for i, child in enumerate(parent.children):
        if child.id == node.id:
            return parent.field_name_for_child(i)
    return None


@pytest.mark.parametrize("language, text", [
    ("python", "from m import (a, compute as b, compute)\nf(compute, k=compute)\nx, compute = 1, {compute: 2}\n"
               "def g(compute, y=compute, *compute): return [compute for compute in compute]\n"),
    ("javascript", "import { compute as c } from './x';\nconst { compute, d: compute } = f(compute, () => compute);\n"),
    ("typescript", "class A { constructor(private compute: number) { this.compute = compute; } }\n"),
    ("go", "package a\n\nimport compute \"x\"\n\nfunc (c T) f(compute int) { compute := T{compute: 1, d: compute} }\n"),
    ("ruby", "def f(compute, k: compute)\n  compute, d = 1, compute\n  g(compute: 1) { |compute| compute }\nend\n"),
    ("rust", "use a::{compute as c, compute};\nfn f(compute: i32) { let compute = T { compute, d: compute }; }\n"),
])
def test_the_field_of_a_node_is_what_a_walk_over_its_siblings_says(language, text):
    stack, asked = [_name_nodes._parse(text, language)], 0
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        assert _name_nodes._field_of(node) == _by_children(node), (node.type, node.text)
        asked += 1
    assert asked > 20


N = 60_000
HOSTILE = {
    "one long word": ("js", "a" * 5 * N + "\nrequire import("),
    "imports with no end": ("js", "import a, " * N + "from"),
    "names with no end": ("js", "import * as ns from './c.js';\n{" + "helper, " * N + "ns.helper"),
    "assigns with no end": ("js", "Object.assign(exports, " * N),
    "blank lines": ("py", "from core import *\n" + "\n" * 5 * N + "helper"),
    "blank lines in go": ("go", "package main\n" + "\n" * 5 * N + "func main() { helper(); compute.X() }\n"),
    "ruby mix-ins": ("rb", "class B\n" + "  include M\n" * (N // 4) + "end\n"),
    "ruby classes": ("rb", "class B < M\nend\n" * (N // 20)),
}


@pytest.mark.parametrize("shape", HOSTILE)
def test_no_file_can_make_the_walk_slow(shape):
    from types import SimpleNamespace

    from jcodemunch_mcp.tools import _rename_reach as reach

    ext, text = HOSTILE[shape]
    language = {"js": "javascript", "py": "python", "go": "go", "rb": "ruby"}[ext]
    home, other = f"c.{ext}" if ext == "js" else f"core.{ext}", f"b.{ext}"
    files = {home: "package main\n", other: text}
    cls = [{"id": "m", "name": "M", "kind": "class", "file": home, "line": 1, "end_line": 3}]
    if ext == "rb":
        cls += [{"id": str(n), "name": "B", "kind": "class", "file": other, "line": n, "end_line": n + 1}
                for n in range(1, text.count("class B") * 2, 2)]
    sym = {"id": "h", "name": "helper", "kind": "function", "file": home, "language": language}
    if ext == "rb":
        sym.update(kind="method", parent="m")
    specifier = "./c.js" if ext == "js" else "core"
    index = SimpleNamespace(
        source_files=list(files), file_languages=dict.fromkeys(files, language), symbols=[sym, *cls],
        imports={other: [{"specifier": specifier, "names": []}]}, alias_map={}, psr4_map=None,
        get_symbol={s["id"]: s for s in (sym, *cls)}.get,
    )
    began = time.perf_counter()
    reach.rename_reach(index, sym, files.get)
    reach.ruby_class_spans(index, sym, files.get)
    if ext == "go":
        _name_nodes.go_package_use(text, "compute")
    assert time.perf_counter() - began < 5


def test_a_long_list_of_one_name_is_not_quadratic():
    def seconds(count):
        text = "X = [\n" + "    compute,\n" * count + "]\n"
        best = 9e9
        for _ in range(3):
            began = time.perf_counter()
            assert len(_name_nodes.occurrences(text, "python", "compute")) == count
            best = min(best, time.perf_counter() - began)
        return best

    # Twice the text four times over: 8 in a straight line, 64 squared.
    assert seconds(8000) < 24 * max(seconds(1000), 0.002)
