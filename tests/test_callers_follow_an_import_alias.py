"""(L-360) `get_call_hierarchy` finds a caller that imports the function under another name.

The caller scan matched the function's own name in each importing file's
bodies, and an import record keeps the imported name with its alias
stripped. A caller that wrote `from shop.pricing import compute_fee as fee`
and called `fee(weight)` was never found, while `find_references` and
`check_references` named its file. Found by the AR-2 navigator test
(2026-11-28), where a Haiku subagent asked `get_call_hierarchy` for the
callers of `compute_fee` and got two of three.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.tools.get_call_hierarchy import get_call_hierarchy
from jcodemunch_mcp.tools.index_folder import index_folder


def _build(tmp_path, files):
    root = tmp_path / "repo"
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    store = tmp_path / "store"
    r = index_folder(path=str(root), use_ai_summaries=False, storage_path=str(store))
    assert r.get("success"), r
    return r["repo"], str(store)


def _caller_names(tmp_path, files, target):
    repo, store = _build(tmp_path, files)
    h = get_call_hierarchy(repo=repo, symbol_id=target, direction="callers", storage_path=store)
    assert "error" not in h, h
    return {c["name"] for c in h["callers"]}


PY_PRICING = "def compute_fee(weight, rate=5):\n    return weight * rate\n\n\ndef compute_fee_v2(weight):\n    return 9\n"


def test_python_alias_caller_is_found(tmp_path):
    files = {
        "shop/__init__.py": "",
        "shop/pricing.py": PY_PRICING,
        "shop/cart.py": "from shop.pricing import compute_fee\n\n\ndef cart_total(items, weight):\n    return sum(items) + compute_fee(weight)\n",
        "shop/returns.py": "from shop.pricing import compute_fee as fee\n\n\ndef refund(weight):\n    return -fee(weight)\n",
    }
    names = _caller_names(tmp_path, files, "shop/pricing.py::compute_fee#function")
    assert names == {"cart_total", "refund"}


def test_python_alias_in_a_parenthesised_import_over_lines(tmp_path):
    files = {
        "shop/__init__.py": "",
        "shop/pricing.py": PY_PRICING,
        "shop/returns.py": (
            "from shop.pricing import (\n"
            "    compute_fee_v2,\n"
            "    compute_fee as fee,\n"
            ")\n\n\n"
            "def refund(weight):\n    return -fee(weight)\n"
        ),
    }
    assert _caller_names(tmp_path, files, "shop/pricing.py::compute_fee#function") == {"refund"}


def test_an_alias_of_another_name_is_not_a_caller(tmp_path):
    # `fee` here is compute_fee_v2. The file still names compute_fee (an
    # unused import), so the fast gate passes and only the alias rule can
    # wrongly count `refund`.
    files = {
        "shop/__init__.py": "",
        "shop/pricing.py": PY_PRICING,
        "shop/returns.py": (
            "from shop.pricing import compute_fee, compute_fee_v2 as fee\n\n\n"
            "def refund(weight):\n    return -fee(weight)\n"
        ),
    }
    assert _caller_names(tmp_path, files, "shop/pricing.py::compute_fee#function") == set()
    assert _caller_names(tmp_path / "v2", files, "shop/pricing.py::compute_fee_v2#function") == {"refund"}


def test_a_ts_cast_in_a_body_is_not_an_alias(tmp_path):
    # `computeFee as Fee` inside an exported function is a cast, not an
    # import, so `Fee(...)` elsewhere names nothing the file imported.
    files = {
        "pricing.ts": "export function computeFee(w: number): number {\n  return w * 5;\n}\n",
        "returns.ts": (
            "import { computeFee } from './pricing';\n\n"
            "export function keep(): unknown {\n  return computeFee as Fee;\n}\n\n"
            "export function other(w: number): number {\n  return Fee(w);\n}\n"
        ),
    }
    assert _caller_names(tmp_path, files, "pricing.ts::computeFee#function") == {"keep"}


@pytest.mark.parametrize(
    "ext,importer",
    [
        ("js", "import { computeFee as fee } from './pricing';\n\nexport function refund(w) {\n  return -fee(w);\n}\n"),
        ("ts", "import { computeFee as fee } from './pricing';\n\nexport function refund(w: number): number {\n  return -fee(w);\n}\n"),
    ],
)
def test_js_and_ts_alias_caller_is_found(tmp_path, ext, importer):
    files = {
        f"pricing.{ext}": "export function computeFee(w) {\n  return w * 5;\n}\n",
        f"returns.{ext}": importer,
    }
    assert _caller_names(tmp_path, files, f"pricing.{ext}::computeFee#function") == {"refund"}


def _callee_names(tmp_path, files, target):
    repo, store = _build(tmp_path, files)
    h = get_call_hierarchy(repo=repo, symbol_id=target, direction="callees", storage_path=store)
    assert "error" not in h, h
    return {c["name"] for c in h["callees"]}


def test_python_alias_callee_is_found_by_its_own_name(tmp_path):
    files = {
        "shop/__init__.py": "",
        "shop/pricing.py": PY_PRICING,
        "shop/returns.py": "from shop.pricing import compute_fee as fee\n\n\ndef refund(weight):\n    return -fee(weight)\n",
    }
    assert _callee_names(tmp_path, files, "shop/returns.py::refund#function") == {"compute_fee"}


def test_js_alias_callee_is_found_by_its_own_name(tmp_path):
    files = {
        "pricing.js": "export function computeFee(w) {\n  return w * 5;\n}\n",
        "returns.js": "import { computeFee as fee } from './pricing';\n\nexport function refund(w) {\n  return -fee(w);\n}\n",
    }
    assert _callee_names(tmp_path, files, "returns.js::refund#function") == {"computeFee"}


def test_import_renames_reads_import_statements_only():
    from jcodemunch_mcp.tools._call_graph import import_renames

    text = (
        "from shop.pricing import (\n    compute_fee_v2,\n    compute_fee as fee,\n)\n"
        "import { computeFee as cf, other } from './p';\n"
        "use crate::pricing::{rate as r, base};\n"
        "const { parse: p } = require('./parse');\n"
        "with open(x) as handle:\n    pass\n"
        "y = value as Other\n"
    )
    assert import_renames(text) == {"fee": "compute_fee", "cf": "computeFee", "r": "rate", "p": "parse"}
    # Kotlin and PHP name a class or function in a plain `import`/`use`.
    assert import_renames("import com.shop.pricing.computeFee as fee\n", "Returns.kt") == {"fee": "computeFee"}
    assert import_renames("use App\\Pricing\\FeeCalc as Calc;\n", "returns.php") == {"Calc": "FeeCalc"}


def test_a_python_module_alias_renames_no_function():
    # `import os.path as p` names a module; `p(...)` is not a call to `path`.
    from jcodemunch_mcp.tools._call_graph import import_renames

    assert import_renames("import os.path as p\nfrom m import a as b\n", "x.py") == {"b": "a"}
    assert import_renames("import os.path as p\n", "x.pyi") == {}


def test_a_python_module_alias_is_not_a_callee(tmp_path):
    files = {
        "lib/__init__.py": "",
        "lib/path.py": "def path(x):\n    return x\n",
        "use.py": "import lib.path as p\n\n\ndef go(x):\n    return p(x)\n",
    }
    assert "path" not in _callee_names(tmp_path, files, "use.py::go#function")


KOTLIN = {
    "pricing/Pricing.kt": "package pricing\n\nfun computeFee(w: Int): Int = w * 5\n",
    "returns/Returns.kt": "package returns\n\nimport pricing.computeFee as fee\n\nfun refund(w: Int): Int = -fee(w)\n",
}
RUST = {
    "src/lib.rs": "mod pricing;\nmod returns;\n",
    "src/pricing.rs": "pub fn compute_fee(w: i32) -> i32 { w * 5 }\n",
    "src/returns.rs": "use crate::pricing::compute_fee as fee;\n\npub fn refund(w: i32) -> i32 { -fee(w) }\n",
}


def test_kotlin_alias_both_directions(tmp_path):
    # Kotlin records no call_references, so this is the callee TEXT path.
    assert _callee_names(tmp_path / "e", KOTLIN, "returns/Returns.kt::refund#function") == {"computeFee"}
    assert _caller_names(tmp_path / "r", KOTLIN, "pricing/Pricing.kt::computeFee#function") == {"refund"}


def test_rust_alias_callee_is_found_by_its_own_name(tmp_path):
    # The caller direction is L-362: a `crate::` use resolves to no file, so
    # Rust has no importer to scan, aliased or not.
    assert _callee_names(tmp_path, RUST, "src/returns.rs::refund#function") == {"compute_fee"}
