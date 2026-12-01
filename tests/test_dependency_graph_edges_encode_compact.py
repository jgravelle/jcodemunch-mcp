"""(L-357) `get_dependency_graph`'s edges are carried in the compact form.

The producer writes each edge as a `[from, to]` pair. The schema declared
`edges` as a table of `from`/`to`/`depth` dicts, so the table writer skipped
every pair as a non-dict row. Since L-340 the dispatcher saw the edges missing
from the decode and shipped JSON, so no answer was lost, but the graph never
got the compact form it has an encoder for. The encoder now writes the pairs
as `from`/`to` rows and the decoder rebuilds the pairs.
"""

from __future__ import annotations

import textwrap

import pytest

from jcodemunch_mcp.encoding import decoder, encode_response
from jcodemunch_mcp.encoding import schema_driven as sd
from jcodemunch_mcp.encoding.schemas import get_dependency_graph as enc
from jcodemunch_mcp.tools.get_dependency_graph import get_dependency_graph
from jcodemunch_mcp.tools.index_folder import index_folder


@pytest.fixture
def graph_repo(tmp_path):
    """app.js -> utils.js -> core.js, and app.js -> core.js; lone.js imports nothing."""
    src = tmp_path / "src"
    store = tmp_path / "store"
    src.mkdir()
    store.mkdir()
    (src / "core.js").write_text("export const v = 1;\n")
    (src / "utils.js").write_text(
        textwrap.dedent("""\
        import { v } from './core';
        export function helper() { return v; }
    """)
    )
    (src / "app.js").write_text(
        textwrap.dedent("""\
        import { helper } from './utils';
        import { v } from './core';
        helper(v);
    """)
    )
    (src / "lone.js").write_text("export const z = 2;\n")
    r = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert r["success"] is True
    return r["repo"], str(store)


def _served(response):
    payload, meta = encode_response(
        "get_dependency_graph", response, requested_format="compact"
    )
    back = decoder.decode(payload) if isinstance(payload, str) else payload
    return meta["encoding"], back


@pytest.mark.parametrize(
    "file,direction,depth",
    [
        ("app.js", "imports", 1),
        ("app.js", "imports", 2),
        ("core.js", "importers", 2),
        ("utils.js", "both", 2),
    ],
)
def test_the_producers_edges_are_served_compact(graph_repo, file, direction, depth):
    repo, store = graph_repo
    out = get_dependency_graph(
        repo=repo, file=file, direction=direction, depth=depth, storage_path=store
    )
    assert out["edges"], out
    assert all(isinstance(e, list) and len(e) == 2 for e in out["edges"]), out["edges"]
    encoding, back = _served(out)
    assert encoding == enc.ENCODING_ID, (encoding, back)
    assert back["edges"] == out["edges"]


def test_a_graph_with_no_edges_round_trips(graph_repo):
    repo, store = graph_repo
    out = get_dependency_graph(
        repo=repo, file="lone.js", direction="both", depth=2, storage_path=store
    )
    assert out["edges"] == []
    encoding, back = _served(out)
    assert back.get("edges", []) == []


def test_an_edge_that_is_not_a_pair_is_not_lost():
    """Rows the encoder cannot write as a pair keep their value: the dispatcher
    ships JSON rather than a compact answer that drops them."""
    response = {
        "repo": "r",
        "file": "a.py",
        "direction": "imports",
        "depth": 1,
        "edges": [["a.py", "b.py"], ["a.py", "c.py", "extra"]],
    }
    _, back = _served(response)
    assert back["edges"] == response["edges"]


def test_an_empty_end_keeps_its_value():
    """An empty cell decodes as None, so a pair with an empty end must not ride
    as a row."""
    response = {
        "repo": "r",
        "file": "a.py",
        "direction": "imports",
        "depth": 1,
        "edges": [["a.py", "b.py"], ["", "c.py"]],
    }
    _, back = _served(response)
    assert back["edges"] == response["edges"]


def test_a_file_path_holding_a_delimiter_survives():
    response = {
        "repo": "r",
        "file": "a,b|c.py",
        "direction": "imports",
        "depth": 1,
        "edges": [["a,b|c.py", "d:e.py"], ["a,b|c.py", 'q"uote.py']],
    }
    encoding, back = _served(response)
    assert encoding == enc.ENCODING_ID, (encoding, back)
    assert back["edges"] == response["edges"]


def test_a_dg1_payload_still_decodes():
    """dg1 declared `edges` as a dict table; a payload written that way decodes
    to the dict rows it carried, through the registry."""
    assert "dg1" in enc.LEGACY_ENCODING_IDS and enc.ENCODING_ID != "dg1"
    dg1_tables = [
        sd.TableSpec(
            key="edges",
            tag="e",
            cols=["from", "to", "depth"],
            intern=["from", "to"],
            types={"depth": "int"},
        ),
        enc._TABLES[-1],
    ]
    resp = {
        "repo": "r",
        "file": "a.py",
        "direction": "imports",
        "depth": 1,
        "edges": [{"from": "a.py", "to": "b.py", "depth": 1}],
    }
    payload, _ = sd.encode(
        "get_dependency_graph",
        resp,
        "dg1",
        dg1_tables,
        enc._SCALARS,
        meta_keys=enc._META,
        meta_json_blobs=enc._META_JSON,
        json_blobs=enc._JSON,
    )
    assert " enc=dg1" in payload.partition(chr(10))[0]
    back = decoder.decode(payload)
    assert back["edges"] == [{"from": "a.py", "to": "b.py", "depth": 1}]
