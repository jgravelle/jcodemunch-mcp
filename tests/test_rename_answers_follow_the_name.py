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

from jcodemunch_mcp.tools import _name_nodes, _ruby_reach
from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")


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


@pytest.mark.usefixtures("the_disk_confirms")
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


@pytest.mark.usefixtures("the_disk_confirms")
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


@pytest.mark.usefixtures("the_disk_confirms")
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


@pytest.mark.usefixtures("the_disk_confirms")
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
    "include, two at once": {"b.rb": "class B\n  include Other, M\n\n{run}end\n"},
    "prepend with brackets": {"b.rb": "class B\n  prepend(M)\n\n{run}end\n"},
    "a full name": {"b.rb": "class B\n  include ::M\n\n{run}end\n"},
    "beside it in the same module": {
        "m.rb": f"module Deep\n{M}end\n", "b.rb": "module Deep\n  class B\n    include M\n{run}  end\nend\n"},
    "from outside": {"b.rb": "class B\n{run}end\n", "c.rb": "B.include M\n"},
    "sent": {"b.rb": "class B\n{run}end\n", "c.rb": "B.send(:include, M)\n"},
    "a subclass of a taker": {"c.rb": "class C\n  include M\nend\n", "b.rb": "class B < C\n{run}end\n"},
    "opened again": {"b.rb": "module M\n{run}end\n"},
}


@pytest.mark.usefixtures("the_disk_confirms")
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
    "class C\n  include M\nend\n\nclass B\n{run}end\n",
    "module X\n  module M\n  end\n\n  class B\n    include M\n{run}  end\nend\n",
    "class C\n  include M\n\n  class B\n{run}  end\nend\n",
], ids=["no relation", "another module", "the class beside it", "a nearer module of that name",
        "a class inside the taker"])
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
    assert [(w["places"], w["files_total"]) for w in named] == [(["b.go:4"], 1)]


def test_each_go_file_keeps_its_own_init(ask):
    init = "package main\n\nfunc init() {}\n"
    assert _go(ask, {"a.go": init, "b.go": init}, "setup", "a.go::init#function").edited == {"a.go"}


# ── An edit is a place, never a line ───────────────────────────────────────

def _planned(got, files, path):
    text = files[path]
    for block in next((e["blocks"] for e in got.plan["edits"] if e["file"] == path), ()):
        old, new = (block[k].replace("\r\n", "\n") for k in ("old_text", "new_text"))
        assert old in text, (block, text)
        text = text.replace(old, new, 1)
    return text


def _warned(got):
    return {w["reason"]: w["places"] for w in got.plan["warnings"] if "places" in w}


ORDERS = {"go.mod": "module m\n\ngo 1.21\n", "a.go": "package main\n\nfunc Order() int { return 1 }\n"}


@pytest.mark.parametrize("line, wanted, unsure", [
    ("\tuse(T{Order: Order()})", "\tuse(T{Order: Rank()})", True),
    ("\tuse(cfg.T{Order: Order()})", "\tuse(cfg.T{Order: Rank()})", True),
    ("\tuse([]T{{Order: Order()}})", "\tuse([]T{{Order: Rank()}})", True),
    ("\tuse(map[int]int{Order(): 1})", "\tuse(map[int]int{Rank(): 1})", False),
    ("\tuse(Here{Order: Order()})", "\tuse(Here{Order: Rank()})", False),
    ("\tt.Order = Order()", "\tt.Order = Rank()", False),
    ('\tuse("Order", Order())', '\tuse("Order", Rank())', False),
], ids=["a type of another file", "a type of another package", "a list of them", "a map", "a struct here", "a field", "a string"])
def test_a_go_edit_leaves_the_rest_of_its_line_alone(ask, line, wanted, unsure):
    files = {**ORDERS, "t.go": "package main\n\ntype T struct{ Order int }\n",
             "b.go": f"package main\n\ntype Here struct{{ Order int }}\n\nfunc main() {{\n{line}\n}}\n"}
    got = ask(files, "a.go::Order#function", "Rank")
    assert _planned(got, files, "b.go") == files["b.go"].replace(line, wanted)
    assert _warned(got) == ({"uses_not_certain": ["b.go:6"]} if unsure else {})


FAR = {"pkg/__init__.py": "from .b import helper\n", "pkg/b.py": "from .c import helper\n",
       "pkg/c.py": "from .core import helper\n", "pkg/core.py": PY}
FAR_JS = {"a/i.js": "export * from './h.js';\n", "a/h.js": "export * from './c.js';\n", "a/c.js": JS,
          "a/index.js": "export * from './i.js';\n"}


@pytest.mark.parametrize("app, wanted, unsure", [
    ("from pkg import helper as h\n\n\ndef helper():\n    return 2\n\n\nh() + helper()\n",
     "from pkg import compute as h\n\n\ndef helper():\n    return 2\n\n\nh() + helper()\n", False),
    ("from pkg import helper\nargs = read()\nrun(args.helper, helper())\n",
     "from pkg import compute\nargs = read()\nrun(args.helper, compute())\n", True),
    ("import pkg as p\nhelper = 3\nrun(p.helper(), helper)\n",
     "import pkg as p\nhelper = 3\nrun(p.compute(), helper)\n", False),
    ("from pkg import helper\n\n\ndef f(helper=0):\n    return helper\n\n\nrun(helper(), f(helper=2))\n",
     "from pkg import compute\n\n\ndef f(helper=0):\n    return helper\n\n\nrun(compute(), f(helper=2))\n", False),
    ("from pkg import helper\n\n\nclass C:\n    helper = 3\n\n    def run(self):\n        return helper()\n",
     "from pkg import compute\n\n\nclass C:\n    helper = 3\n\n    def run(self):\n        return compute()\n", False),
    ("def f():\n    from pkg import helper\n    return helper()\n\n\ndef g(helper):\n    return helper\n",
     "def f():\n    from pkg import compute\n    return compute()\n\n\ndef g(helper):\n    return helper\n", False),
    ("try:\n    from pkg import helper\nexcept ImportError:\n    from other import helper\nhelper()\n",
     "try:\n    from pkg import compute\nexcept ImportError:\n    from other import helper\ncompute()\n", True),
    ("import pkg\n\n\ndef f(pkg):\n    return pkg.helper\n\n\npkg.helper()\n",
     "import pkg\n\n\ndef f(pkg):\n    return pkg.helper\n\n\npkg.compute()\n", True),
    ("import pkg\nq = pkg\npkg.helper()\nq.helper()\n", "import pkg\nq = pkg\npkg.compute()\nq.helper()\n", True),
    ("from pkg import *\nhelper()\n\n\ndef g(helper):\n    return helper\n",
     "from pkg import *\ncompute()\n\n\ndef g(helper):\n    return helper\n", False),
    ("import pkg\nn, helper = 1, pkg.helper\nhelper()\n", "import pkg\nn, compute = 1, pkg.compute\ncompute()\n", False),
    ("from pkg import helper\n\n\ndef f():\n    global helper\n    helper = 2\n",
     "from pkg import compute\n\n\ndef f():\n    global compute\n    compute = 2\n", False),
    ("from pkg import helper\n\n\ndef o():\n    helper = 1\n\n    def f():\n        global helper\n        run(helper)\n",
     "from pkg import compute\n\n\ndef o():\n    helper = 1\n\n    def f():\n        global compute\n        run(compute)\n", False),
    ("def o():\n    from pkg import helper\n\n    def f():\n        nonlocal helper\n        helper = 2\n    return helper\n",
     "def o():\n    from pkg import compute\n\n    def f():\n        nonlocal compute\n        compute = 2\n    return compute\n", False),
    ("import pkg\na, helper = pkg.helper, *rest, 1\nhelper()\n", "import pkg\na, helper = pkg.compute, *rest, 1\nhelper()\n", True),
    ("import pkg\nhelper = wrap(pkg.helper)\nhelper()\n", "import pkg\nhelper = wrap(pkg.compute)\nhelper()\n", True),
    ("from pkg import helper\n\n\ndef f(helper):\n    return helper\n\n\ndef g():\n    return helper\n",
     "from pkg import compute\n\n\ndef f(helper):\n    return helper\n\n\ndef g():\n    return compute\n", False),
], ids=["its own beside an alias", "a field on the line", "its own beside the module", "a parameter",
        "a class attribute", "taken in one function", "a second import", "the module's name as a parameter",
        "the module under another name", "a star", "one of two", "global", "global past another binding",
        "a value not read", "two lines alike", "nonlocal", "lists of unequal length"])
def test_a_python_edit_leaves_another_thing_of_the_name_alone(ask, app, wanted, unsure):
    files = {**FAR, "app.py": app}
    got = ask(files, "pkg/core.py::helper#function")
    assert _planned(got, files, "app.py") == wanted
    assert ("uses_not_certain" in _warned(got)) is unsure, got.plan["warnings"]


@pytest.mark.parametrize("app, wanted", [
    ("import { helper } from './a/index.js';\nimport x from 'x';\nx.helper(helper(), { helper: 1 });\n",
     "import { compute } from './a/index.js';\nimport x from 'x';\nx.helper(compute(), { helper: 1 });\n"),
    ("const { helper: h } = require('./a/index.js');\nconst helper = h();\n",
     "const { compute: h } = require('./a/index.js');\nconst helper = h();\n"),
    ("import('./a/index.js').then((m) => m.helper());\n", "import('./a/index.js').then((m) => m.compute());\n"),
    ("require('./a/index.js').helper();\n", "require('./a/index.js').compute();\n"),
    ("import * as ns from './a/index.js';\nns.helper(x.helper);\n",
     "import * as ns from './a/index.js';\nns.compute(x.helper);\n"),
    ("import { helper } from './a/index.js';\nfunction f(helper) { return helper; }\nf(helper);\n",
     "import { compute } from './a/index.js';\nfunction f(helper) { return helper; }\nf(compute);\n"),
    ("const { helper } = require('./a/index.js');\nfunction f(o) { const { helper } = o; return helper; }\nhelper();\n",
     "const { compute } = require('./a/index.js');\nfunction f(o) { const { helper } = o; return helper; }\ncompute();\n"),
    ("import { helper } from './a/index.js';\n{ let helper = 1; run(helper); }\nrun(helper);\n",
     "import { compute } from './a/index.js';\n{ let helper = 1; run(helper); }\nrun(compute);\n"),
    ("import { helper } from './a/index.js';\nfunction f() { if (x) { var helper = 1; } return helper; }\nf(helper);\n",
     "import { compute } from './a/index.js';\nfunction f() { if (x) { var helper = 1; } return helper; }\nf(compute);\n"),
    ("import { helper } from './a/index.js';\nfor (const helper of xs) run(helper);\ntry { helper(); } catch (helper) { run(helper); }\n",
     "import { compute } from './a/index.js';\nfor (const helper of xs) run(helper);\ntry { compute(); } catch (helper) { run(helper); }\n"),
    ("import { helper } from './a/index.js';\nrun({ helper });\nexport default { helper };\n",
     "import { compute } from './a/index.js';\nrun({ helper: compute });\nexport default { compute };\n"),
    ("const k = require('./a/index.js');\nfunction f(k) { return k.helper; }\nf(k.helper);\n",
     "const k = require('./a/index.js');\nfunction f(k) { return k.helper; }\nf(k.compute);\n"),
    ("import('./a/index.js').then(({ helper }) => helper());\nconst helper = 2;\n",
     "import('./a/index.js').then(({ compute }) => compute());\nconst helper = 2;\n"),
    ("export { helper } from './a/index.js';\nexport { x as helper } from './b.js';\n",
     "export { compute } from './a/index.js';\nexport { x as helper } from './b.js';\n"),
    ("let helper;\nconst k = require('./a/index.js');\nhelper = k.helper;\nfunction f(helper = 1) { return helper; }\nhelper();\n",
     "let compute;\nconst k = require('./a/index.js');\ncompute = k.compute;\nfunction f(helper = 1) { return helper; }\ncompute();\n"),
    ("async function f() { const { helper } = await import('./a/index.js'); return helper(); }\n",
     "async function f() { const { compute } = await import('./a/index.js'); return compute(); }\n"),
    ("import { helper } from './a/index.js';\nfunction f() { function helper() {} return helper(); }\nhelper();\n",
     "import { compute } from './a/index.js';\nfunction f() { function helper() {} return helper(); }\ncompute();\n"),
    ("const { helper } = require('./a/index.js');\nexports.helper = helper;\n",
     "const { compute } = require('./a/index.js');\nexports.compute = compute;\n"),
    ("import { helper } from './a/index.js';\nfunction f({ a = helper }) { return a; }\nhelper();\n",
     "import { compute } from './a/index.js';\nfunction f({ a = compute }) { return a; }\ncompute();\n"),
    ("import * as helper from './a/index.js';\nhelper.helper();\n", "import * as helper from './a/index.js';\nhelper.compute();\n"),
], ids=["a member and a key", "taken apart under another name", "a dynamic import", "read straight off", "a namespace",
        "a parameter", "taken apart from something else", "a block", "a var in a block", "a loop and a catch",
        "a short key", "the module's name as a parameter", "a promise", "another thing handed on as it",
        "set after it is declared", "awaited", "a function in a function", "exported by its name", "a module of the name",
        "a default value"])
def test_a_javascript_edit_leaves_another_thing_of_the_name_alone(ask, app, wanted):
    files = {**FAR_JS, "app.js": app}
    got = ask(files, "a/c.js::helper#function")
    assert _planned(got, files, "app.js") == wanted


@pytest.mark.parametrize("out", [
    "module.exports = { helper: helper };",
    "const api = { helper: helper };\nmodule.exports = api;",
    "let api;\napi = { helper };\nmodule.exports = api;",
    "module.exports = Object.freeze({ helper });",
    "module.exports = { helper() { return helper(); } };",
    "module.exports = { get helper() { return helper; } };",
    "class T { static helper = helper; }\nmodule.exports = T;",
    "export default { helper: helper };",
], ids=["key and value", "through a variable", "set later", "frozen", "a method", "a getter", "a static", "export default"])
def test_a_key_that_callers_may_read_is_named_however_it_is_written(ask, out):
    take = "import { helper } from './a/index.js';\n" if out.startswith("export") else "const { helper } = require('./a/index.js');\n"
    got = ask({**FAR_JS, "b.js": take + out + "\n", "app.js": "const b = require('./b.js');\nb.helper();\n"},
              "a/c.js::helper#function")
    assert [p.split(":")[0] for p in _warned(got)["uses_not_certain"]] == ["b.js"], got.plan["warnings"]


def test_a_javascript_member_where_it_is_declared_is_no_use_and_no_doubt(ask):
    app = "import { helper } from './a/index.js';\nclass X { helper() { return this.helper; } }\nhelper(new X());\n"
    got = ask({**FAR_JS, "app.js": app}, "a/c.js::helper#function")
    assert "app.js" in got.edited and not _warned(got)


def test_another_thing_handed_on_under_the_name_is_not_it(ask):
    files = {**FAR_JS, "b.js": "export { other as helper } from './a/index.js';\n",
             "app.js": "import { helper } from './b.js';\nhelper();\n"}
    got = ask(files, "a/c.js::helper#function")
    assert got.safe is True and got.edited == {"a/c.js"}, got.plan["edits"]


@pytest.mark.parametrize("app, line", [
    ("const k = require('./a/index.js');\nk.helper();\nk['helper']();\n", 3),
    ("const k = require('./a/index.js');\nconst q = k;\nq.helper();\n", 3),
    ("const k = require('./a/index.js');\nk['helper']();\n", 2),
    ("class A {\n  constructor() { this.k = require('./a/index.js'); }\n  go() { return this.k.helper(); }\n}\n", 3),
    ("const o = { k: require('./a/index.js') };\no.k.helper();\n", 2),
    ("const k = require('./a/index.js');\nconst z = k;\nconst { helper } = z;\nhelper();\n", 3),
    ("const k = require('./a/index.js');\nfunction f({ helper } = k) { return helper(); }\n", 2),
    ("const k = require('./a/index.js');\nconst { 'helper': h } = k;\nh();\n", 2),
    ("const k = require('./a/index.js');\nk.inner = { helper: 5 };\nconst { inner: { helper } } = k;\n", 3),
    ("const k = require('./a/index.js');\nconst [{ helper }] = [k];\n", 2),
    ("const k = require('./a/index.js');\nfunction f({ helper } = {}) { return helper; }\n", None),
], ids=["a string beside a use", "another name", "a string", "a field", "a key", "taken apart under another name",
        "a parameter's default", "a string in a pattern", "a pattern in a pattern", "a list written there", "an empty default"])
def test_a_use_of_the_module_by_a_way_not_followed_is_named(ask, app, line):
    got = ask({**FAR_JS, "app.js": app}, "a/c.js::helper#function")
    assert ("app.js" in got.edited) is ("k.helper();\nk[" in app)
    assert _warned(got).get("uses_not_certain") == (line and [f"app.js:{line}"]), got.plan["warnings"]


@pytest.mark.parametrize("out", [
    "const { helper } = require('./a/index.js');\nconst api = { helper };\nmodule.exports = api;\n",
    "import { helper } from './a/index.js';\nconst api = { helper };\nexport default api;\n",
    "const { helper } = require('./a/index.js');\nObject.assign(exports, { helper });\n",
], ids=["module.exports", "export default", "Object.assign"])
def test_an_object_handed_on_through_a_variable_keeps_its_key_with_its_callers(ask, out):
    app = "const b = require('./b.js');\nb.helper();\n" if "require" in out else "import b from './b.js';\nb.helper();\n"
    files = {**FAR_JS, "b.js": out, "app.js": app}
    got = ask(files, "a/c.js::helper#function")
    assert _planned(got, files, "b.js") == out.replace("helper", "compute")
    assert _planned(got, files, "app.js") == app.replace("helper", "compute")


def test_a_renamed_method_leaves_the_keys_of_other_objects_alone(ask):
    app = ("import { A } from './a/index.js';\nconst a = new A();\na.helper();\nshow({ helper: 2 });\n"
           "const { helper: h } = read();\n")
    files = {**FAR_JS, "a/c.js": "export class A { helper() { return 1; } }\n", "app.js": app}
    got = ask(files, "a/c.js::A.helper#method", "brand_new", 1)
    assert _planned(got, files, "app.js") == app.replace("a.helper", "a.brand_new")


def test_a_typescript_type_written_through_its_module_is_edited(ask):
    files = {"a/c.ts": "export class Order {}\n", "a/h.ts": "export * from './c';\n", "a/index.ts": "export * from './h';\n",
             "app.ts": "import * as k from './a/index';\nlet x: k.Order;\nfunction f<Order>(y: Order) {}\n"}
    got = ask(files, "a/c.ts::Order#class", "Rank", 1)
    assert _planned(got, files, "app.ts") == files["app.ts"].replace("k.Order", "k.Rank")


@pytest.mark.parametrize("files, symbol", [
    ({**FAR, "mid.py": "import pkg\nhelper = pkg.helper\n", "app.py": "from mid import helper\nhelper()\n"},
     "pkg/core.py::helper#function"),
    ({"a/c.js": CJS, "a/i.js": "exports.helper = require('./c').helper;\n",
      "a/j.js": "exports.helper = require('./i').helper;\n", "a/k.js": "const i = require('./j');\nexports.helper = i.helper;\n",
      "app.js": "const { helper } = require('./a/k');\nhelper();\n"}, "a/c.js::helper#function"),
    ({"a/c.js": CJS, "a/i.js": "const { helper } = require('./c');\nmodule.exports = { helper };\n",
      "a/j.js": "module.exports = require('./i');\n", "a/k.js": "const j = require('./j');\nexport const helper = j.helper;\n",
      "app.js": "import { helper } from './a/k';\nhelper();\n"}, "a/c.js::helper#function"),
], ids=["bound off a module", "exported off a module", "a constant off a module"])
def test_a_name_bound_again_on_the_way_is_followed_and_every_step_edited(ask, files, symbol):
    got = ask(files, symbol, "brand_new")
    assert got.safe is True, got.check
    for path, text in files.items():
        if "helper" in text and path != symbol.split("::")[0]:
            assert _planned(got, files, path) == text.replace("helper", "brand_new"), path


# ── Where a file gets the name from ────────────────────────────────────────

@pytest.mark.parametrize("index_js, safe", [
    ("exports.helper = require('./c').helper;\n", False),
    ("module.exports = { helper: require('./c').helper };\n", None),
    ("module.exports = merge(require('./c'), {});\n", None),
    ("// gives helper\nconst c = require('./c');\nfor (const k in c) exports[k] = c[k];\n", None),
    ("Object.defineProperty(exports, 'helper', { get: () => require('./c').helper });\n", None),
    ("export * /* all */ from './c.js';\n", None),
    ("require('./c');\nexports.helper = function () { return 9; };\n", True),
])
def test_a_javascript_file_that_gets_the_name_some_other_way_is_never_safe(ask, index_js, safe):
    app = "const { helper } = require('./a');\nfunction compute() { return 5; }\nhelper(compute);\n"
    got = ask({"a/c.js": CJS, "a/index.js": index_js, "app.js": app}, "a/c.js::helper#function")
    assert got.safe is safe, got.check


@pytest.mark.parametrize("init", [
    "import importlib\n_c = importlib.import_module('.core', __name__)\nhelper = _c.helper\n",
    "import lazy_loader as lazy\n__getattr__, __dir__, __all__ = lazy.attach(__name__, {'core': ['helper']})\n",
    "import sys\nif sys.version_info > (3, 7):\n    def __getattr__(name):\n        from . import core\n"
    "        return getattr(core, name)  # helper\n",
])
def test_a_python_name_handed_out_at_run_time_is_undecided(ask, init):
    got = ask({"pkg/__init__.py": init, "pkg/core.py": PY, "app.py": PY_APP.format(taken="")},
              "pkg/core.py::helper#function", "brand_new")
    assert (got.safe, got.why, got.plan_safe) == (None, "reexport_not_followed", None), got.check


def test_a_whole_module_called_by_the_name_is_not_the_name(ask):
    got = ask({"a/c.js": JS, "a/index.js": "import './c.js';\nexport default 5;\n",
               "app.js": "import helper from './a/index.js';\nfunction compute() { return helper; }\n"})
    assert got.safe is True, got.check


# ── More of Go ─────────────────────────────────────────────────────────────

@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("top", [
    "/*\npackage lib is an example\n*/\n", "// package lib\n\n", "\ufeff", "/* x */ ",
])
def test_a_go_package_clause_is_read_past_its_comments(ask, top):
    rank = "package main\n\nfunc rank() {}\n\nfunc main() { order(nil) }\n"
    for files in ({"a.go": ORDER, "b.go": top + rank}, {"a.go": top + ORDER, "b.go": rank}):
        got = _go(ask, files, "rank")
        assert got.safe is False and got.edited == {"a.go", "b.go"}, got.check


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_go_file_built_on_its_own_is_another_program(ask):
    alone = "//go:build ignore\n\npackage main\n\nfunc order(x []int) {}\n\nfunc main() { order(nil) }\n"
    got = _go(ask, {"a.go": ORDER, "gen.go": alone}, "rank", "a.go::order#function")
    assert got.edited == {"a.go"}
    got = _go(ask, {"a.go": alone, "b.go": ORDER}, "rank", "a.go::order#function")
    assert got.edited == {"a.go"}


def test_a_go_dot_import_leaves_an_exported_name_undecided(ask):
    dot = 'package main\n\nimport (\n\t. "fmt"\n)\n\nfunc main() { order(nil) }\n'
    got = _go(ask, {"a.go": ORDER, "b.go": dot}, "Println")
    assert (got.safe, got.why, got.check["unresolvable"]["line"]) == (None, "name_in_use", 4)
    assert _go(ask, {"a.go": ORDER, "b.go": dot}, "rank").safe is True


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_go_test_package_that_takes_every_name_is_named(ask):
    lib = {"go.mod": "module m\n", "lib/a.go": "package lib\n\nfunc Order() int { return 1 }\n"}
    test = 'package lib_test\n\nimport . "m/lib"\n\nfunc f() { _ = Order() }\n'
    got = ask({**lib, "lib/a_test.go": test}, "lib/a.go::Order#function", "Rank")
    assert got.safe is True and _warned(got) == {"uses_not_certain": ["lib/a_test.go:5"]}
    got = ask({**lib, "lib/a_test.go": test + "\nfunc Rank() {}\n"}, "lib/a.go::Order#function", "Rank")
    assert (got.safe, got.plan_safe, got.check["unresolvable"]["file"]) == (None, None, "lib/a_test.go")
    other = test.replace("m/lib", "m/other") + "\nfunc Rank() {}\n"
    got = ask({**lib, "lib/a_test.go": other}, "lib/a.go::Order#function", "Rank")
    assert got.safe is True and not _warned(got), got.check


def test_a_go_type_used_as_a_member_is_named(ask):
    files = {"a.go": "package main\n\ntype Base struct{ X int }\n",
             "b.go": "package main\n\ntype D struct{ Base }\n\nfunc main() {\n\td := D{}\n\tprintln(d.Base.X)\n}\n"}
    got = _go(ask, files, "Root", "a.go::Base#type")
    assert _warned(got) == {"uses_not_certain": ["b.go:7"]}
    assert "type D struct{ Root }" in _planned(got, files, "b.go")


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_go_method_of_the_new_name_in_another_file_is_undecided(ask):
    files = {"a.go": "package main\n\ntype T struct{}\n\nfunc (t T) Order() {}\n",
             "b.go": "package main\n\nfunc (t *T) Rank() {}\n"}
    assert _go(ask, files, "Rank", "a.go::T.Order#method").safe is None
    files["b.go"] = files["b.go"].replace("*T", "*U")
    assert _go(ask, files, "Rank", "a.go::T.Order#method").safe is True


# ── More of Ruby ───────────────────────────────────────────────────────────

A = "class A\n  def helper\n    1\n  end\nend\n"
HOOK = ("module M\n  def self.included(base)\n    base.extend ClassMethods\n  end\n\n"
        "  module ClassMethods\n    def helper\n      1\n    end\n  end\nend\n")
LOOSE = {
    "an included hook": {"m.rb": HOOK, "b.rb": "class B\n  include M\n\n{run}end\n"},
    "Class.new": {"m.rb": A, "b.rb": "B = Class.new(A) do\n{run}end\n"},
    "Struct.new": {"m.rb": A.replace("class A", "A = Struct.new(:x) do"), "b.rb": "class B < A\n{run}end\n"},
    "a block of a spec": {"m.rb": M, "b.rb": "RSpec.describe 'x' do\n  include M\n\n{run}end\n"},
    "class_eval": {"m.rb": M, "b.rb": "class B\n{run}end\n", "c.rb": "B.class_eval do\n  include M\nend\n"},
    "into what no text names": {
        "m.rb": M, "b.rb": "class B\n{run}end\n", "c.rb": "[B].each { |k| k.include M }\n"},
    "one of two modules": {
        "m.rb": f"module X\n{M}end\n", "y.rb": "module Y\n  module M\n  end\nend\n",
        "b.rb": "class B\n  include M\n\n{run}end\n"},
}


@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("how", LOOSE)
def test_a_ruby_call_that_may_be_this_method_is_undecided_and_named_not_edited(ask, how):
    for run, safe in ((CLASH, None), (FREE, True)):
        got = ask({f: t.replace("{run}", run) for f, t in LOOSE[how].items()})
        assert (got.safe, got.plan_safe) == (safe, safe), (run, got.check)
        assert got.edited == {"m.rb"}
        assert [p.split(":")[0] for p in _warned(got)["uses_not_certain"]] == ["b.rb"], got.plan["warnings"]


@pytest.mark.parametrize("b", [
    "class B < Class.new(A)\n{run}end\n",
    "class B; include M\n{run}end\n",
    "class B\n  include Other, # why\n    M\n{run}end\n",
    "module X\n  module M\n  end\nend\n\nclass X::B\n  include M\n{run}end\n",
    "class B\n  include M\n\n  def self.helper\n    2\n  end\n\n{run}end\n",
    "class B < A\n  class A\n  end\n\n{run}end\n",
], ids=["a class made in place", "after a semicolon", "a comment in the list", "a compact name", "its own on the class side",
        "a parent with a class of its name inside"])
def test_a_ruby_class_that_has_the_method_is_found_however_it_is_written(ask, b):
    got = ask({"m.rb": M, "a.rb": "class A\n  include M\nend\n", "b.rb": b.replace("{run}", CLASH)},
              "m.rb::M.helper#method")
    assert (got.safe, got.why, got.plan_safe) == (None, "name_in_use", None), got.check
    assert got.check["unresolvable"]["file"] == "b.rb"


@pytest.mark.parametrize("b", [
    "class B\n  include M\n\n  def run\n    self.compute + helper\n  end\nend\n",
    "class B\n  include M\n  attr_reader :compute\nend\n",
    "class B\n  include M\n  define_method(:compute) { 1 }\nend\n",
    "class B\n  include M\n\n  def run\n    { compute: }\n  end\nend\n",
    "module N\n  def compute\n    3\n  end\nend\n\nclass B\n  include N\n  include M\nend\n",
    "class C\n  include M\n\n  def helper\n    super\n  end\nend\n\nclass B < C\n  def compute\n    3\n  end\nend\n",
], ids=["on self", "attr_reader", "define_method", "a short key", "a module beside it", "below one of its own"])
def test_a_ruby_method_of_the_new_name_in_the_family_is_undecided(ask, b):
    got = ask({"m.rb": M, "b.rb": b}, "m.rb::M.helper#method")
    assert (got.safe, got.why, got.plan_safe) == (None, "name_in_use", None), got.check


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_ruby_parent_that_calls_the_new_name_is_undecided(ask):
    base = "class Base\n  def run\n    compute\n  end\n\n  def compute\n    1\n  end\nend\n"
    a = "class A < Base\n  def helper\n    2\n  end\nend\n"
    assert ask({"base.rb": base, "a.rb": a}).safe is None
    assert ask({"base.rb": base.replace("def compute", "def self.compute"), "a.rb": a}).safe is True


def test_a_ruby_method_kept_by_a_class_below_is_named(ask):
    got = ask({"a.rb": A, "b.rb": "class B < A\n  def helper\n    super + 1\n  end\nend\n"}, "a.rb::A.helper#method")
    assert got.edited == {"a.rb"} and _warned(got) == {"overridden_method": ["b.rb:2"]}


@pytest.mark.parametrize("b, line", [
    ("class B\n  include M\n\n  def helper\n    2\n  end\n\n{run}end\n", 4),
    ("class C\n  include M\n\n  def helper\n    2\n  end\nend\n\nclass B < C\n{run}end\n", 4),
    ("class B\n  include M\n  define_method(:helper) { 2 }\n\n{run}end\n", 3),
    ("class B\n  include M\n  delegate :other,\n    :helper, to: :x\n\n{run}end\n", 3),
    ("class B\n  include M\n  alias_method :helper, :other\n\n{run}end\n", 3),
    ("class B\n  include M\n  alias helper other\n\n{run}end\n", 3),
    ("class B\n  extend M\n\n  def self.helper\n    2\n  end\nend\n", 4),
], ids=["its own", "the parent's own", "define_method", "delegate", "alias_method", "alias", "the class's own over extend"])
def test_a_ruby_method_a_class_below_has_too_is_undecided(ask, b, line):
    """The class keeps the old name, so what it replaced is replaced no more."""
    got = ask({"m.rb": M, "b.rb": b.replace("{run}", FREE)}, "m.rb::M.helper#method")
    assert (got.safe, got.plan_safe, got.why, got.plan_why) == (None, None, *["overridden_method"] * 2), got.check
    assert (got.check["unresolvable"]["file"], got.check["unresolvable"]["line"]) == ("b.rb", line)
    assert got.edited == {"m.rb"} and _warned(got)["overridden_method"] == [f"b.rb:{line}"]


@pytest.mark.parametrize("b", [
    "class B\n  include M\n\n  def self.helper\n    2\n  end\nend\n",
    "class B\n  include M\n  alias_method :go, :helper\n  delegate :go, to: :helper\nend\n",
    "class B\n  include M\n  attr_writer :helper\nend\n",
    "class B\n  include M\n  delegate :helper, to: :x, prefix: true\nend\n",
], ids=["the class's own beside include", "the old name of an alias", "a writer", "a prefix"])
def test_a_ruby_method_on_the_other_side_overrides_nothing(ask, b):
    got = ask({"m.rb": M, "b.rb": b}, "m.rb::M.helper#method")
    assert got.safe is True and "overridden_method" not in _warned(got), got.check


@pytest.mark.parametrize("takes, body, mine", [
    ("include M", "  def run\n    helper\n  end\n", True),
    ("include M", "  def run\n    [1].each { |x| helper }\n  end\n", True),
    ("include M", "  helper :foo\n", False),
    ("include M", "  def self.run\n    helper\n  end\n", False),
    ("include M", "  class << self\n    def run\n      helper\n    end\n  end\n", False),
    ("include M", "  def run(o)\n    o.instance_eval { helper }\n  end\n", False),
    ("include M", "  def run\n    Class.new { def go; helper; end }\n  end\n", False),
    ("include M", "  included do\n    helper\n  end\n", False),
    ("include M", "  def run\n    super.helper\n  end\n", False),
    ("class << self\n    include M\n  end", "  def run\n    helper\n  end\n", False),
    ("extend M", "  included do\n    helper\n  end\n", False),
    ("extend M", "  helper :foo\n", True),
    ("extend M", "  def self.run\n    helper\n  end\n", True),
    ("extend M", "  def run\n    helper\n  end\n", False),
    ("extend M", "  def self.run\n    self.helper\n  end\n", True),
], ids=["an object's method", "a plain block", "the class body", "a method of the class", "class << self",
        "another object", "a class made here", "a block of the class body", "what super returns", "taken by class << self",
        "extend: a block of the class body",
        "extend: the class body", "extend: a method of the class", "extend: an object's method", "extend: on self"])
def test_a_ruby_call_is_edited_on_the_side_that_has_the_method(ask, takes, body, mine):
    files = {"m.rb": M, "b.rb": f"class B\n  {takes}\n\n{body}end\n"}
    got = ask(files, "m.rb::M.helper#method", "brand_new")
    assert _planned(got, files, "b.rb") == (files["b.rb"].replace("helper", "brand_new") if mine else files["b.rb"])
    assert ("uses_not_certain" in _warned(got)) is not mine, got.plan["warnings"]


@pytest.mark.parametrize("body, line", [
    ("  def run(xs)\n    n = helper\n    xs.map { |helper| helper + n }\n  end\n", 5),
    ("  def run\n    f = ->(helper) { helper }\n    f.call(helper)\n  end\n", 6),
    ("  def run\n    go { helper = 1 }\n    helper\n  end\n", 6),
    ("  def run\n    helper\n  rescue StandardError => helper\n    1\n  end\n", 5),
    ("  before_action :helper\n", 4),
    ("  def run\n    send(:helper)\n  end\n", 5),
    ("  alias_method :old, :helper\n", 4),
    ("  def run(o)\n    o.configure { helper }\n  end\n", 5),
    ("  def run(helper)\n    [1].map { |x| helper + x }\n  end\n", None),
    ("  def run\n    helper = 3\n    helper + 1\n  end\n", None),
    ("  def run\n    [1].each { |helper| [2].each { helper } }\n  end\n", None),
], ids=["before a block's parameter", "after a lambda's", "after a block that sets it", "before a rescue", "a callback",
        "sent", "an alias of it", "a block nobody knows", "a parameter", "a local", "a block in a block"])
def test_a_ruby_use_beside_a_local_or_by_a_symbol_is_named(ask, body, line):
    files = {"m.rb": M, "b.rb": f"class B\n  include M\n\n{body}end\n"}
    got = ask(files, "m.rb::M.helper#method", "brand_new")
    assert got.edited == {"m.rb"}
    assert _warned(got).get("uses_not_certain") == (line and [f"b.rb:{line}"]), got.plan["warnings"]


def test_a_ruby_module_keeps_its_own_methods_to_itself(ask):
    m = "module M\n  def self.helper\n    1\n  end\nend\n"
    got = ask({"m.rb": m, "b.rb": "class B\n  include M\n\n  def self.run\n    helper\n  end\n\n"
               "  def go\n    helper\n  end\nend\n"}, "helper", "brand_new")
    assert got.edited == {"m.rb"}


def test_a_ruby_method_of_the_class_itself_is_edited_where_the_class_calls_it(ask):
    """`class << self` puts it on the other side, and a subclass has it there."""
    a = "class A\n  class << self\n    def helper\n      1\n    end\n  end\nend\n"
    files = {"a.rb": a, "b.rb": "class B < A\n  def self.run\n    helper\n  end\n\n  def go\n    helper\n  end\nend\n"}
    got = ask(files, "helper", "brand_new")
    assert _planned(got, files, "b.rb") == files["b.rb"].replace("helper", "brand_new", 1)
    assert _warned(got)["uses_not_certain"] == ["b.rb:7"]


def test_a_ruby_edit_leaves_a_local_and_a_key_alone(ask):
    b = ("class B\n  include M\n\n  def run(x)\n    helper = self.helper\n    x.go(helper: helper(2))\n"
         "    helper + 1\n  end\nend\n")
    files = {"m.rb": M, "b.rb": b}
    got = ask(files, "m.rb::M.helper#method")
    assert _planned(got, files, "b.rb") == b.replace("self.helper", "self.compute").replace("helper(2)", "compute(2)")


@pytest.mark.parametrize("b", [
    "class B\n  include M\n\n  def run\n    { helper: }\n  end\nend\n",
    "module N\n  def helper\n    2\n  end\nend\n\nclass B\n  include N\n  include M\n\n  def run\n    helper\n  end\nend\n",
], ids=["a short key", "two modules that have it"])
def test_a_ruby_use_that_an_edit_could_break_is_named_not_edited(ask, b):
    got = ask({"m.rb": M, "b.rb": b}, "m.rb::M.helper#method")
    assert got.edited == {"m.rb"}
    assert [p.split(":")[0] for p in _warned(got)["uses_not_certain"]] == ["b.rb"]


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_ruby_script_is_one_run_of_code(ask):
    for script, safe in (("include M\ncompute = 5\nputs helper + compute\n", None),
                         ("include M\nputs helper\n\ndef go\n  compute = 5\n  compute + 1\nend\n", True)):
        got = ask({"m.rb": M, "b.rb": script}, "m.rb::M.helper#method")
        assert (got.safe, got.plan_safe) == (safe, safe), (script, got.check)


def test_two_lines_alike_are_each_edited_at_their_own_place(ask):
    line = "\tt.Order = Order()\n"
    files = {**ORDERS, "b.go": f"package main\n\nfunc f(t T) {{\n{line}\tuse(1)\n{line}\tuse(2)\n}}\n"}
    got = ask(files, "a.go::Order#function", "Rank")
    assert _planned(got, files, "b.go") == files["b.go"].replace("= Order()", "= Rank()")


def test_a_file_that_only_passes_the_name_on_to_nobody_is_not_asked(ask):
    files = {**FAR_JS, "a/end.js": "export * from './index.js';\n\nexport function compute() { return 1; }\n"}
    assert ask(files, "a/c.js::helper#function").check["checked_files"] < len(files)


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
    "ruby classes nobody knows": ("rb", "".join(f"class B{n} < Z{n}\nend\n" for n in range(N // 10))),
    "ruby comments with no end": ("rb", "=begin\n" * (N // 4)),
    "one chain": ("js", "import * as ns from './c.js';\n" + "a . " * N + "b;\nhelper();\n"),
    "modules held": ("js", "".join(f"import * as a{n} from './c.js';\n" for n in range(N // 10)) + "x.helper;\n"),
    "ruby classes that each have it": ("rb", "class B\n  include M\n  def helper; end\nend\nclass << self\nend\n" * (N // 20)),
    "ruby classes opened again": ("rb", "class B1 \nend\n" * (N // 20) + "B1.class_eval { }\n" * N + "include M\n" * N),
    "a ruby name of many classes": ("rb", "".join(f"class Q{n}\ninclude Many\nend\n" for n in range(N // 10))),
    "comments before a package": ("go", "/* */" * N + "/* package x"),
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
        cls[1:] = [{**s, "name": f"B{i}"} for i, s in enumerate(cls[1:])] if "class B1 " in text else cls[1:]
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
    _ruby_reach.ruby_reach(index, sym, files.get)
    if ext == "go":
        _name_nodes.go_package_use(text, "compute")
        reach.go_package_files(index, home, files.get)
    assert time.perf_counter() - began < 5


@pytest.mark.parametrize("language, text", [
    ("python", "x" + ".helper()" * 4000 + "\n"), ("ruby", "helper(" * 2000 + ")" * 2000 + "\n"),
    ("go", "package m\n\nfunc f() { x" + ".helper()" * 4000 + " }\n"),
], ids=["python", "ruby", "go"])
def test_names_nested_without_end_are_quick_and_not_sure(language, text):
    began = time.perf_counter()
    found = _name_nodes.occurrences(text, language, "helper")
    assert time.perf_counter() - began < 5
    assert len(found) == text.count("helper")
    assert {occ.certain for occ in found} == {True, False}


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
