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
