"""A Scala import resolves to the file that declares what it names (L-382).

`_extract_scala_imports` records `import shop.pricing.{roundIt}` as
`shop.pricing` and `import shop.pricing.roundIt` as `shop.pricing.roundIt`,
and `resolve_specifier` had no Scala branch: the JVM step was gated on
`.java`/`.kt`/`.kts` importers, so a dotted Scala name fell through to the
Python and JavaScript readings and matched nothing. Every graph tool read a
Scala repository as having no import edges, so `find_importers` found no
importer and `get_call_hierarchy` no caller.

Scala now takes the JVM step: `.scala`/`.sc` importers, `.scala` targets, and
sbt's `src/<sourceSet>/scala` source root. The class path is the file's path
below that root, the same rule as Java and Kotlin, so a file whose path does
not follow its package is matched only through the declaration edges
(`augment_jvm_declaration_edges`), as for Kotlin.
"""

from __future__ import annotations

from jcodemunch_mcp.parser.imports import extract_imports, resolve_specifier
from jcodemunch_mcp.tools.find_importers import find_importers
from jcodemunch_mcp.tools.get_call_hierarchy import get_call_hierarchy
from jcodemunch_mcp.tools.index_folder import index_folder

PRICING = "src/main/scala/shop/pricing.scala"
MAIN = "src/main/scala/app/Main.scala"
CART = "src/main/scala/shop/Cart.scala"
SBT = frozenset(
    {PRICING, MAIN, CART, "src/test/scala/shop/CartSpec.scala", "build.sbt"}
)

FORMS = (
    "import shop.pricing.{roundIt}",
    "import shop.pricing.roundIt",
    "import shop.pricing.{roundIt => rnd}",
)


def _edges(line, importer=MAIN):
    return extract_imports(f"package app\n{line}\n", importer, "scala")


def test_each_reported_form_resolves_to_the_object_file():
    for line in FORMS:
        edges = _edges(line)
        assert edges, line
        for e in edges:
            assert resolve_specifier(e["specifier"], MAIN, SBT) == PRICING, (line, e)


def test_a_class_import_resolves_across_source_sets():
    assert (
        resolve_specifier("shop.Cart", "src/test/scala/shop/CartSpec.scala", SBT)
        == CART
    )


def test_the_repo_root_layout_resolves():
    files = frozenset({"shop/pricing.scala", "app/Main.scala"})
    assert (
        resolve_specifier("shop.pricing", "app/Main.scala", files)
        == "shop/pricing.scala"
    )


def test_a_library_name_and_a_wildcard_resolve_to_nothing():
    assert resolve_specifier("scala.collection.mutable.Map", MAIN, SBT) is None
    assert resolve_specifier("shop._", MAIN, SBT) is None
    assert resolve_specifier("java.util.List", MAIN, SBT) is None


ROOT_HELPER = "src/main/scala/util/Helper.scala"
SHOP_HELPER = "src/main/scala/shop/util/Helper.scala"
SHOP_MAIN = "src/main/scala/shop/Main.scala"


def test_an_import_is_relative_to_the_enclosing_package_first():
    """Inside `package shop`, `import util.Helper` names `shop.util.Helper`
    when it exists, and the root `util.Helper` only when it does not. The
    first draft of this fix bound it to the root file whenever both existed,
    an invented edge that can hide the real importer's target from dead code."""
    both = frozenset({ROOT_HELPER, SHOP_HELPER, SHOP_MAIN})
    assert resolve_specifier("util.Helper", SHOP_MAIN, both) == SHOP_HELPER
    root_only = frozenset({ROOT_HELPER, SHOP_MAIN})
    assert resolve_specifier("util.Helper", SHOP_MAIN, root_only) == ROOT_HELPER


def test_the_relative_attempt_never_drops_into_the_enclosing_package():
    """A file named for a package beside it (`models.scala` beside `models/`)
    is no target for a name the package does not hold. The round-1 draft
    dropped trailing segments of `com.acme.models.user.scala.util.Try` down
    to `com.acme.models` and bound every library import in the subtree there."""
    root = "src/main/scala/com/acme/"
    sibling = root + "models.scala"
    main = root + "models/user/Main.scala"
    files = frozenset({sibling, root + "models/user/User.scala", main})
    for spec in (
        "scala.util.Try",
        "java.util.List",
        "cats.effect.IO",
        "acme.App",
        "models.Foo",
    ):
        assert resolve_specifier(spec, main, files) is None, spec
    # A name the relative reading does reach still drops segments down to it.
    assert (
        resolve_specifier("User.apply", main, files) == root + "models/user/User.scala"
    )


def test_root_prefix_is_absolute():
    both = frozenset({ROOT_HELPER, SHOP_HELPER, SHOP_MAIN})
    assert resolve_specifier("_root_.util.Helper", SHOP_MAIN, both) == ROOT_HELPER


def test_a_script_imports_and_is_never_a_target():
    files = SBT | {"scripts/run.sc"}
    assert resolve_specifier("shop.Cart", "scripts/run.sc", files) == CART
    assert resolve_specifier("scripts.run", MAIN, files) is None


def test_a_given_import_resolves_to_the_object_file():
    edges = _edges("import shop.pricing.given")
    assert edges
    assert {resolve_specifier(e["specifier"], MAIN, SBT) for e in edges} == {PRICING}


def test_java_and_kotlin_reach_a_scala_class():
    files = SBT | {"src/main/java/app/J.java", "src/main/kotlin/app/K.kt"}
    assert resolve_specifier("shop.Cart", "src/main/java/app/J.java", files) == CART
    assert resolve_specifier("shop.Cart", "src/main/kotlin/app/K.kt", files) == CART


def test_a_scala_only_directory_is_a_package_to_java_and_kotlin():
    """#1377's rule now sees Scala files: `a/util/` holding only Scala is a
    package, so `a.util.String` names something in it, never `a/util.kt`."""
    files = frozenset({"a/util.kt", "a/util/Helper.scala", "b/J.java", "b/K.kt"})
    assert resolve_specifier("a.util.String", "b/J.java", files) is None
    assert resolve_specifier("a.util.String", "b/K.kt", files) is None
    assert resolve_specifier("a.util", "b/K.kt", files) == "a/util.kt"


def test_the_gate_leaves_other_importers_alone():
    """A Python importer reads a dotted name as a module path, as before."""
    files = frozenset({"shop/pricing.py", "shop/pricing.scala", "app/main.py"})
    assert resolve_specifier("shop.pricing", "app/main.py", files) == "shop/pricing.py"


def _repo(tmp_path, layout):
    for rel, text in layout.items():
        p = tmp_path / "proj" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    sp = str(tmp_path / "idx")
    res = index_folder(
        path=str(tmp_path / "proj"), use_ai_summaries=False, storage_path=sp
    )
    return res["repo"], sp


PRICING_SRC = "package shop\n\nobject pricing {\n  def roundIt(x: Double): Long = math.round(x)\n}\n"


def test_a_name_the_file_is_not_named_after_binds_by_declaration(tmp_path):
    """Scala lets a file hold any number of top-level names: `object Pricing`
    in `Prices.scala`, and a Scala 3 top-level `def`. The declaration edge
    (#1376) reaches both, as it does for a Kotlin top-level function."""
    prices = "src/main/scala/shop/Prices.scala"
    layout = {
        prices: "package shop\n\nobject Pricing {\n  def half(x: Int): Int = x / 2\n}\n\ndef twice(x: Int): Int = x * 2\n",
        MAIN: "package app\n\nimport shop.Pricing\nimport shop.twice\n\nobject Main {\n  def run(): Int = twice(Pricing.half(4))\n}\n",
    }
    repo, sp = _repo(tmp_path, layout)
    got = find_importers(repo=repo, file_path=prices, storage_path=sp)
    assert MAIN in [r.get("file") for r in got.get("importers", [])], got


def test_find_importers_and_callers_see_every_form(tmp_path):
    for i, line in enumerate(FORMS):
        call = "rnd(1.5)" if "=>" in line else "roundIt(1.5)"
        main = (
            f"package app\n\n{line}\n\nobject Main {{\n  def run(): Long = {call}\n}}\n"
        )
        repo, sp = _repo(tmp_path / str(i), {PRICING: PRICING_SRC, MAIN: main})
        got = find_importers(repo=repo, file_path=PRICING, storage_path=sp)
        files = [r.get("file") for r in got.get("importers", [])]
        assert MAIN in files, (line, got)
        sid = f"{PRICING}::pricing.roundIt#method"
        hier = get_call_hierarchy(
            repo=repo, symbol_id=sid, direction="callers", storage_path=sp
        )
        callers = [c.get("file") for c in hier.get("callers", [])]
        assert MAIN in callers, (line, hier)
