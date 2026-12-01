"""Compact encoder for get_dependency_graph — adjacency list as CSV."""

from .. import schema_driven as sd
from ..format import parse_header

TOOLS = ("get_dependency_graph",)
ENCODING_ID = "dg2"
# dg1 declared `edges` as a table of `from`/`to`/`depth` dicts. The producer
# writes each edge as a `[from, to]` pair, which that table skipped, so a dg1
# payload never carried an edge it was given (L-357).
LEGACY_ENCODING_IDS = ("dg1",)

# (L-357) The `[from, to]` pairs ride as `from`/`to` rows under this private
# key and are rebuilt as pairs on decode. The marker scalar says the pairs
# were written, so a response with no `edges` key decodes without one.
_PAIRS_KEY = "__edge_pairs__"
_PAIRS_MARK = "__edges_as_pairs"

_PAIRS_TABLE = sd.TableSpec(
    key=_PAIRS_KEY,
    tag="p",
    cols=["from", "to"],
    intern=["from", "to"],
)
_CROSS_TABLE = sd.TableSpec(
    key="cross_repo_edges",
    tag="x",
    cols=["from_file", "to_repo", "specifier", "depth"],
    intern=["from_file", "specifier"],
    types={"depth": "int"},
)
_TABLES = [_PAIRS_TABLE, _CROSS_TABLE]
_DG1_TABLES = [
    sd.TableSpec(
        key="edges",
        tag="e",
        cols=["from", "to", "depth"],
        intern=["from", "to"],
        types={"depth": "int"},
    ),
    _CROSS_TABLE,
]
_SCALARS = (
    "repo",
    "file",
    "direction",
    "depth",
    "depth_reached",
    "node_count",
    "edge_count",
)
_META = ("timing_ms", "truncated", "cross_repo", "tokens_saved", "total_tokens_saved")
_META_JSON = ("verdict",)  # structured _meta that must survive compaction
_JSON = ("nodes", "neighbors")


def _is_pair(edge) -> bool:
    return (
        isinstance(edge, (list, tuple))
        and len(edge) == 2
        # An empty cell decodes as None, so an empty end rides as JSON.
        and all(isinstance(end, str) and end for end in edge)
    )


def _to_rows(response: dict) -> dict:
    """Write `edges` as rows when every edge is a `[from, to]` pair of paths.

    Any other shape is left under `edges`, an undeclared key, which the
    encoder carries as JSON (L-341), so nothing it holds is dropped.
    """
    edges = response.get("edges")
    if not isinstance(edges, list) or not all(_is_pair(e) for e in edges):
        return response
    out = {k: v for k, v in response.items() if k != "edges"}
    out[_PAIRS_KEY] = [{"from": a, "to": b} for a, b in edges]
    out[_PAIRS_MARK] = 1
    return out


def encode(tool: str, response: dict) -> tuple[str, str]:
    return sd.encode(
        tool,
        _to_rows(response),
        ENCODING_ID,
        _TABLES,
        (*_SCALARS, _PAIRS_MARK),
        meta_keys=_META,
        meta_json_blobs=_META_JSON,
        json_blobs=_JSON,
    )


def decode(payload: str) -> dict:
    enc_id = parse_header(payload.partition("\n")[0]).get("enc")
    if enc_id == "dg1":
        return sd.decode(
            payload,
            _DG1_TABLES,
            _SCALARS,
            meta_keys=_META,
            meta_json_blobs=_META_JSON,
            json_blobs=_JSON,
        )
    decoded = sd.decode(
        payload,
        _TABLES,
        (*_SCALARS, _PAIRS_MARK),
        meta_keys=_META,
        meta_json_blobs=_META_JSON,
        json_blobs=_JSON,
    )
    rows = decoded.pop(_PAIRS_KEY, None) or []
    if decoded.pop(_PAIRS_MARK, None) not in (None, ""):
        decoded["edges"] = [[r["from"], r["to"]] for r in rows]
    return decoded
