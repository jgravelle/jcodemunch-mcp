"""get_impact_preview on a hub symbol fits the single-response limit (L-412).

The tool had no cap. It walks callers transitively to depth 5 and lists every
affected symbol three times (`affected_symbols` with its `call_chain`,
`affected_by_file`, `call_chains`), so a hub symbol on this repository produced
a reply over the 1 MiB response limit and was refused whole: the caller got an
error and no impact at all.

Now a reply that would exceed the limit keeps the first affected symbols that
fit, says how many there were in `affected_symbols_total`, and sets
`affected_symbols_truncated`. A reply under the limit is served byte for byte
as before: the cut engages only where the reply used to be refused. Both the
JSON reply and the default (`auto`, compact when smaller) reply are covered.

NON-VACUITY: on main the hub test gets the refusal (`isError`), and the
under-the-limit test passes on main too, which is its point: it pins that
nothing changes there.
"""
from __future__ import annotations

import json

import pytest

from jcodemunch_mcp import server as S
from jcodemunch_mcp.encoding.decoder import decode
from jcodemunch_mcp.tools.index_folder import index_folder

_N_CALLERS = 120
_N_SECOND = 40  # callers of the first 40 callers: the walk goes two levels deep
_FORMATS = [None, "json"]  # None: the default format (auto)


def _hub_files() -> dict[str, str]:
    files = {"hub.py": "def hub():\n    return 1\n\n\ndef leaf_target():\n    return 2\n"}
    for i in range(_N_CALLERS):
        files[f"callers/mod_{i:03d}.py"] = (
            "from hub import hub\n\n\n"
            f"def a_fairly_long_caller_name_number_{i:03d}_that_calls_the_hub():\n"
            "    return hub()\n"
        )
    for i in range(_N_SECOND):
        name = f"a_fairly_long_caller_name_number_{i:03d}_that_calls_the_hub"
        files[f"second/up_{i:03d}.py"] = (
            f"from callers.mod_{i:03d} import {name}\n\n\n"
            f"def second_level_caller_{i:03d}():\n"
            f"    return {name}()\n"
        )
    files["only_caller.py"] = (
        "from hub import leaf_target\n\n\ndef the_one_caller():\n    return leaf_target()\n"
    )
    return files


@pytest.fixture
def hub_repo(tmp_path, monkeypatch):
    src = tmp_path / "src"
    for rel, text in _hub_files().items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    store = tmp_path / "store"
    r = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert r["success"], r
    monkeypatch.setenv("CODE_INDEX_PATH", str(store))
    return r["repo"]


def _set_limit(monkeypatch, n: int) -> None:
    from jcodemunch_mcp import config as c
    monkeypatch.setitem(c._GLOBAL_CONFIG, "response_max_bytes", n)


async def _served(repo: str, symbol_id: str, fmt):
    args = {"repo": repo, "symbol_id": symbol_id}
    if fmt is not None:
        args["format"] = fmt
    out = await S.call_tool("get_impact_preview", args)
    content = getattr(out, "content", out)
    return out, content[0].text


def _body(text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return decode(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", _FORMATS)
async def test_a_reply_under_the_limit_is_served_byte_for_byte(hub_repo, monkeypatch, fmt):
    sid = "only_caller.py::the_one_caller#function"
    _set_limit(monkeypatch, 0)  # uncapped: what the tool says with no limit at all
    _, uncapped = await _served(hub_repo, "hub.py::leaf_target#function", fmt)
    _set_limit(monkeypatch, 1024 * 1024)
    out, capped = await _served(hub_repo, "hub.py::leaf_target#function", fmt)
    assert not getattr(out, "isError", False), capped
    body = _body(capped)
    assert "affected_symbols_truncated" not in body
    assert "affected_symbols_total" not in body
    assert [s["id"] for s in body["affected_symbols"]] == [sid]
    assert capped == uncapped


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", _FORMATS)
async def test_a_hub_over_the_limit_keeps_what_fits_and_says_so(hub_repo, monkeypatch, fmt):
    sid = "hub.py::hub#function"
    _set_limit(monkeypatch, 0)
    _, full_text = await _served(hub_repo, sid, fmt)
    full = _body(full_text)
    total = _N_CALLERS + _N_SECOND
    assert full["affected_symbol_count"] == total

    # Nine tenths: the walk lists every direct caller first, so a cut must
    # reach past them to keep a second-level chain.
    limit = len(full_text.encode("utf-8")) * 9 // 10
    _set_limit(monkeypatch, limit)
    out, text = await _served(hub_repo, sid, fmt)
    assert not getattr(out, "isError", False), text
    assert len(text.encode("utf-8")) <= limit
    body = _body(text)

    kept = body["affected_symbols"]
    assert body["affected_symbols_truncated"] is True
    assert body["affected_symbols_total"] == total
    assert 0 < len(kept) < total
    # The totals still describe the whole walk; only the lists are cut.
    assert body["affected_symbol_count"] == full["affected_symbol_count"]
    assert body["affected_files"] == full["affected_files"]
    # The kept rows are the walk's first rows, and the three lists agree.
    assert [s["id"] for s in kept] == [s["id"] for s in full["affected_symbols"][: len(kept)]]
    kept_ids = {s["id"] for s in kept}
    chains = body["call_chains"]
    assert {c["symbol_id"] for c in chains} == kept_ids
    assert {s["id"] for rows in body["affected_by_file"].values() for s in rows} == kept_ids
    # Every symbol a kept chain passes through is itself kept (or is the hub).
    assert any(len(c["chain"]) == 3 for c in chains), "no second-level caller was kept"
    for c in chains:
        assert set(c["chain"][1:]) <= kept_ids, c
