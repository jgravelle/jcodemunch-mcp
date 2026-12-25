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
import time
import types

import pytest

from jcodemunch_mcp import redact
from jcodemunch_mcp.redact import mask_private_keys, redact_dict, redact_text
from jcodemunch_mcp.tools.check_references import check_references
from jcodemunch_mcp.tools.get_context_bundle import get_context_bundle
from jcodemunch_mcp.tools.get_file_content import get_file_content
from jcodemunch_mcp.tools.get_ranked_context import get_ranked_context
from jcodemunch_mcp.tools.get_symbol import get_symbol_source
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.search_symbols import search_symbols
from jcodemunch_mcp.tools.search_text import search_text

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


def test_code_that_only_names_the_markers_stays_readable():
    begin, end = _block("PRIVATE KEY", [])
    code = f'if s.startswith("{begin}"):\n    value = compute(a, b)\n    return pass_through\nok = s.endswith("{end}")\nlog("done")\n'
    out, _count = mask_private_keys(code)
    assert out.splitlines()[1:] == code.splitlines()[1:]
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
    took = []
    for size in (200_000, 800_000):
        text = one * (size // len(one))
        started = time.perf_counter()
        mask_private_keys(text)
        took.append(time.perf_counter() - started)
    # Four times the text: a quadratic scan takes sixteen times as long.
    assert took[1] < 10 * max(took[0], 0.02), took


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


def test_a_line_range_that_begins_inside_the_key(repo):
    for first in range(1, 14):
        for last in (first, first + 2):
            got = get_file_content(
                repo.id, "conf.py", first, last, storage_path=repo.store
            )
            _clean(got, repo.key)
    whole = get_file_content(repo.id, "conf.py", storage_path=repo.store)["content"]
    assert MARK in whole and "def load():" in whole
    assert len(whole.splitlines()) == len(
        (repo.src / "conf.py").read_text(encoding="utf-8").splitlines()
    )


@pytest.mark.parametrize("context", [0, 1, 20])
def test_a_search_that_lands_inside_the_key(repo, context):
    got = search_text(
        repo.id, repo.key[4][10:20], context_lines=context, storage_path=repo.store
    )
    assert got["result_count"] == 1 and got["results"][0]["matches"][0]["line"] == 7
    reply = {k: v for k, v in got.items() if k == "results"}
    _clean(reply, repo.key)
    _clean(
        search_text(repo.id, "load", context_lines=context, storage_path=repo.store)[
            "results"
        ],
        repo.key,
    )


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
    _clean(
        check_references(repo.id, "Zq9", storage_path=repo.store).get(
            "content_references"
        ),
        repo.key,
    )


def test_a_use_between_the_markers_is_still_a_use(tmp_path):
    """The reference scan reads the file's own text. Masked first, a long name
    on a line between BEGIN and END was gone, and the delete read as safe."""
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
    from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe

    name = "Handler" + "ForTheVeryLongNamedThing" * 2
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


def test_what_an_ordinary_file_holds_is_left_alone():
    begin, end = _block("PRIVATE KEY", [])
    fake = f'FAKE_KEY = """{begin}\nnot a real key\nfake\n{end}"""\nLIMIT = 40\nNAME = "a fixture"\n'
    out, _count = mask_private_keys(fake)
    assert "not a real key\nfake\n" in out and 'LIMIT = 40\nNAME = "a fixture"' in out
    digest = "sha = " + "a1" * 32 + "\n"
    assert mask_private_keys(digest) == (digest, 0)
    assert mask_private_keys("PRIVATE KEY handling ----- see docs\n" + digest)[1] == 0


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
            _clean(redact_dict(got)[0], repo.key)
    _clean(
        redact_dict(get_context_bundle(repo.id, ids[0], storage_path=repo.store))[0],
        repo.key,
    )
    _clean(
        redact_dict(
            get_ranked_context(repo.id, "signing load", storage_path=repo.store)
        )[0],
        repo.key,
    )
    _clean(
        redact_dict(
            search_symbols(
                repo.id, "SIGNING", detail_level="full", storage_path=repo.store
            )
        )[0],
        repo.key,
    )


def test_the_lines_around_a_symbol_are_cut_from_the_masked_file(repo):
    """`load` begins two lines below the key: the lines shown before it hold the
    key's end and no BEGIN line."""
    load = search_symbols(repo.id, "load", storage_path=repo.store)["results"][0]["id"]
    for around in range(4, 9):
        got = get_symbol_source(
            repo.id, load, context_lines=around, storage_path=repo.store
        )
        assert "***" in got["context_before"]
        _clean(got, repo.key)


def test_a_masked_symbol_still_verifies(repo):
    sid = search_symbols(repo.id, "SIGNING", storage_path=repo.store)["results"][0][
        "id"
    ]
    got = get_symbol_source(repo.id, sid, verify=True, storage_path=repo.store)
    assert got["content_verified"] is True and MARK in got["source"]


def test_the_reply_says_something_was_masked(repo):
    got = get_file_content(repo.id, "conf.py", 5, 6, storage_path=repo.store)
    assert redact_dict(got)[1] == 1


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
    context, _raw = retrieve_context(repo.id, "signing load", storage_path=repo.store)
    question, earlier = (
        "\n".join(_block("PRIVATE KEY", _key(8))),
        "\n".join(_block("EC PRIVATE KEY", _key(9))),
    )
    ask = inference.ask_stream if stream else inference.ask
    # The switch is about replies to the local agent; what is sent stays masked.
    monkeypatch.setenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", "0")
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
    (src / "conf.py").write_text("def load():\n    return 1\n")
    (src / "use.py").write_text(
        "from conf import load\n\n\ndef go():\n    return load()\n"
    )
    assert index_folder(str(src), use_ai_summaries=False)["success"]
    summary = "Holds " + json.dumps("\n".join(_block("PRIVATE KEY", key))) + " " + token
    for db in (tmp_path / "store").glob("*.db"):
        con = sqlite3.connect(db)
        if "symbols" in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}:
            with con:
                con.execute("UPDATE symbols SET summary = ?", (summary,))
        con.close()
    _cache_clear()
    if not on:
        monkeypatch.setenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", "0")
    said = _build_landmark_section(
        context={"files_edited": [{"file": "conf.py"}], "files_accessed": []}
    )
    assert "Holds " in said, said
    assert (token in said) is (key[2] in said) is (not on)


def test_a_runtime_trace_holds_no_key():
    from jcodemunch_mcp.runtime.redact import _redact_string

    key = _key(6)
    out, fired = _redact_string("\n".join(_block("RSA PRIVATE KEY", key)))
    assert "private_key" in fired and not _seen(out, key)


def test_the_one_pattern_does_not_come_back():
    assert "private_key" not in dict(redact._PATTERNS)
