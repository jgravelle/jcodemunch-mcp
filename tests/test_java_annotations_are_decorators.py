"""Java annotations are recorded as decorators (L-448).

The Java spec named `marker_annotation` and looked for it as a PRECEDING
SIBLING of the declaration. In the Java grammar an annotation sits inside the
declaration's `modifiers` child, and one with arguments is a different node
type (`annotation`), so every Java symbol indexed with `decorators=[]`.
`search_symbols(decorator=...)` found nothing for Java (its own description
gives `Deprecated` as the example), and nothing keyed on decorators could see
Spring's `@RestController` or `@GetMapping`.

The assertions read what the extractor produces from real source, never the
spec constant (Practice 9).
"""

from __future__ import annotations

from jcodemunch_mcp.parser.extractor import parse_file

SOURCE = """package com.x;

@RestController
@RequestMapping("/users")
public class UserController {
    @GetMapping("/{id}")
    public String get(String id) { return id; }

    @Deprecated
    public void old() {}

    @GetMapping("/a") @Deprecated
    public void both() {}

    public int plain() { return 1; }

    @Override
    public String toString() { return ""; }
}

@FunctionalInterface
interface Op { int apply(int x); }

public record Point(@Deprecated int value) {
    @Override
    public String toString() { return ""; }
}

public enum Kind {
    A;
    @Deprecated
    public void legacy() {}
}
"""


def _by_name():
    syms = parse_file(SOURCE, "UserController.java", "java")
    out = {}
    for s in syms:
        out.setdefault(s.name, []).append(s)
    return out


def _decorators(name, index=0):
    return list(_by_name()[name][index].decorators or [])


def test_a_class_records_marker_and_argument_annotations():
    assert _decorators("UserController") == ['@RestController', '@RequestMapping("/users")']


def test_a_method_records_an_annotation_with_arguments():
    assert _decorators("get") == ['@GetMapping("/{id}")']


def test_a_method_records_a_marker_annotation():
    assert _decorators("old") == ["@Deprecated"]


def test_two_annotations_on_one_line_keep_source_order():
    assert _decorators("both") == ['@GetMapping("/a")', "@Deprecated"]


def test_an_unannotated_method_records_none():
    assert _decorators("plain") == []


def test_interfaces_records_and_enum_members_record_theirs():
    assert _decorators("Op") == ["@FunctionalInterface"]
    assert _decorators("legacy") == ["@Deprecated"]
    # Both toString overrides, in the class and in the record.
    assert [_d for s in _by_name()["toString"] for _d in s.decorators] == ["@Override", "@Override"]


def test_a_parameter_annotation_is_not_the_declarations_decorator():
    """`@Deprecated int value` annotates the record COMPONENT, not the record."""
    assert _decorators("Point") == []


def test_search_symbols_filters_java_by_decorator(tmp_path):
    from jcodemunch_mcp.tools.index_folder import index_folder
    from jcodemunch_mcp.tools.search_symbols import search_symbols

    root = tmp_path / "app"
    root.mkdir()
    (root / "UserController.java").write_text(SOURCE, encoding="utf-8")
    storage = str(tmp_path / "store")
    repo = index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"]
    def names(query, dec):
        out = search_symbols(repo, query=query, decorator=dec, storage_path=storage)
        return sorted(r["name"] for r in out.get("results", []))

    # Each query matches symbols on both sides of the filter, so the filter is
    # what decides: `plain` and `toString` match their queries and carry no
    # matching annotation.
    assert names("get", "GetMapping") == ["both", "get"]
    assert names("old legacy both plain", "Deprecated") == ["both", "legacy", "old"]
    assert names("user controller", "RestController") == ["UserController"]
    assert names("plain", "Deprecated") == []  # non-vacuity: the filter refuses


_CONTROLLER = """package com.x;

@RestController
public class UserController {
    @GetMapping("/users/{id}")
    public String show(String id) { return id; }

    private int neverCalled() { return 1; }
}
"""


def _spring_repo(tmp_path):
    from jcodemunch_mcp.tools.index_folder import index_folder

    root = tmp_path / "spring_app"
    pkg = root / "src" / "main" / "java" / "com" / "x"
    pkg.mkdir(parents=True)
    (root / "pom.xml").write_text(
        "<project><parent><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-parent</artifactId></parent></project>\n",
        encoding="utf-8",
    )
    (pkg / "UserController.java").write_text(_CONTROLLER, encoding="utf-8")
    storage = str(tmp_path / "store")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"], storage


def _sid(repo, storage, name):
    from jcodemunch_mcp.tools.search_symbols import search_symbols

    rows = search_symbols(repo, query=name, storage_path=storage).get("results", [])
    return next(r["id"] for r in rows if r["name"] == name)


def test_a_spring_handler_is_not_safe_to_delete(tmp_path):
    """The delete check and the dead-code tools read the same decorator rule,
    so the handler the framework calls over HTTP is an entry point to both."""
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = _spring_repo(tmp_path)
    out = check_delete_safe(repo, _sid(repo, storage, "show"), cross_repo=False, storage_path=storage)
    assert out.get("verdict") == "entry_point", (out.get("verdict"), out.get("signals"))
    assert out["signals"]["entry_point"] == 'decorator:@GetMapping("/users/{id}")'


def test_an_unannotated_dead_method_in_a_controller_stays_deletable(tmp_path):
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = _spring_repo(tmp_path)
    out = check_delete_safe(repo, _sid(repo, storage, "neverCalled"), cross_repo=False, storage_path=storage)
    assert out.get("verdict") != "entry_point", out.get("signals")


# The same defect in four more grammars: the spec named a node the grammar
# does not put where the extractor looked (L-448). The last four rows are the
# languages that already worked; they pin that the shared walk did not move.
_OTHER_LANGUAGES = [
    ("kotlin", "a.kt", '@RestController\nclass A {\n  @GetMapping("/x")\n  fun m() {}\n}\n',
     {"A": ["@RestController"], "m": ['@GetMapping("/x")']}),
    ("php", "a.php", "<?php\nclass A {\n  #[Route('/x')]\n  public function m() {}\n}\n",
     {"A": [], "m": ["#[Route('/x')]"]}),
    ("scala", "a.scala", '@deprecated("x", "1")\nclass A {\n  @inline def m() = 1\n}\n',
     {"A": ['@deprecated("x", "1")'], "m": ["@inline"]}),
    ("dart", "a.dart", "@deprecated\nclass A {\n  @override\n  void m() {}\n}\n",
     {"A": ["@deprecated"], "m": ["@override"]}),
    ("csharp", "A.cs", 'class A {\n  [HttpGet("/x")]\n  [Obsolete]\n  public void M() {}\n}\n',
     {"A": [], "M": ['[HttpGet("/x")]', "[Obsolete]"]}),
    ("rust", "a.rs", "#[derive(Debug)]\nstruct S;\n#[test]\nfn t() {}\n",
     {"S": ["#[derive(Debug)]"], "t": ["#[test]"]}),
    ("python", "a.py", "@app.get('/x')\ndef m(): pass\n", {"m": ["@app.get('/x')"]}),
    ("typescript", "a.ts", "@Component({selector: 'x'})\nexport class A {\n  @HostListener('click')\n  onClick() {}\n}\n",
     {"A": ["@Component({selector: 'x'})"], "onClick": ["@HostListener('click')"]}),
]


def test_every_annotated_language_records_its_decorators():
    """One loop, not a parametrize, so an emptied table fails rather than skips."""
    assert len(_OTHER_LANGUAGES) == 8
    for language, filename, source, want in _OTHER_LANGUAGES:
        got = {s.name: list(s.decorators or []) for s in parse_file(source, filename, language)}
        assert {k: got.get(k) for k in want} == want, language


def test_annotated_java_fields_and_constants_record_their_annotations():
    """A field declaration binds N names; every one carries the declaration's
    annotations (review of L-448: `@Autowired` and JPA `@Column` fields)."""
    src = (
        "class A {\n"
        "  @Autowired private Foo foo;\n"
        '  @Id @Column(name="x") private long id, other;\n'
        "  @Deprecated public static final int MAX = 1;\n"
        "  private int plain;\n"
        "}\n"
    )
    got = {s.name: list(s.decorators or []) for s in parse_file(src, "A.java", "java")}
    assert got["foo"] == ["@Autowired"]
    assert got["id"] == got["other"] == ["@Id", '@Column(name="x")']
    assert got["MAX"] == ["@Deprecated"]
    assert got["plain"] == []


def test_stacked_php_attributes_stay_separate_and_the_census_reads_them():
    from jcodemunch_mcp.tools.get_decorator_census import _normalize_decorator

    src = (
        "<?php\nclass A {\n  #[Route('/x')]\n  #[IsGranted('ROLE')]\n"
        "  public function m() {}\n}\n"
    )
    decs = {s.name: list(s.decorators or []) for s in parse_file(src, "a.php", "php")}["m"]
    assert decs == ["#[Route('/x')]", "#[IsGranted('ROLE')]"]
    assert [_normalize_decorator(d) for d in decs] == ["Route", "IsGranted"]


def test_the_class_outline_prints_each_annotation_once(tmp_path):
    """Java and Kotlin keep annotations in the signature too, so the default
    class outline must not re-emit them from `decorators` (review of L-448)."""
    from jcodemunch_mcp.tools.get_symbol import get_symbol_source
    from jcodemunch_mcp.tools.index_folder import index_folder

    root = tmp_path / "proj"
    root.mkdir()
    (root / "C.java").write_text(
        "public class C {\n"
        '    @GetMapping("/{id}")\n'
        "    @Deprecated\n"
        "    public String get(String id) {\n        return id;\n    }\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "K.kt").write_text(
        "class K {\n    @JvmStatic\n    fun make(): Int {\n        return 1\n    }\n}\n",
        encoding="utf-8",
    )
    storage = str(tmp_path / "store")
    repo = index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"]
    java = get_symbol_source(repo=repo, symbol_id="C.java::C#class", storage_path=storage)
    assert java.get("source_outline") is True, java  # non-vacuity: the outline path ran
    assert java["source"].count('@GetMapping("/{id}")') == 1, java["source"]
    assert java["source"].count("@Deprecated") == 1, java["source"]
    assert "return id" not in java["source"]
    kotlin = get_symbol_source(repo=repo, symbol_id="K.kt::K#class", storage_path=storage)
    assert kotlin.get("source_outline") is True, kotlin
    assert kotlin["source"].count("@JvmStatic") == 1, kotlin["source"]
