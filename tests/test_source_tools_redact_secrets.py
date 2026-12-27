"""The three source tools redact a secret like every other tool (LEDGER L-423).

The `call_tool` dispatcher swept every response for credential-shaped strings
except three: `get_symbol_source`, `get_file_content` and `get_context_bundle`
(`_SOURCE_DUMP_TOOLS`). Those are the tools that return a file's source, so a
key hardcoded in an ordinary source file reached the model through exactly the
tools most likely to read it, while `search_text` on the same file masked it.
SECURITY.md said the control "covers every tool by construction" and, further
down, that these three were exempt. The exemption is gone: one control covers
every tool.

Every call here goes through `server.call_tool`, the path a client takes; a
call to the tool function directly never reaches the redactor and would pass
against the defect. The secret is the AWS documentation's example access key
id, which matches the rule and grants nothing.
"""

from __future__ import annotations

import json

import pytest

import jcodemunch_mcp.config as config_module
from jcodemunch_mcp import server

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

_FAKE_KEY = "AKIA" + "IOSFODNN7EXAMPLE"

# Near the 500 KB per-file indexing cap (512,000 bytes by default), so the
# largest file these tools can return is covered, not only a small one.
_NEAR_CAP_BYTES = 500_000

# Not credentials (L-423 ruling: mask credentials only), so they come back as
# written from every tool.
_LAB_IP = "192.168.1.10"
_OWNER_EMAIL = "lab-owner@example.com"


def _content(res):
    from mcp.types import CallToolResult

    return res.content if isinstance(res, CallToolResult) else res


async def _call(tool: str, args: dict) -> dict:
    out = _content(await server.call_tool(tool, {**args, "format": "json"}))
    return json.loads(out[0].text)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from jcodemunch_mcp.tools.index_folder import index_folder
    from jcodemunch_mcp.tools.search_symbols import _result_cache

    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / ".idx"))
    monkeypatch.setenv("JCODEMUNCH_USE_AI_SUMMARIES", "false")
    monkeypatch.delenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", raising=False)
    real = config_module.get

    def _get(key, default=None, **kw):
        if key == "meta_fields":
            return []  # the shipped default
        return real(key, default, **kw)

    monkeypatch.setattr(config_module, "get", _get)
    src = tmp_path / "src"
    src.mkdir()
    (src / "settings.py").write_text(
        "def load_settings():\n"
        "    '''Return the service settings.'''\n"
        f"    access_key = '{_FAKE_KEY}'\n"
        "    return {'key': access_key}\n",
        encoding="utf-8",
    )
    (src / "network.py").write_text(
        "def connect_lab():\n"
        "    '''Open the lab connection.'''\n"
        f"    host = '{_LAB_IP}'\n"
        f"    owner = '{_OWNER_EMAIL}'\n"
        f"    key = '{_FAKE_KEY}'\n"
        "    return host, owner, key\n",
        encoding="utf-8",
    )
    (src / "clean.py").write_text(
        "def add_numbers(a, b):\n    '''Add two numbers.'''\n    return a + b\n",
        encoding="utf-8",
    )
    # A large module: many ordinary functions, the key in the last one.
    body = "".join(
        f"def filler_{i}(x):\n    return x + {i}  # padding line for size\n\n"
        for i in range(7000)
    )
    tail = f"def last_one():\n    return '{_FAKE_KEY}'\n"
    pad = _NEAR_CAP_BYTES - len(body) - len(tail)
    assert pad > 0, "the filler outgrew the target size; shrink the loop"
    big = body + "#" * (pad - 1) + "\n" + tail
    (src / "big.py").write_text(big, encoding="utf-8", newline="\n")
    assert _NEAR_CAP_BYTES - 1000 < (src / "big.py").stat().st_size <= 512_000
    res = index_folder(str(src), use_ai_summaries=False)
    _result_cache.clear()
    return res["repo"]


def _symbol_id(repo: str, name: str) -> str:
    from jcodemunch_mcp.tools.search_symbols import search_symbols

    rows = search_symbols(repo=repo, query=name, max_results=5)["results"]
    ids = [r["id"] for r in rows if r["name"] == name]
    assert ids, f"{name} was not indexed"
    return ids[0]


def _assert_redacted(back: dict) -> None:
    assert _FAKE_KEY not in json.dumps(back), "the secret reached the response"
    assert back.get("_meta", {}).get("secrets_redacted", 0) > 0, (
        "the response was altered and does not say so"
    )


@pytest.mark.asyncio
async def test_get_symbol_source_redacts_a_secret(repo):
    sid = _symbol_id(repo, "load_settings")
    _assert_redacted(await _call("get_symbol_source", {"repo": repo, "symbol_id": sid}))


@pytest.mark.asyncio
async def test_get_symbol_source_batch_redacts_a_secret(repo):
    ids = [_symbol_id(repo, "load_settings"), _symbol_id(repo, "add_numbers")]
    _assert_redacted(
        await _call("get_symbol_source", {"repo": repo, "symbol_ids": ids})
    )


@pytest.mark.asyncio
async def test_get_file_content_redacts_a_secret(repo):
    _assert_redacted(
        await _call("get_file_content", {"repo": repo, "file_path": "settings.py"})
    )


@pytest.mark.asyncio
async def test_get_context_bundle_redacts_a_secret(repo):
    sid = _symbol_id(repo, "load_settings")
    _assert_redacted(
        await _call("get_context_bundle", {"repo": repo, "symbol_id": sid})
    )


@pytest.mark.asyncio
async def test_a_file_near_the_size_cap_is_redacted_whole(repo):
    back = await _call("get_file_content", {"repo": repo, "file_path": "big.py"})
    _assert_redacted(back)
    # The file came back, not a refusal: the key sits in its last function.
    assert "def last_one" in json.dumps(back)


@pytest.mark.asyncio
async def test_clean_source_comes_back_unchanged(repo, monkeypatch):
    """Redaction alters nothing in a response with no secret in it, so the
    source, hash or byte count a caller hashes or edits from is the same with
    the control on as with it off."""
    sid = _symbol_id(repo, "add_numbers")
    cases = [
        ("get_symbol_source", {"symbol_id": sid}),
        ("get_file_content", {"file_path": "clean.py"}),
        ("get_context_bundle", {"symbol_id": sid}),
    ]
    for tool, args in cases:
        monkeypatch.setenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", "0")
        off = await _call(tool, {"repo": repo, **args})
        monkeypatch.delenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS")
        on = await _call(tool, {"repo": repo, **args})
        assert "secrets_redacted" not in on.get("_meta", {}), tool
        off.pop("_meta", None)
        on.pop("_meta", None)
        assert on == off, f"{tool}: redaction changed a clean response"


@pytest.mark.asyncio
async def test_the_off_switch_still_turns_it_off(repo, monkeypatch):
    """`JCODEMUNCH_REDACT_RESPONSE_SECRETS=0` is the documented way out, and it
    now covers these three tools too."""
    monkeypatch.setenv("JCODEMUNCH_REDACT_RESPONSE_SECRETS", "0")
    back = await _call("get_file_content", {"repo": repo, "file_path": "settings.py"})
    assert _FAKE_KEY in json.dumps(back)


@pytest.mark.asyncio
async def test_a_receipt_hashes_the_bytes_the_caller_received(repo):
    """An evidence receipt's `served_bytes_sha256` is the hash of the source in
    the response. Minted before the redactor ran, it hashed the unmasked
    source and said it matched the index while the caller held masked bytes,
    so a caller checking the receipt against what it received found a
    mismatch it could not explain."""
    import hashlib

    from jcodemunch_mcp.evidence import receipts

    receipts.clear_receipts()
    sid = _symbol_id(repo, "load_settings")
    back = await _call(
        "get_symbol_source", {"repo": repo, "symbol_id": sid, "receipt": True}
    )
    _assert_redacted(back)
    ids = back["_meta"]["receipts"]["ids"]
    envelope, reason = receipts.lookup(ids[0])
    assert reason is None, reason
    served = hashlib.sha256(back["source"].encode("utf-8")).hexdigest()
    assert envelope["integrity"]["served_bytes_sha256"] == served
    assert envelope["integrity"].get("content_hash_matches_served_bytes") is False


@pytest.mark.asyncio
async def test_an_ip_and_an_email_come_back_as_written(repo):
    """Only credentials are masked. A private IPv4 address and an email
    address grant nothing, and a masked one would leave a caller holding text
    that is not the file's; the key on the next line is still masked."""
    sid = _symbol_id(repo, "connect_lab")
    back = await _call("get_symbol_source", {"repo": repo, "symbol_id": sid})
    text = json.dumps(back)
    assert _LAB_IP in text
    assert _OWNER_EMAIL in text
    assert _FAKE_KEY not in text
    assert back["_meta"]["secrets_redacted"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [_LAB_IP, _OWNER_EMAIL])
async def test_search_text_returns_an_ip_and_an_email_as_written(repo, query):
    back = await _call("search_text", {"repo": repo, "query": query, "max_results": 5})
    text = json.dumps(back)
    assert query in text, "the match itself came back masked"
