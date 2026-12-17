"""Swift, Groovy and Apex code the runtime calls is not certified deletable (L-453, L-471).

Nothing in a repository calls a SwiftUI `@main` app, a UIKit `@IBAction`, a
Groovy Spring controller or `@Scheduled` job, or an Apex `@AuraEnabled`
method: the runtime does. The delete check roots such code by its attributes,
and none of the three languages recorded any, so each of these read
`safe_to_delete` at 1.0. Groovy was worse: an annotation with arguments broke
the grammar and the method under it was not indexed at all. The attributes are
recorded now, an annotated Groovy method is indexed, and the entry rules name
Swift's interface-builder and Objective-C attributes and Apex's entry
annotations, for those languages only.
"""

from __future__ import annotations

import pytest

from jcodemunch_mcp.parser.extractor import parse_file


@pytest.fixture(autouse=True)
def _all_languages_enabled(monkeypatch):
    """Answer the parser, not the developer's config file (#411)."""
    import jcodemunch_mcp.config as config

    monkeypatch.setattr(config, "is_language_enabled", lambda *a, **k: True)


def _decorators(source, filename, language):
    return {s.name: list(s.decorators or []) for s in parse_file(source, filename, language)}


SWIFT = (
    "import SwiftUI\n\n@main\nstruct Launcher: App {\n    var body: some Scene { WindowGroup { Text(\"hi\") } }\n}\n\n"
    "class VC: UIViewController {\n    @IBOutlet weak var label: UILabel!\n"
    "    @IBAction func tapped(_ sender: Any) {\n        print(\"t\")\n    }\n"
    "    @objc private func refresh() { }\n    func plain() { }\n}\n"
)

GROOVY = (
    "package app\n\n@RestController\nclass Ctl {\n    @GetMapping(\"/x\")\n    String x() { \"x\" }\n\n"
    "    @Scheduled(fixedRate = 1000L)\n    void tick() { println \"t\" }\n\n    String plain() { \"p\" }\n}\n"
)

APEX = (
    "public with sharing class AuraCtl {\n    @AuraEnabled(cacheable=true)\n    public static String hello() {\n"
    "        return 'x';\n    }\n    @InvocableMethod(label='Run')\n    public static void run(List<String> a) { }\n"
    "    public static void plain() { }\n}\n"
)


def test_swift_attributes_are_recorded():
    got = _decorators(SWIFT, "App.swift", "swift")
    assert got["Launcher"] == ["@main"]
    assert got["tapped"] == ["@IBAction"]
    assert got["label"] == ["@IBOutlet"]
    assert got["refresh"] == ["@objc"]
    assert got["plain"] == []


def test_an_annotated_groovy_method_is_indexed_with_its_annotations():
    got = _decorators(GROOVY, "Ctl.groovy", "groovy")
    assert got["Ctl"] == ["@RestController"]
    assert got["x"] == ['@GetMapping("/x")']
    assert got["tick"] == ["@Scheduled(fixedRate = 1000L)"]
    assert got["plain"] == []


def test_a_groovy_annotation_keeps_the_symbol_spans_of_the_source():
    """The argument list is blanked only to parse; offsets are the file's own."""
    for sym in parse_file(GROOVY, "Ctl.groovy", "groovy"):
        text = GROOVY.encode()[sym.byte_offset:sym.byte_offset + sym.byte_length].decode()
        assert sym.name in text, (sym.name, text)


def test_apex_annotations_are_recorded():
    got = _decorators(APEX, "AuraCtl.cls", "apex")
    assert got["hello"] == ["@AuraEnabled(cacheable=true)"]
    assert got["run"] == ["@InvocableMethod(label='Run')"]
    assert got["plain"] == []


@pytest.mark.parametrize("dec,language", [
    ("@IBAction", "swift"), ("@IBOutlet", "swift"), ("@objc", "swift"), ("@main", "swift"),
    ("@AuraEnabled", "apex"), ("@AuraEnabled(cacheable=true)", "apex"), ("@auraenabled", "apex"),
    ("@RemoteAction", "apex"), ("@InvocableMethod", "apex"), ("@InvocableVariable", "apex"),
    ("@RestResource(urlMapping='/x/*')", "apex"), ("@HttpGet", "apex"), ("@HttpPost", "apex"),
    ("@HttpPut", "apex"), ("@HttpPatch", "apex"), ("@HttpDelete", "apex"),
])
def test_a_runtime_attribute_is_an_entry_point(dec, language):
    from jcodemunch_mcp.parser.context._route_utils import is_entry_point_decorator

    assert is_entry_point_decorator(dec, language), (dec, language)


@pytest.mark.parametrize("dec,language", [
    ("@IBAction", "kotlin"), ("@objc", "python"), ("@AuraEnabled", "java"),
    ("@HttpGet", "csharp"), ("@objcMembers", "swift"), ("@IBDesignable", "swift"),
    ("@isTest", "apex"), ("@TestVisible", "apex"), ("@Future", "apex"),
])
def test_the_same_names_elsewhere_are_not_entry_points(dec, language):
    from jcodemunch_mcp.parser.context._route_utils import is_entry_point_decorator

    assert not is_entry_point_decorator(dec, language), (dec, language)


GRADLE = (
    "plugins {\n    id 'org.springframework.boot' version '3.2.0'\n    id 'groovy'\n}\n"
    "dependencies {\n    implementation 'org.springframework.boot:spring-boot-starter-web'\n}\n"
)


def _index(tmp_path, files):
    from jcodemunch_mcp.tools.index_folder import index_folder

    root = tmp_path / "app"
    for rel, src in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")
    storage = str(tmp_path / "store")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"], storage


def _verdicts(repo, storage):
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    index = IndexStore(base_path=storage).load_index(*repo.split("/", 1))
    return {
        s["name"]: check_delete_safe(repo, s["id"], cross_repo=False, storage_path=storage)["verdict"]
        for s in index.symbols
    }


@pytest.mark.parametrize("files,live,plain", [
    ({"App.swift": SWIFT}, ["Launcher", "tapped", "label", "refresh", "VC"], ["plain"]),
    ({"build.gradle": GRADLE, "src/main/groovy/app/Ctl.groovy": GROOVY}, ["Ctl", "x", "tick"], ["plain"]),
    ({"classes/AuraCtl.cls": APEX}, ["AuraCtl", "hello", "run"], ["plain"]),
], ids=["swift", "groovy", "apex"])
def test_the_delete_check_does_not_certify_what_the_runtime_calls(tmp_path, files, live, plain):
    repo, storage = _index(tmp_path, files)
    got = _verdicts(repo, storage)
    for name in live:
        assert got.get(name) not in (None, "safe_to_delete"), (name, got)
    for name in plain:
        assert got.get(name) == "safe_to_delete", (name, got)


def test_the_parser_generation_moves_so_old_indexes_re_parse():
    from jcodemunch_mcp.storage.index_store import PARSER_GENERATION

    assert PARSER_GENERATION >= 46
