"""A private key block is masked from BEGIN to END, in every form a file holds it,
in every reply that can show part of it, and in everything sent to a remote model.

The pattern covered the BEGIN line alone: the marker stood over the label and the
key went through. A tool that cut the text first had no BEGIN line to match at all.

⚠ Every key here is random text put together while the test runs. No literal in
this file may look like a key: secret scanners read it too.
"""

from __future__ import annotations

import json
import random
import string
import sys
from types import SimpleNamespace
import time
import types

import pytest

from jcodemunch_mcp import redact
from jcodemunch_mcp.key_files import mask_reply_keys
from jcodemunch_mcp.private_keys import mask_private_keys
from jcodemunch_mcp.redact import redact_dict, redact_text
from jcodemunch_mcp.tools.check_references import check_references
from jcodemunch_mcp.tools.get_context_bundle import get_context_bundle
from jcodemunch_mcp.tools.get_file_content import get_file_content
from jcodemunch_mcp.tools.get_ranked_context import get_ranked_context
from jcodemunch_mcp.tools.get_symbol import get_symbol_source
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.search_symbols import search_symbols
from jcodemunch_mcp.tools.search_text import search_text

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

DASHES = "-" * 5
MARK = "[REDACTED:private_key]"
LABELS = [
    f"{kind}PRIVATE KEY{end}"
    for kind, end in [
        ("RSA ", ""),
        ("EC ", ""),
        ("DSA ", ""),
        ("OPENSSH ", ""),
        ("", ""),
        ("ENCRYPTED ", ""),
        ("PGP ", " BLOCK"),
    ]
]


def _key(seed=1, full_lines=8, width=64, last=31):
    rng = random.Random(seed)
    text = lambda n: "".join(
        rng.choice(string.ascii_letters + string.digits + "+/") for _ in range(n)
    )  # noqa: E731
    return [text(width) for _ in range(full_lines)] + [text(last) + "="]


def _block(label, lines):
    return [f"{DASHES}BEGIN {label}{DASHES}", *lines, f"{DASHES}END {label}{DASHES}"]


def _best(work, tries=3):
    """The shortest of some runs: a busy machine only ever adds time."""
    took = []
    for _ in range(tries):
        started = time.perf_counter()
        work()
        took.append(time.perf_counter() - started)
    return min(took)


def _seen(out, lines):
    """The key lines of which any eight characters in a row are still readable."""
    return [
        ln
        for ln in lines
        if any(ln[i : i + 8] in out for i in range(max(1, len(ln) - 7)))
    ]


FORMS = {
    "lines": "\n".join,
    "crlf": "\r\n".join,
    "cr": "\r".join,
    "indented": lambda b: "\n".join("    " + x for x in b),
    "json": lambda b: json.dumps({"k": "\n".join(b)}),
    "json-in-json": lambda b: json.dumps(json.dumps({"k": "\n".join(b)})),
    "json-crlf": lambda b: json.dumps("\r\n".join(b)),
    "json-slashes": lambda b: json.dumps("\n".join(b)).replace("/", "\\/"),
    "plus-after": lambda b: (
        "String k =\n" + " +\n".join(f'  "{x}\\n"' for x in b) + ";"
    ),
    "plus-before": lambda b: (
        "String k =\n" + "\n".join(f'  + "{x}\\n"' for x in b) + ";"
    ),
    "dots": lambda b: "$k = ''\n" + "\n".join(f"  . '{x}'" for x in b) + ";",
    "list": lambda b: "[\n" + ",\n".join(f"'{x}'" for x in b) + "\n]",
    "adjacent": lambda b: "k = (\n" + "\n".join(f'  b"{x}\\n"' for x in b) + ")",
    "shifts": lambda b: "s\n" + "\n".join(f' << "{x}\\n"' for x in b) + ";",
    "continued": lambda b: 'k = "' + "\\n\\\n".join(b) + '"',
    "comments": lambda b: "\n".join("// " + x for x in b),
    "hashes": lambda b: "\n".join("# " + x for x in b),
    "yaml": lambda b: "key: |\n" + "\n".join("  " + x for x in b),
    "template": lambda b: "const k = `" + "\n".join(b) + "`;",
    "appended": lambda b: "\n".join(f'k += "{x}\\n";' for x in b),
    "called": lambda b: "\n".join(f'sb.append("{x}\\n");' for x in b),
    "spaces": lambda b: 'KEY="' + " ".join(b) + '"',
}


@pytest.mark.parametrize("cut", ["whole", "no-end", "no-begin"])
@pytest.mark.parametrize("form", FORMS)
def test_no_part_of_the_key_is_left_and_nothing_else_is_taken(form, cut):
    if (form, cut) == ("spaces", "no-begin"):
        return  # one line cut in the middle: its tools see the whole file, BEGIN and all
    before = "def before_it():\n    return someRatherLongIdentifierName\n"
    after = "\ndef after_it():\n    return anotherRatherLongIdentifier\n"
    for label in LABELS:
        for width, last in ((64, 31), (70, 3), (76, 0)):
            key = _key(width, width=width, last=last)
            block = _block(label, key)
            if label.startswith("RSA"):
                block[1:1] = [
                    "Proc-Type: 4,ENCRYPTED",
                    "DEK-Info: DES-EDE3-CBC,0123456789ABCDEF",
                    "",
                ]
            block = {
                "whole": block,
                "no-end": block[:-1],
                "no-begin": block[block.index(key[0]) :],
            }[cut]
            text = before + FORMS[form](block) + after
            out, count = mask_private_keys(text)
            assert not _seen(out, [k for k in key if len(k) >= 8]), (label, width)
            assert out.startswith(before) and out.endswith(after), (label, width)
            assert (
                len(out) == len(text)
                and out.count("\n") == text.count("\n")
                and count == 1
            )
            assert not _seen(redact_text(text), key[:-1]) and MARK in redact_text(text)


@pytest.mark.parametrize(
    "label", ["PUBLIC KEY", "RSA PUBLIC KEY", "CERTIFICATE", "PGP PUBLIC KEY BLOCK"]
)
def test_public_keys_and_certificates_stay_readable(label):
    public = "\n".join(_block(label, _key(2)))
    assert mask_private_keys(public) == (public, 0)
    key = _key(3)
    private = "\n".join(_block("PRIVATE KEY", key))
    for text in (
        private + "\n" + public,
        public + "\n" + private,
        "\n".join(_block("PRIVATE KEY", key)[:-1]) + "\n" + public,
    ):
        out, count = mask_private_keys(text)
        assert public in out and count == 1 and not _seen(out, key)


@pytest.mark.parametrize("end", ["\n", "\r\n", "\r"])
def test_a_marker_split_over_two_lines_keeps_its_line_end(end):
    text = f"{DASHES}BEGIN{end}PRIVATE KEY{DASHES}{end}" + end.join(_key())
    masked, count = mask_private_keys(text)
    assert count == 1 and len(masked) == len(text)
    assert [c for c in masked if c in "\r\n"] == [c for c in text if c in "\r\n"]


@pytest.mark.parametrize("below", ["helper", "0aB" * 20])
def test_what_stands_far_below_a_cut_key_is_no_line_of_it(below):
    lines = _key()[:-1]
    text = "\n".join([_block("PRIVATE KEY", [])[0], *lines]) + "\n" * 300 + below
    assert mask_private_keys(text)[0].endswith("\n" * 300 + below)


def test_code_that_only_names_the_markers_stays_readable():
    begin, end = _block("PRIVATE KEY", [])
    code = f'if s.startswith("{begin}"):\n    value = compute(a, b)\n    return pass_through\nok = s.endswith("{end}")\nlog("done")\n'
    out, _count = mask_private_keys(code)
    assert out.splitlines()[1:] == code.splitlines()[1:]
    # A cut key, prose right under it, and a line far below that is no part of it.
    key, far = _key(19, last=0)[:3], _key(20, 1)[0]
    text = "\n".join([begin, *key]) + "\nsome words here\n" + "word word\n" * 60 + far
    out, _count = mask_private_keys(text)
    assert not _seen(out, key) and "some words here" in out and far in out
    # No END line, and a long name alone on the next one.
    out, _count = mask_private_keys(f"# {begin}\nhandlePrivateKeyHeader\n")
    assert "handlePrivateKeyHeader" in out


@pytest.mark.parametrize(
    "piece",
    ["{b}\n", "{b} x = 1\n", "{b}\n" + "A" * 64 + "\n", "{e}\n", "{b}\nk = '\\n'\n"],
)
def test_many_blocks_that_never_end_cost_no_more_than_their_length(piece):
    begin, end = _block("PRIVATE KEY", [])
    one = piece.format(b=begin, e=end)
    took = [
        _best(lambda: mask_private_keys(one * (size // len(one))))
        for size in (50_000, 800_000)
    ]
    # Sixteen times the text: a quadratic scan takes 256 times as long.
    assert took[1] < 80 * took[0], took


WRITTEN = {
    "array on one line": lambda b: "k = [" + ", ".join(f'"{x}"' for x in b) + "]",
    "joined on one line": lambda b: "k = " + " + ".join(f'"{x}\\n"' for x in b) + ";",
    "end-of-line comments": lambda b: " // line\n".join(f'"{x}\\n" +' for x in b),
    "vb": lambda b: " & vbCrLf & _\n".join(f'"{x}"' for x in b),
    "sql": lambda b: "\n".join(f"|| '{x}' || chr(10)" for x in b),
    "eol constant": lambda b: " +\n".join(f'"{x}" + os.EOL' for x in b),
    "hex escape": lambda b: 'k="' + "\\x0a".join(b) + '"',
    "unicode escape": lambda b: 'k="' + "\\u000a".join(b) + '"',
    "octal escape": lambda b: 'k="' + "\\012".join(b) + '"',
    "xml entity": lambda b: "<k>" + "&#10;".join(b) + "</k>",
    "html break": lambda b: "<p>" + "<br>".join(b) + "</p>",
    "url": lambda b: "k=" + "%0A".join(b),
    "items": lambda b: "\n".join(f'k[{i}] = "{x}";' for i, x in enumerate(b)),
    "println": lambda b: "\n".join(f'  out.println("{x}"); // l' for x in b),
    "echo": lambda b: "\n".join(f"echo {x} >> key.pem" for x in b),
    "printf": lambda b: "\n".join(f'printf("%s\\n", "{x}");' for x in b),
    "chained": lambda b: "\n".join(f'  .append("{x}").append("\\n")' for x in b),
    "numbered": lambda b: "\n".join(f"{i:4d} | {x}" for i, x in enumerate(b)),
    "diff": lambda b: "\n".join("+" + x for x in b),
    "doc comment": lambda b: "\n".join("/// " + x for x in b),
    "batch": lambda b: "\n".join("REM " + x for x in b),
    "json object": lambda b: "\n".join(f'"l{i}": "{x}",' for i, x in enumerate(b)),
    "json, plus escaped": lambda b: "\\n".join(b).replace("+", "\\u002b"),
    "json, slash escaped": lambda b: "\\n".join(b).replace("/", "\\u002f"),
    "constants": lambda b: "\n".join(f'PART_{i} = "{x}"' for i, x in enumerate(b)),
    "markers split over strings": lambda b: (
        "\n".join(f'"{x}\\n" +' for x in b)
        .replace("BEGIN PRIVATE", 'BEGIN " + "PRIVATE')
        .replace("END PRIVATE", 'END " + "PRIVATE')
    ),
}


@pytest.mark.parametrize("width, last", [(64, 31), (70, 38), (76, 3), (32, 20)])
@pytest.mark.parametrize("form", WRITTEN)
def test_a_key_is_found_however_the_source_writes_it(form, width, last):
    key = _key(width, width=width, last=last)
    block = _block("PRIVATE KEY", key)
    for lines in (block, block[:-1], block[1:]):
        text = WRITTEN[form](lines)
        out, count = mask_private_keys(text)
        assert not _seen(out, key) and count == 1, out
        assert len(out) == len(text) and [
            i for i, c in enumerate(out) if c == "\n"
        ] == [i for i, c in enumerate(text) if c == "\n"]


# ── replies ────────────────────────────────────────────────────────────────


@pytest.fixture
def repo(tmp_path):
    src, store, key = tmp_path / "src", str(tmp_path / "store"), _key(7)
    src.mkdir()
    lines = "\n".join(_block("PRIVATE KEY", key))
    (src / "conf.py").write_bytes(
        f'# é\nSIGNING = """{lines}"""\n\n\ndef load():\n    return SIGNING\n'.encode()
    )
    got = index_folder(str(src), use_ai_summaries=False, storage_path=store)
    assert got["success"], got
    return types.SimpleNamespace(id=got["repo"], store=store, key=key, src=src)


def _clean(reply, key):
    text = json.dumps(reply, ensure_ascii=False)
    assert not _seen(text, key), text
    return text


def _served(repo, reply):
    """What the server makes of a tool's result before it leaves."""
    known, _n, _unread = mask_reply_keys(reply, {"repo": repo.id}, repo.store)
    return redact_dict(known)[0]


def test_a_line_range_that_begins_inside_the_key(repo):
    for first in range(1, 14):
        for last in (first, first + 2):
            got = get_file_content(
                repo.id, "conf.py", first, last, storage_path=repo.store
            )
            _clean(_served(repo, got), repo.key)
    raw = get_file_content(repo.id, "conf.py", storage_path=repo.store)
    whole = _served(repo, raw)["content"]
    assert MARK in whole and "def load():" in whole
    assert [len(x) for x in whole.splitlines()] == [
        len(x) for x in raw["content"].splitlines()
    ]


@pytest.mark.parametrize("context", [0, 1, 20])
def test_a_search_that_lands_inside_the_key(repo, context):
    for query, line in ((repo.key[4][10:20], 7), ("load", 15)):
        got = search_text(
            repo.id, query, context_lines=context, storage_path=repo.store
        )
        assert (
            got["result_count"] == 1 and got["results"][0]["matches"][0]["line"] == line
        )
        _clean(_served(repo, {"results": got["results"]}), repo.key)


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_reference_scan_shows_no_key_line(repo):
    (repo.src / "conf.py").write_bytes(
        (repo.src / "conf.py")
        .read_bytes()
        .replace(
            repo.key[2].encode(),
            (repo.key[2][:20] + "/Zq9/" + repo.key[2][25:]).encode(),
        )
    )
    index_folder(str(repo.src), use_ai_summaries=False, storage_path=repo.store)
    found = check_references(repo.id, "Zq9", storage_path=repo.store)[
        "content_references"
    ]
    assert _seen(json.dumps(found), repo.key)
    _clean(_served(repo, {"found": found}), repo.key)


def test_a_use_between_the_markers_is_still_a_use(tmp_path):
    """The checks read the file's own text. Masked first, a name that looks like
    key text was gone, and the delete read as safe."""
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
    from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe

    name = "Handler" + "ForTheVeryLongNamedThing2" * 2
    begin, end = _block("PRIVATE KEY", [])
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "one.py").write_text(f"def {name}():\n    return 1\n")
    (tmp_path / "src" / "two.py").write_text(
        f'from one import *\nA = "{begin}"\n{name}()\n{name}\nB = "{end}"\n'
    )
    store = str(tmp_path / "store")
    repo = index_folder(
        str(tmp_path / "src"), use_ai_summaries=False, storage_path=store
    )["repo"]
    assert name not in mask_private_keys((tmp_path / "src" / "two.py").read_text())[0]
    assert (
        check_references(repo, name, storage_path=store)["content_references"][0][
            "file"
        ]
        == "two.py"
    )
    assert (
        check_delete_safe(repo, name, storage_path=store)["verdict"] != "safe_to_delete"
    )
    assert check_rename_safe(repo, name, name + "X", storage_path=store) is not None
    found = search_text(repo, name, storage_path=store)
    assert {r["file"] for r in found["results"]} == {"one.py", "two.py"}


ORDINARY = {
    "parser.py": """def read(lines):
    inside = False
    for line in lines:
        if line == "{b}":
            inside = True
            continue
        if not inside:
            continue
        elif line == "{e}":
            break
    return inside
""",
    "fake.py": 'FAKE = """{b}\nnot a real key\nfake\n{e}"""\nFAKE2 = """{b}\nabc\ndef\n{e}"""\nLIMIT = 40\n',
    "state.py": """def step(line, state):
    if line.startswith("{b}"):
        state = "ReadingTheKeyBodyNow"
        return state
    if line.startswith("{e}"):
        state = "done"
    return state
""",
    "wrap.py": 'def wrap(privateKeyBodyBase64):\n    return f"""{b}\n{{privateKeyBodyBase64}}\n{e}"""\n',
    "wrap.js": 'const f = (x) => [\n  "{b}",\n  bodyInBase64Encoding,\n  "{e}",\n].join("\\n");\n',
    "names.py": 'MARKS = [\n    first,\n    second,\n    "{e}",\n]\n',
    "consts.go": 'package x\n\nconst (\n\tpemHeaderPrivateKey = "{b}"\n\tpemFooterPrivateKey = "{e}"\n)\n',
    "digest.py": 'SHA = "' + "a1" * 32 + '"  # PRIVATE KEY ----- see docs\n',
}


@pytest.mark.parametrize("name", ORDINARY)
def test_ordinary_code_is_served_as_it_is(tmp_path, monkeypatch, name):
    """Through the server, which masks a reply twice: a BEGIN line masked first
    left an END line alone, and the word above it was starred out."""
    begin, end = _block("PRIVATE KEY", [])
    text = ORDINARY[name]
    if name != "digest.py":
        text = text.format(b=begin, e=end)
    call = _index_for_server(tmp_path, monkeypatch, {name: text})
    got = json.loads(call("get_file_content", file_path=name))["content"]
    masked = MARK + "*" * (len(begin) - len(MARK))
    assert got.splitlines() == text.replace(begin, masked).splitlines()


def _index_for_server(tmp_path, monkeypatch, files):
    import asyncio

    from jcodemunch_mcp import server

    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("JCODEMUNCH_TOOL_SURFACE", "full")
    (tmp_path / "src").mkdir()
    for name, text in files.items():
        (tmp_path / "src" / name).write_bytes(text.encode())
    repo = index_folder(str(tmp_path / "src"), use_ai_summaries=False)["repo"]

    def call(tool, **arguments):
        reply = asyncio.run(
            server.call_tool(tool, {"repo": repo, "format": "json", **arguments})
        )
        return "\n".join(part.text for part in getattr(reply, "content", reply))

    call.repo = repo
    return call


def _pieces(key):
    """Files whose every line, node or constant holds one line of the key."""
    lines = _block("PRIVATE KEY", key)
    return {
        "parts.py": "".join(f'KEY_PART_{i} = "{x}"\n' for i, x in enumerate(lines))
        + "\n\ndef whole():\n    return KEY_PART_0 + KEY_PART_2\n",
        "grown.py": 'GROWN = ""\n' + "".join(f'GROWN += "{x}\\n"\n' for x in lines),
        "listed.py": "LISTED = []\n"
        + "".join(f'LISTED.append("{x}")\n' for x in lines),
        "user.py": "from listed import LISTED\n\n"
        + "".join(f'LISTED.append("{x}")\n' for x in lines),
        "said.py": "".join(f"# {x}\n" for x in lines) + "SAID = 1\n",
        "arr.js": "const ARR = [\n" + "".join(f'  "{x}",\n' for x in lines) + "];\n",
        "one.js": "const ONE = " + " + ".join(f'"{x}\\n"' for x in lines) + ";\n",
        "enum.ts": "export enum KeyPart {\n"
        + "".join(f'  P{i} = "{x}",\n' for i, x in enumerate(lines))
        + "}\n",
    }


PIECE_CALLS = [
    ("search_ast", {"pattern": "string:/./", "max_results": 200}),
    ("search_ast", {"pattern": "call:*.append", "max_results": 200}),
    ("search_ast", {"pattern": "comment:/[A-Za-z0-9]{8}/", "max_results": 200}),
    (
        "plan_refactoring",
        {"symbol": "GROWN", "refactor_type": "rename", "new_name": "OTHER"},
    ),
    (
        "plan_refactoring",
        {"symbol": "LISTED", "refactor_type": "rename", "new_name": "OTHER"},
    ),
    ("get_blast_radius", {"symbol": "LISTED", "include_source": True}),
    ("check_references", {"identifier": "LISTED"}),
    (
        "search_symbols",
        {"query": "KEY_PART", "detail_level": "full", "max_results": 50},
    ),
    ("get_file_outline", {"file_path": "parts.py"}),
    ("get_symbol_source", {"symbol_id": "enum.ts::KeyPart#type"}),
    ("get_file_outline", {"file_path": "one.js"}),
    ("get_ranked_context", {"query": "key part whole"}),
    ("get_file_content", {"file_path": "parts.py", "start_line": 4, "end_line": 4}),
]


@pytest.mark.parametrize(
    "call", range(len(PIECE_CALLS)), ids=lambda i: f"{PIECE_CALLS[i][0]}-{i}"
)
def test_a_piece_of_a_key_is_known_by_its_file(tmp_path, monkeypatch, call):
    """These tools cut a file into lines, nodes or constants, and a piece has no
    BEGIN line: each returned the whole key, one line at a time."""
    key = _key(12)
    serve = _index_for_server(tmp_path, monkeypatch, _pieces(key))
    tool, arguments = PIECE_CALLS[call]
    assert not _seen(serve(tool, **arguments), key)
    monkeypatch.setenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", "0")
    raw = serve(tool, **arguments)
    assert "error" not in raw[:60] and _seen(raw, key), raw[:300]


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_file_changed_on_disk_is_read_from_there_too(tmp_path, monkeypatch):
    """`search_ast` cuts the file on disk, which can hold a key the index's copy lacks."""
    old, new = _key(15), _key(16)
    serve = _index_for_server(tmp_path, monkeypatch, _pieces(old))
    (tmp_path / "src" / "listed.py").write_bytes(_pieces(new)["listed.py"].encode())
    out = serve("search_ast", pattern="call:*.append", max_results=200)
    assert "LISTED.append" in out and not _seen(out, old + new)


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_file_gone_from_the_disk_is_known_by_the_index(tmp_path, monkeypatch):
    key = _key(28)
    serve = _index_for_server(tmp_path, monkeypatch, _pieces(key))
    (tmp_path / "src" / "parts.py").unlink()
    out = serve("get_file_outline", file_path="parts.py")
    assert "KEY_PART_3" in out and not _seen(out, key)
    assert "masking_notice" not in out  # it was read, so nothing had to be guessed


def test_the_reply_counts_a_masked_piece(tmp_path, monkeypatch):
    from jcodemunch_mcp import config

    monkeypatch.setitem(config._GLOBAL_CONFIG, "meta_fields", None)
    serve = _index_for_server(tmp_path, monkeypatch, _pieces(_key(17)))
    got = json.loads(
        serve("get_file_content", file_path="parts.py", start_line=4, end_line=4)
    )
    assert got["_meta"]["secrets_redacted"] == 1


def test_a_reply_reads_each_file_once_and_only_when_it_may_hold_key_text(
    tmp_path, monkeypatch
):
    from jcodemunch_mcp import key_files

    serve = _index_for_server(
        tmp_path,
        monkeypatch,
        {**_pieces(_key(13)), "plain.py": "def plain():\n    return 1\n"},
    )
    read, real = [], key_files.key_pieces
    monkeypatch.setattr(
        key_files, "key_pieces", lambda texts: read.append(1) or real(texts)
    )
    key_files._cache.clear()
    serve("get_symbol_source", symbol_id="plain.py::plain#function")
    assert not key_files._cache
    for _ in range(2):
        serve(
            "search_symbols",
            query="KEY_PART",
            detail_level="full",
            max_results=50,
            file_pattern="parts.py",
        )
    assert 0 < len(read) <= 2  # the index's copy and the file on disk


REPLIES = {
    "search_symbols": {"query": "SIGNING"},
    "get_file_outline": {"file_path": "conf.py"},
    "get_context_bundle": {"symbol_id": "ID"},
    "get_symbol_source": {"symbol_id": "ID"},
    "get_ranked_context": {"query": "signing key load"},
    "get_repo_map": {},
    "get_repo_outline": {},
    "digest": {},
    "assemble_task_context": {"task": "explain how SIGNING is used by load"},
    "find_references": {"identifier": "SIGNING"},
    "check_references": {"identifier": "SIGNING"},
    "get_blast_radius": {"symbol": "SIGNING"},
    "get_related_symbols": {"symbol_id": "ID"},
    "plan_refactoring": {
        "symbol": "SIGNING",
        "refactor_type": "rename",
        "new_name": "SIGNER",
    },
    "winnow_symbols": {
        "criteria": [{"axis": "name", "op": "matches", "value": "SIGNING|Conf|load"}]
    },
    "search_text": {"query": "SIGNING", "context_lines": 9},
    "get_file_content": {"file_path": "conf.py", "start_line": 5, "end_line": 12},
}


@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("tool", REPLIES)
def test_no_reply_shows_a_signature_or_summary_stored_with_the_key(
    tmp_path, monkeypatch, tool
):
    """The index holds the raw signature, docstring and summary, as every earlier
    version stored them. They are masked on the way out; nothing is rebuilt."""
    import asyncio
    import sqlite3

    from jcodemunch_mcp import server

    key = _key(12)
    block = _block("PRIVATE KEY", key)
    value = json.dumps("\n".join(block))
    doc = "\n".join("    " + line for line in block)
    src = tmp_path / "src"
    src.mkdir()
    (src / "conf.py").write_text(
        f"SIGNING = {value}\n\n\nclass Conf:\n    KEY: str = {value}\n\n\n"
        f'def load(key={value}):\n    """\n{doc}\n    """\n    return SIGNING, key\n'
    )
    (src / "use.py").write_text(
        "from conf import SIGNING, load\n\n\ndef go():\n    return load(SIGNING)\n"
    )
    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    repo = index_folder(str(src), use_ai_summaries=False)["repo"]
    for db in (tmp_path / "store").glob("*.db"):
        con = sqlite3.connect(db)
        if "symbols" in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}:
            with con:
                con.execute("UPDATE symbols SET summary = ?", ("Holds " + value,))
            stored = "".join(
                str(r) for r in con.execute("SELECT signature, summary FROM symbols")
            )
            assert _seen(stored, key) == key  # the index was not changed
        con.close()
    from jcodemunch_mcp.storage.sqlite_store import _cache_clear

    _cache_clear()
    symbol_id = search_symbols(repo, "SIGNING")["results"][0]["id"]
    arguments = {k: symbol_id if v == "ID" else v for k, v in REPLIES[tool].items()}
    reply = asyncio.run(server.call_tool(tool, {"repo": repo, **arguments}))
    content = getattr(reply, "content", reply)
    text = "\n".join(part.text for part in content)
    assert '"error"' not in text[:200], text[:400]
    assert not _seen(text, key), text


def test_symbol_source_in_every_shape(repo):
    ids = [
        s["id"]
        for s in search_symbols(repo.id, "SIGNING", storage_path=repo.store)["results"]
    ]
    assert ids
    load = search_symbols(repo.id, "load", storage_path=repo.store)["results"][0]["id"]
    for options in (
        {},
        {"source_start_line": 5, "source_end_line": 7},
        {"max_source_lines": 4},
        {"context_lines": 30},
    ):
        for symbol in (ids[0], load):
            got = get_symbol_source(repo.id, symbol, storage_path=repo.store, **options)
            _clean(_served(repo, got), repo.key)
    _clean(
        _served(repo, get_context_bundle(repo.id, ids[0], storage_path=repo.store)),
        repo.key,
    )
    _clean(
        _served(
            repo, get_ranked_context(repo.id, "signing load", storage_path=repo.store)
        ),
        repo.key,
    )
    _clean(
        _served(
            repo,
            search_symbols(
                repo.id, "SIGNING", detail_level="full", storage_path=repo.store
            ),
        ),
        repo.key,
    )


def test_the_lines_around_a_symbol_can_begin_inside_the_key(repo):
    load = search_symbols(repo.id, "load", storage_path=repo.store)["results"][0]["id"]
    for around in range(4, 9):
        got = get_symbol_source(
            repo.id, load, context_lines=around, storage_path=repo.store
        )
        assert _seen(got["context_before"], repo.key)
        _clean(_served(repo, got), repo.key)


def test_a_masked_symbol_still_verifies(repo):
    sid = search_symbols(repo.id, "SIGNING", storage_path=repo.store)["results"][0][
        "id"
    ]
    got = get_symbol_source(repo.id, sid, verify=True, storage_path=repo.store)
    assert got["content_verified"] is True and MARK in _served(repo, got)["source"]


def test_the_reply_says_something_was_masked(repo):
    got = get_file_content(repo.id, "conf.py", 5, 6, storage_path=repo.store)
    assert mask_reply_keys(got, {"repo": repo.id}, repo.store)[1] == 1


def test_the_switch_still_turns_it_off(repo, monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", "0")
    assert (
        repo.key[3]
        in get_file_content(repo.id, "conf.py", storage_path=repo.store)["content"]
    )


# ── what leaves the machine ────────────────────────────────────────────────


class _Remote:
    """Any OpenAI-shaped client: it keeps what it was sent."""

    def __init__(self):
        self.sent = []

    def __getattr__(self, _name):
        return self

    def create(self, **kwargs):
        self.sent.append(kwargs)
        message = types.SimpleNamespace(message=types.SimpleNamespace(content="ok"))
        data = [
            types.SimpleNamespace(embedding=[0.0]) for _ in kwargs.get("input") or ()
        ]
        return types.SimpleNamespace(choices=[message], data=data, content=b"")


@pytest.mark.parametrize("stream", [False, True])
def test_gcm_masks_context_question_and_history(repo, monkeypatch, stream):
    from jcodemunch_mcp.groq import inference
    from jcodemunch_mcp.groq.config import GcmConfig
    from jcodemunch_mcp.groq.retriever import retrieve_context

    remote = _Remote()
    monkeypatch.setattr(inference, "_get_client", lambda cfg: remote)
    if stream:
        monkeypatch.setattr(
            remote, "create", lambda **kw: remote.sent.append(kw) or [], raising=False
        )
    monkeypatch.setenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", "0")
    context, _raw = retrieve_context(repo.id, "signing load", storage_path=repo.store)
    assert not _seen(context, repo.key) and "def load" in context
    question, earlier = (
        "\n".join(_block("PRIVATE KEY", _key(8))),
        "\n".join(_block("EC PRIVATE KEY", _key(9))),
    )
    ask = inference.ask_stream if stream else inference.ask
    # The switch is about replies to the local agent; what is sent stays masked.
    raw = (repo.src / "conf.py").read_text(encoding="utf-8")
    list(
        ask(
            GcmConfig(groq_api_key="x"),
            context + raw,
            question,
            [{"role": "user", "content": earlier}],
        )
        or ()
    )
    text = json.dumps(remote.sent[0]["messages"])
    assert not _seen(text, repo.key + _key(8) + _key(9))
    assert text.count(MARK) >= 3 and "def load():" in text


@pytest.mark.parametrize("module", ["voice", "explainer"])
def test_text_sent_to_be_spoken_is_masked(module):
    import ast
    import importlib.util
    from pathlib import Path

    path = Path(importlib.util.find_spec(f"jcodemunch_mcp.groq.{module}").origin)
    sends = [
        ast.unparse(kw.value)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith("speech.create")
        for kw in node.keywords
        if kw.arg == "input"
    ]
    assert sends == ["redact_text(text)"]


def test_a_remote_embedding_provider_gets_no_key(monkeypatch):
    from jcodemunch_mcp.tools import embed_repo

    remote, key = _Remote(), _key(4)
    monkeypatch.setitem(
        sys.modules, "openai", types.SimpleNamespace(OpenAI=lambda **kw: remote)
    )
    seen = []
    google = types.ModuleType("google")
    google.generativeai = types.SimpleNamespace(
        configure=lambda **kw: None,
        embed_content=lambda **kw: seen.append(kw["content"]) or {"embedding": [0.0]},
    )
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.generativeai", google.generativeai)
    text = "SIGNING = " + json.dumps("\n".join(_block("PRIVATE KEY", key)))
    for provider in ("openai", "gemini"):
        embed_repo.embed_texts([text], provider, "m")
    sent = json.dumps([remote.sent[0]["input"], seen])
    assert sent.count("SIGNING = ") == 2 and MARK in sent and not _seen(sent, key)


@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("route", ["embed_repo", "search_symbols"])
def test_the_symbols_sent_to_be_embedded_hold_no_piece_of_a_key(
    tmp_path, monkeypatch, route
):
    """Each constant holds one line; a signature cut inside a line stands before
    the summary."""
    from jcodemunch_mcp.tools import embed_repo

    key, sent, store = _key(14), [], str(tmp_path / "store")
    files = {
        **_pieces(key),
        "tpl.js": "const TPL = `" + "\n".join(_block("PRIVATE KEY", key)) + "`;\n",
    }
    (tmp_path / "src").mkdir()
    for name, text in files.items():
        (tmp_path / "src" / name).write_bytes(text.encode())
    repo = index_folder(
        str(tmp_path / "src"), use_ai_summaries=False, storage_path=store
    )["repo"]
    monkeypatch.setattr(
        embed_repo, "_detect_provider_detailed", lambda: (("openai", "m"), "", [])
    )
    monkeypatch.setattr(
        embed_repo,
        "_embed_openai",
        lambda texts, model: sent.extend(texts) or [[1.0, 0.5]] * len(texts),
    )
    if route == "embed_repo":
        embed_repo.embed_repo(repo, storage_path=store)
    else:
        search_symbols(repo, "key part", semantic=True, storage_path=store)
    text = "\n".join(sent)
    assert "KEY_PART_3" in text and "TPL" in text and not _seen(text, key), text


def test_a_summarizer_prompt_holds_no_key():
    from jcodemunch_mcp.parser.symbols import Symbol
    from jcodemunch_mcp.summarizer.batch_summarize import BaseSummarizer

    key = _key(5)
    value = json.dumps("\n".join(_block("PRIVATE KEY", key)))
    symbol = Symbol(
        id="a",
        file="a.py",
        name="SIGNING",
        qualified_name="SIGNING",
        kind="constant",
        language="python",
        signature=f"SIGNING = {value}",
    )
    prompt = BaseSummarizer._build_prompt(
        BaseSummarizer.__new__(BaseSummarizer), [symbol]
    )
    assert MARK in prompt and "SIGNING = " in prompt and not _seen(prompt, key)


def test_a_summarizer_context_line_and_a_cut_body_hold_no_key(monkeypatch):
    """A body that begins inside the key has no BEGIN line."""
    from jcodemunch_mcp.parser.symbols import Symbol
    from jcodemunch_mcp.summarizer.batch_summarize import BaseSummarizer

    key = _key(8)
    block = "\n".join(_block("PRIVATE KEY", key))
    text = f'K = """{block}"""\n'
    symbol = Symbol(
        id="a",
        file="a.py",
        name="part",
        qualified_name="part",
        kind="constant",
        language="python",
        signature="part",
        ecosystem_context=f"note: {block}",
        byte_offset=text.index(key[1]) + 8,
        byte_length=200,
    )
    summarizer = BaseSummarizer()
    summarizer.source_for = lambda _file: text
    monkeypatch.setattr(summarizer, "_body_chars", lambda: 500)
    prompt = summarizer._build_prompt([symbol])
    assert "note: " in prompt and "***" in prompt.split("Input:")[1]
    assert not _seen(prompt, key), prompt
    # Other credentials too.
    token = "gh" + "p_" + "a1B2" * 9
    symbol.signature = f'TOKEN = "{token}"'
    assert token not in summarizer._build_prompt([symbol])
    # One line of the key is the whole signature: only the file says what it is.
    symbol.signature = f'PART_3 = "{key[3]}"'
    assert not _seen(summarizer._build_prompt([symbol]), key)


@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("on", [True, False])
def test_the_snapshot_a_hook_writes_holds_no_key(tmp_path, monkeypatch, on):
    """A stored summary goes into it without passing the server's redaction."""
    import sqlite3

    from jcodemunch_mcp.cli.hooks.landmarks import _build_landmark_section
    from jcodemunch_mcp.storage.sqlite_store import _cache_clear

    key, token = (
        _key(9),
        "gh"
        + "p_"
        + "".join(_key(10, 1, 35, 1))[:36].translate(str.maketrans("+/=", "abc")),
    )
    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    src = tmp_path / "src"
    src.mkdir()
    (src / "conf.py").write_text(
        "def load():\n    return 1\n" + _pieces(key)["parts.py"]
    )
    (src / "use.py").write_text(
        "from conf import load\n\n\ndef go():\n    return load()\n"
    )
    assert index_folder(str(src), use_ai_summaries=False)["success"]
    summary = "Holds " + json.dumps("\n".join(_block("PRIVATE KEY", key))) + " " + token
    summary += " " + key[5]  # one line, known by the file alone
    for db in (tmp_path / "store").glob("*.db"):
        con = sqlite3.connect(db)
        if "symbols" in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}:
            with con:
                con.execute(
                    "UPDATE symbols SET summary = ? WHERE file = 'conf.py'", (summary,)
                )
        con.close()
    _cache_clear()
    if not on:
        monkeypatch.setenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", "0")
    said = _build_landmark_section(
        context={"files_edited": [{"file": "conf.py"}], "files_accessed": []}
    )
    assert "Holds " in said, said
    assert (token in said) is (key[2] in said) is (key[5] in said) is (not on)


def test_a_file_the_index_does_not_hold_is_asked_too(tmp_path, monkeypatch):
    """`get_project_intel` reads these from the disk; the index has no entry."""
    key = _key(20)
    lines = _block("PRIVATE KEY", key)
    env = "".join(f"KEY_PART_{i}={x}\n" for i, x in enumerate(lines))
    files = {"a.py": "def a():\n    return 1\n", ".env.example": env}
    serve = _index_for_server(tmp_path, monkeypatch, files)
    out = serve("get_project_intel")
    assert "KEY_PART_3" in out and not _seen(out, key), out
    monkeypatch.setenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", "0")
    assert _seen(serve("get_project_intel"), key)


@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("copy", ["on-disk", "gone"])
@pytest.mark.parametrize("route", ["embed_repo", "search_symbols", "summarize_repo"])
def test_no_copy_in_the_index_is_no_reason_to_send_a_key(
    tmp_path, monkeypatch, route, copy
):
    """`cache_mode: metadata_only` keeps signatures and no text to learn from."""
    import shutil

    from jcodemunch_mcp.parser.symbols import Symbol
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.summarizer.batch_summarize import BaseSummarizer
    from jcodemunch_mcp.tools import embed_repo

    key, sent, store = _key(21), [], str(tmp_path / "store")
    src = tmp_path / "src"
    src.mkdir()
    named = "\n\ndef Base64Decoder9():\n    return 1\n"
    (src / "parts.py").write_bytes((_pieces(key)["parts.py"] + named).encode())
    repo = index_folder(str(src), use_ai_summaries=False, storage_path=store)["repo"]
    owner, name = repo.split("/", 1)
    holder = IndexStore(base_path=store)
    shutil.rmtree(holder._sqlite._content_dir(owner, name))
    if copy == "gone":
        (src / "parts.py").unlink()
    if route == "summarize_repo":
        summarizer = BaseSummarizer(repo=str(src))
        hashes = holder.load_index(owner, name).file_hashes
        summarizer.source_for = lambda file: holder.text_as_indexed(
            owner, name, file, hashes.get(file), str(src)
        )
        symbols = [
            Symbol(
                s["id"],
                s["file"],
                s["name"],
                s["name"],
                s["kind"],
                "python",
                s["signature"],
            )
            for s in holder.load_index(owner, name).symbols
        ]
        sent.append(summarizer._build_prompt(symbols))
    else:
        monkeypatch.setattr(
            embed_repo, "_detect_provider_detailed", lambda: (("openai", "m"), "", [])
        )
        monkeypatch.setattr(
            embed_repo,
            "_embed_openai",
            lambda texts, model: sent.extend(texts) or [[1.0, 0.5]] * len(texts),
        )
        if route == "embed_repo":
            embed_repo.embed_repo(repo, storage_path=store)
        else:
            search_symbols(repo, "key part", semantic=True, storage_path=store)
    text = "\n".join(sent)
    assert "KEY_PART_3" in text and not _seen(text, key), text
    # With the file to ask, a name that only looks like key text is sent as it is.
    assert ("def Base64Decoder9()" in text) is (copy == "on-disk"), text


@pytest.mark.parametrize("width", [32, 64, 70])
@pytest.mark.parametrize("at", [0, 1, 4, 7])
def test_a_line_without_a_digit_is_still_a_line_of_the_key(width, at):
    """One 64-character line in about 50,000 has none, one of 32 in about 200."""
    lines = _key(22, 8, width)
    lines[at] = "".join("qWeRtYuIoP"[i % 10] for i in range(width))
    for text in (_block("PRIVATE KEY", lines), _block("PRIVATE KEY", lines)[:-1]):
        masked, _ = mask_private_keys("\n".join(text))
        if at == 0 or text[-1].startswith(DASHES) or width >= 40:
            assert not _seen(masked, lines), masked


@pytest.mark.parametrize("cut", ["whole", "noend", "nobegin"])
def test_no_random_key_leaves_a_line(cut):
    """A key line is random: a rule about its characters fails for some keys."""
    rng = random.Random(cut)
    joined = [
        "\n".join,
        "\\n".join,
        lambda b: "\n".join(f"K{i}={x}" for i, x in enumerate(b)),
        lambda b: "[\n" + "\n".join(f'  "{x}",' for x in b) + "\n]",
    ]
    for n in range(2000):
        width = rng.choice([32, 64, 70, 76])
        count = rng.choice([3, 12]) if width == 32 else rng.choice([1, 2, 12])
        key = _key(rng.random(), count, width, rng.randint(9, width - 2))
        if count > 3 and n % 3 == 0:
            key[rng.randrange(count)] = "".join(
                rng.choices(string.ascii_letters, k=width)
            )
        block = _block("PRIVATE KEY", key)
        block = {"whole": block, "noend": block[:-1], "nobegin": block[1:]}[cut]
        masked, _ = mask_private_keys(rng.choice(joined)(block))
        assert not _seen(masked, key), (block, masked)


@pytest.mark.parametrize("fault", ["file", "index", "masking"])
def test_what_cannot_be_checked_is_masked_and_said(tmp_path, monkeypatch, fault):
    from jcodemunch_mcp import key_files
    from jcodemunch_mcp.storage import IndexStore

    key = _key(23)
    serve = _index_for_server(tmp_path, monkeypatch, _pieces(key))
    key_files._cache.clear()

    def fail(*args, **kwargs):
        raise PermissionError("locked")

    if fault == "file":
        monkeypatch.setattr(key_files, "key_pieces", fail)
    elif fault == "index":
        monkeypatch.setattr(IndexStore, "open_selective", fail)
    else:
        monkeypatch.setattr(key_files, "mask_reply_keys", fail)
    got = json.loads(serve("search_text", query="LISTED.append"))
    assert "could not be read" in got["masking_notice"]
    assert not _seen(json.dumps(got), [line for line in key if len(line) >= 40])


@pytest.mark.usefixtures("the_disk_confirms")
def test_no_text_of_a_repository_makes_the_server_ask_for_a_path_outside_it(
    tmp_path, monkeypatch
):
    """Joined to a folder, `//host/share/x.js` drops the folder; Windows then
    contacts the host and offers it the user's login."""
    import builtins
    import io
    import os
    import pathlib

    names = [
        "//files.example.invalid/share/lib.js",
        "\\\\files.example.invalid\\share\\lib.js",
        "C:/outside.txt",
        "/outside.txt",
        "src/../../outside.txt",
        "src//files.example.invalid/x",
        "//?/UNC/files.example.invalid/share/lib.js",
        "//?/C:/outside.txt",
        "//./COM1",
        "\\\\.\\COM1",
        "src/COM1",
        "src/aux.txt",
        "src/link/outside.txt",
        "file://files.example.invalid/share/lib.js",
    ]
    text = "\n".join(f"// {name}\n{name}" for name in names)
    serve = _index_for_server(
        tmp_path,
        monkeypatch,
        {"a.js": f"{text}\nconst utf8Decoder2X = 1; // files outside example\n"},
    )
    (tmp_path / "src" / "src").mkdir()
    (tmp_path / "outside.txt").write_text("x")
    (tmp_path / "far").mkdir()
    (tmp_path / "far" / "outside.txt").write_text("x")
    _link(tmp_path / "src" / "src" / "link", tmp_path / "far")
    asked = []

    def spy(owner, name):
        real = getattr(owner, name)

        def call(path, *args, **kwargs):
            asked.append(str(path).replace("\\", "/"))
            if "example.invalid" in asked[-1]:
                raise FileNotFoundError(
                    path
                )  # checked below: the server survives a failure here
            return real(path, *args, **kwargs)

        monkeypatch.setattr(owner, name, call)

    for name in ("stat", "lstat", "listdir", "scandir", "open", "readlink"):
        spy(os, name)
    for owner in (builtins, io):
        spy(owner, "open")
    for name in ("isfile", "exists", "isdir", "realpath"):
        spy(os.path, name)
    spy(pathlib.Path, "resolve")
    out = serve("search_text", query="outside", context_lines=20)
    assert "example.invalid" in out and "utf8Decoder2X" in out
    assert asked
    assert not [
        path
        for path in asked
        if path.endswith("outside.txt") or "example.invalid" in path
    ]
    if sys.platform == "win32":  # elsewhere these are names like any other
        assert not [path for path in asked if path.endswith(("COM1", "aux.txt"))]


def _link(at, to):
    """A folder link; on Windows a junction, which needs no special right."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(to), str(at))
    else:
        at.symlink_to(to)


def test_a_file_behind_a_link_is_not_the_projects_own(tmp_path):
    """A repository can hold a link to anywhere."""
    from jcodemunch_mcp.key_files import _is_own_file

    root, other = tmp_path / "root", tmp_path / "other"
    (root / "real").mkdir(parents=True)
    other.mkdir()
    for folder in (root / "real", other):
        (folder / "x.txt").write_text("x")
    _link(root / "link", other)
    assert (root / "link" / "x.txt").read_text() == "x"
    assert _is_own_file(str(root), "real/x.txt")
    assert _is_own_file(str(root), "link/x.txt") is None
    assert _is_own_file(str(root), "link") is False
    for name in (
        "real",
        "real/../real/x.txt",
        "real//x.txt",
        "real/x.txt:s",
        "/real/x.txt",
        "real\\x.txt",
        "",
    ):
        assert _is_own_file(str(root), name) is False, name


def test_a_file_kept_in_a_cloud_is_read(tmp_path, monkeypatch):
    """Its tag is no link's. Every file of a synced folder has one."""
    import os

    from jcodemunch_mcp import key_files

    (tmp_path / "x.txt").write_text("x")
    real = os.lstat(tmp_path / "x.txt")
    for tag, own in ((0x9000001A, True), (0xA0000003, None), (0xA000000C, None)):
        state = SimpleNamespace(
            st_mode=real.st_mode, st_size=real.st_size, st_reparse_tag=tag
        )
        with monkeypatch.context() as patch:
            patch.setattr(os, "lstat", lambda path, state=state: state)
            assert key_files._is_own_file(str(tmp_path), "x.txt") is own, hex(tag)


@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("stored", [True, False])
def test_an_indexed_folder_that_became_a_link_is_not_followed(
    tmp_path, monkeypatch, stored
):
    """The index's own copy still tells the key. With none, all is masked that
    may be a part of one."""
    import shutil

    from jcodemunch_mcp import key_files, security
    from jcodemunch_mcp.storage import IndexStore

    key = _key(61)
    files = {f"sub/{name}": text for name, text in _pieces(key).items()}
    (tmp_path / "src" / "sub").mkdir(parents=True)
    for name, text in files.items():
        (tmp_path / "src" / name).write_bytes(text.encode())
    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    repo = index_folder(str(tmp_path / "src"), use_ai_summaries=False)["repo"]
    if not stored:  # as `cache_mode: metadata_only` leaves it
        shutil.rmtree(IndexStore()._sqlite._content_dir(*repo.split("/", 1)))
    shutil.copytree(tmp_path / "src" / "sub", tmp_path / "far")
    shutil.rmtree(tmp_path / "src" / "sub")
    _link(tmp_path / "src" / "sub", tmp_path / "far")
    key_files._cache.clear()
    asked, real = [], security.resolve_within
    monkeypatch.setattr(
        security,
        "resolve_within",
        lambda base, *args, **kwargs: asked.append(base) or real(base, *args, **kwargs),
    )
    reply = {"repo": repo, "file": "sub/parts.py", "text": f'"{key[1]}"'}
    out, count, unread = key_files.mask_reply_keys(reply, {})
    assert count and not _seen(json.dumps(out), key)
    assert unread is not stored
    assert out["file"] == "sub/parts.py"
    assert tmp_path / "src" not in asked  # resolving asks for what a link names


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_file_a_link_leads_to_counts_as_not_read(tmp_path, monkeypatch):
    """`get_project_intel` reads a linked `.env.example`; the masking does not."""
    from jcodemunch_mcp.key_files import mask_reply_keys

    key = _key(62)
    serve = _index_for_server(tmp_path, monkeypatch, {"a.py": "A = 1\n"})
    (tmp_path / "far").mkdir()
    (tmp_path / "far" / ".env.example").write_text("\n".join(key))
    _link(tmp_path / "src" / "deploy", tmp_path / "far")
    for name, found in (("deploy/.env.example", True), ("deploy", False)):
        reply = {"repo": serve.repo, "file": name, "text": key[1]}
        out, count, unread = mask_reply_keys(reply, {})
        assert (bool(count), unread, bool(_seen(out["text"], key))) == (
            found,
            found,
            not found,
        ), name


def test_a_path_of_the_index_on_another_share_is_not_asked_for(tmp_path, monkeypatch):
    """A git tree can hold a file named `\\\\host\\share\\x.py`, so an index can."""
    import ntpath
    import os

    from jcodemunch_mcp.key_files import _behind_a_link
    from jcodemunch_mcp.security import resolve_within

    asked = []

    def spy(owner, name):
        real = getattr(owner, name)

        def call(path, *args, **kwargs):
            asked.append(str(path).replace("\\", "/"))
            if "example.invalid" in asked[-1]:
                raise FileNotFoundError(path)
            return real(path, *args, **kwargs)

        monkeypatch.setattr(owner, name, call)

    for name in ("stat", "lstat", "readlink"):
        spy(os, name)
    if sys.platform == "win32":
        spy(ntpath, "_getfinalpathname")
        spy(ntpath, "_nt_readlink")
    for name in (
        "\\\\files.example.invalid\\share\\b.py",
        "//files.example.invalid/share/b.py",
        "\\\\?\\UNC\\files.example.invalid\\share\\b.py",
    ):
        found = resolve_within(tmp_path, name)
        assert found is None or tmp_path in found.parents
        if sys.platform == "win32":
            assert found is None
            with pytest.raises((ValueError, FileNotFoundError)):
                _behind_a_link(str(tmp_path), name)
            assert not [path for path in asked if path.startswith("//")]
    assert resolve_within(tmp_path, "a/b.py") == tmp_path.resolve() / "a" / "b.py"
    assert resolve_within(tmp_path, str(tmp_path / "a.py")) is not None


def test_a_repo_named_in_a_reply_is_a_name_and_never_a_path():
    from jcodemunch_mcp.key_files import _repos

    reply = {
        "rows": [
            {"repo": name}
            for name in (
                "o/r",
                "local/r-1",
                "//h/s",
                "C:/x",
                "../x",
                "a/b/c",
                "\\\\h\\s",
            )
        ]
    }
    assert _repos(reply, {}) == {"o/r", "local/r-1"}


@pytest.mark.parametrize("size", ["small", "large"])
def test_a_large_file_that_a_reply_only_names_is_not_read(tmp_path, monkeypatch, size):
    import pathlib

    from jcodemunch_mcp import key_files

    files = {
        "n.py": '"""\ndata.bin\n"""\nutf8Decoder2X = 1\n',
        "data.bin": "x" * 50,
    }
    serve = _index_for_server(tmp_path, monkeypatch, files)
    monkeypatch.setattr(key_files, "_OUTSIDE_LARGEST", 49 if size == "large" else 50)
    key_files._cache.clear()
    serve("search_text", query="data.bin", context_lines=5)
    read = [pathlib.Path(stamp[0]).name for stamp in key_files._cache]
    assert "n.py" in read and ("data.bin" in read) is (size == "small")
    monkeypatch.setattr(key_files, "_LARGEST", 10)
    key_files._cache.clear()
    with pytest.raises(OSError):
        key_files._pieces_of(tmp_path / "src" / "n.py")


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_path_stays_readable_and_no_notice_comes_without_a_mask(
    tmp_path, monkeypatch
):
    """An index with no text and no folder: a starter pack, a moved project."""
    import shutil

    from jcodemunch_mcp.storage import IndexStore

    path = "Base64StreamEncoderForAllOfTheCompanys9Projects.py"
    files = {
        path: "def utf8Decode7(value):\n    return value\n",
        "k.py": f'KEY_1 = "{_key(30)[0]}"\n',
    }
    serve = _index_for_server(tmp_path, monkeypatch, files)
    shutil.rmtree(IndexStore()._sqlite._content_dir(*serve.repo.split("/", 1)))
    shutil.rmtree(tmp_path / "src")
    got = json.loads(serve("search_symbols", query="utf8Decode7"))
    assert got["results"][0]["id"].startswith(path) and "masking_notice" not in got
    got = json.loads(serve("search_symbols", query="KEY_1", detail_level="full"))
    assert "masking_notice" in got and not _seen(json.dumps(got), _key(30))


def test_a_reply_whose_masking_fails_is_not_served(tmp_path, monkeypatch):
    serve = _index_for_server(tmp_path, monkeypatch, _pieces(_key(24)))

    def fail(*args, **kwargs):
        raise RuntimeError("no")

    monkeypatch.setattr(redact, "redact_dict", fail)
    out = serve("get_file_content", file_path="parts.py")
    assert "was not sent" in out and "KEY_PART" not in out


def test_a_piece_is_known_as_a_parser_gives_it():
    """The file writes `\\/` and `\\u002b`; a parsed value holds `/` and `+`."""
    from jcodemunch_mcp.private_keys import key_pieces, mask_pieces

    key = [line[:20] + "/ab+" + line[24:] for line in _key(25)]
    written = (
        "\\n".join(_block("PRIVATE KEY", key))
        .replace("/", "\\/")
        .replace("+", "\\u002b")
    )
    pieces = key_pieces([f'{{"key": "{written}"}}'])
    assert not _seen(mask_pieces(f"value {key[2]} end", pieces)[0], key)


def test_a_reply_that_names_many_files_reads_them_once():
    """With room for fewer files than one reply names, each call read them all again."""
    from jcodemunch_mcp import key_files

    read = []

    class File(str):
        def stat(self):
            return types.SimpleNamespace(st_mtime_ns=1, st_size=1)

        def read_bytes(self):
            read.append(self)
            return b"x = 1"

    key_files._cache.clear()
    for _ in range(2):
        for i in range(20_000):
            assert key_files._pieces_of(File(f"m{i}.py"))[0] is key_files.NO_KEYS
    assert len(read) == 20_000
    key_files._cache.clear()


def test_words_that_are_no_key_cost_no_search_through_every_key():
    from jcodemunch_mcp.private_keys import key_pieces, mask_pieces

    text = " ".join(_key(27, 2000))
    took = []
    for lines in (20, 4000):
        pieces = key_pieces(["\n".join(_block("PRIVATE KEY", _key(26, lines)))])
        assert mask_pieces(text, pieces) == (text, 0)
        took.append(_best(lambda: mask_pieces(text, pieces)))
    # 200 times the keys: a search through all of them takes 100 times as long or more.
    assert took[1] < 20 * took[0], took


def test_a_runtime_trace_holds_no_key():
    from jcodemunch_mcp.runtime.redact import _redact_string

    key = _key(6)
    out, fired = _redact_string("\n".join(_block("RSA PRIVATE KEY", key)))
    assert "private_key" in fired and not _seen(out, key)


def test_the_one_pattern_does_not_come_back():
    assert "private_key" not in dict(redact._PATTERNS)
