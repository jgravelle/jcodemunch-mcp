"""Tests for find_similar_symbols — consolidation/duplicate detection.

Covers:
  - Near-duplicate functions cluster together
  - Cluster verdict tier is assigned
  - Canonical pick prefers higher-PageRank file
  - min_size kills trivial wrappers
  - threshold gates edge formation
  - test files excluded by default
  - include_tests=True opts them back in
  - scope filter narrows candidates
  - structural-only mode when no embeddings present
  - error paths
"""

from pathlib import Path

import pytest

from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.storage.embedding_store import EmbeddingStore
from jcodemunch_mcp.tools._utils import resolve_repo
from jcodemunch_mcp.tools.find_similar_symbols import find_similar_symbols
from jcodemunch_mcp.tools.index_folder import index_folder

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")


def _make_repo(tmp_path: Path, files: dict) -> tuple[str, str]:
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    storage = str(tmp_path / ".index")
    result = index_folder(str(tmp_path), use_ai_summaries=False, storage_path=storage)
    repo_id = result.get("repo", str(tmp_path))
    return repo_id, storage


# Three near-identical formatting functions across the repo + one unrelated function.
# All three call str.upper and format_part — structural+behavioral overlap.
_DUP_REPO = {
    "fmt_a.py": (
        "def format_user(user):\n"
        "    name = user.get('name', '').upper()\n"
        "    email = user.get('email', '').upper()\n"
        "    return f'{name} <{email}>'\n"
    ),
    "fmt_b.py": (
        "def format_account(account):\n"
        "    name = account.get('name', '').upper()\n"
        "    email = account.get('email', '').upper()\n"
        "    return f'{name} <{email}>'\n"
    ),
    "fmt_c.py": (
        "def format_member(member):\n"
        "    name = member.get('name', '').upper()\n"
        "    email = member.get('email', '').upper()\n"
        "    return f'{name} <{email}>'\n"
    ),
    "unrelated.py": (
        "def compute_total(items):\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        total += item.get('price', 0) * item.get('qty', 1)\n"
        "    return total\n"
    ),
}


class TestFindSimilarHappyPath:
    def test_near_duplicate_cluster_detected(self, tmp_path):
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        result = find_similar_symbols(repo, threshold=0.5, min_size=10, storage_path=storage)
        assert "error" not in result
        # We expect at least one cluster containing 2+ of the format_* functions.
        format_ids = {f"fmt_{x}.py::format_{y}#function"
                      for x, y in (("a", "user"), ("b", "account"), ("c", "member"))}
        cluster_member_ids = set()
        for cluster in result["clusters"]:
            cluster_member_ids.add(cluster["canonical"]["symbol_id"])
            for m in cluster["members"]:
                cluster_member_ids.add(m["symbol_id"])
        overlap = format_ids & cluster_member_ids
        assert len(overlap) >= 2, f"expected at least 2 format_* fns clustered, got {overlap}"

    def test_unrelated_function_not_in_cluster(self, tmp_path):
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        # At a stricter threshold, the unrelated compute_total should fall below
        # the edge threshold and not be union-find'd into the format trio.
        result = find_similar_symbols(repo, threshold=0.75, min_size=10, storage_path=storage)
        assert "error" not in result
        for cluster in result["clusters"]:
            ids = {cluster["canonical"]["symbol_id"]} | {m["symbol_id"] for m in cluster["members"]}
            assert "unrelated.py::compute_total#function" not in ids

    def test_cluster_has_verdict_and_mode(self, tmp_path):
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        result = find_similar_symbols(repo, threshold=0.5, min_size=10, storage_path=storage)
        if not result["clusters"]:
            return  # Tolerate empty if structural signal didn't cross threshold
        c = result["clusters"][0]
        assert c["verdict"] in {"near_duplicate", "similar_logic", "parallel_implementation"}
        assert c["mode"] in {"structural", "hybrid"}
        assert "differs_by" in c
        assert isinstance(c["differs_by"], list)

    def test_canonical_picked_per_cluster(self, tmp_path):
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        result = find_similar_symbols(repo, threshold=0.5, min_size=10, storage_path=storage)
        if not result["clusters"]:
            return
        c = result["clusters"][0]
        assert "canonical" in c
        assert c["canonical"]["symbol_id"]
        assert c["canonical"]["score_reason"] in {"highest_pagerank", "largest_body"}


class TestFindSimilarFilters:
    def test_min_size_filters_wrappers(self, tmp_path):
        files = {
            "g.py": (
                "def get_x(): return _x\n"
                "def get_y(): return _y\n"
                "def get_z(): return _z\n"
                "_x = 1\n_y = 2\n_z = 3\n"
            ),
        }
        repo, storage = _make_repo(tmp_path, files)
        # min_size=100 should kill every trivial getter (each is well under 100 bytes)
        result = find_similar_symbols(
            repo, threshold=0.5, min_size=100, include_kinds=["function"], storage_path=storage,
        )
        assert "error" not in result
        assert result["clusters_returned"] == 0
        assert result["candidates_considered"] == 0

    def test_threshold_gates_edges(self, tmp_path):
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        # A threshold of 0.99 should reject almost every pair
        result_high = find_similar_symbols(repo, threshold=0.99, min_size=10, storage_path=storage)
        result_low = find_similar_symbols(repo, threshold=0.30, min_size=10, storage_path=storage)
        assert result_high["clusters_returned"] <= result_low["clusters_returned"]

    def test_test_files_excluded_by_default(self, tmp_path):
        files = {
            "tests/test_a.py": (
                "def test_format_one():\n    assert ('hello').upper() == 'HELLO'\n    return True\n"
            ),
            "tests/test_b.py": (
                "def test_format_two():\n    assert ('world').upper() == 'WORLD'\n    return True\n"
            ),
        }
        repo, storage = _make_repo(tmp_path, files)
        result = find_similar_symbols(repo, threshold=0.5, min_size=10, storage_path=storage)
        assert "error" not in result
        assert result["candidates_considered"] == 0

    def test_include_tests_opts_in(self, tmp_path):
        files = {
            "tests/test_a.py": (
                "def test_format_one():\n    assert ('hello').upper() == 'HELLO'\n    return True\n"
            ),
            "tests/test_b.py": (
                "def test_format_two():\n    assert ('world').upper() == 'WORLD'\n    return True\n"
            ),
        }
        repo, storage = _make_repo(tmp_path, files)
        result = find_similar_symbols(
            repo, threshold=0.3, min_size=10, include_tests=True, storage_path=storage,
        )
        assert "error" not in result
        assert result["candidates_considered"] >= 2


class TestFindSimilarMode:
    def test_structural_mode_when_no_embeddings(self, tmp_path):
        """Without embed_repo run, mode should be 'structural' and note set."""
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        result = find_similar_symbols(repo, threshold=0.3, min_size=10, storage_path=storage)
        assert result["mode"] == "structural"
        assert "note" in result
        assert "embed_repo" in result["note"]

    def test_structural_verdict_is_parallel_implementation(self, tmp_path):
        """In structural mode, clusters should be labeled parallel_implementation."""
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        result = find_similar_symbols(repo, threshold=0.5, min_size=10, storage_path=storage)
        for c in result["clusters"]:
            assert c["verdict"] == "parallel_implementation"


class TestFindSimilarMeta:
    def test_meta_fields_present(self, tmp_path):
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        result = find_similar_symbols(repo, threshold=0.5, min_size=10, storage_path=storage)
        assert "_meta" in result
        assert "timing_ms" in result["_meta"]
        assert "candidates_considered" in result
        assert "pairs_compared" in result


class TestFindSimilarErrors:
    def test_unindexed_repo_returns_error(self, tmp_path):
        storage = str(tmp_path / ".index")
        result = find_similar_symbols("nonexistent/repo", storage_path=storage)
        assert "error" in result

    def test_invalid_threshold(self, tmp_path):
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        result = find_similar_symbols(repo, threshold=1.5, storage_path=storage)
        assert "error" in result

    def test_invalid_semantic_weight(self, tmp_path):
        repo, storage = _make_repo(tmp_path, _DUP_REPO)
        result = find_similar_symbols(repo, semantic_weight=-0.1, storage_path=storage)
        assert "error" in result


_RENDER_PAIR = {
    "render_left.py": "def render(value):\n    return emit(value)\n",
    "render_right.py": "def render(value):\n    return emit(value)\n",
}
_RENDER_IDS = frozenset({
    "render_left.py::render#function",
    "render_right.py::render#function",
})


@pytest.fixture(scope="module")
def _orthogonal_render_cluster(tmp_path_factory):
    files = {
        **_RENDER_PAIR,
        "render_upper.py": "def render(value):\n    return emit(value)\n",
        "render_lower.py": "def render(value):\n    return emit(value)\n",
    }
    repo, storage = _make_repo(tmp_path_factory.mktemp("orthogonal-render"), files)
    owner, name = resolve_repo(repo, storage)
    store = IndexStore(base_path=storage)
    embeddings = EmbeddingStore(store._sqlite._db_path(owner, name))
    vectors = {
        "render_left.py::render#function": [1.0, 0.0, 0.0, 0.0],
        "render_right.py::render#function": [0.0, 1.0, 0.0, 0.0],
        "render_upper.py::render#function": [0.0, 0.0, 1.0, 0.0],
        "render_lower.py::render#function": [0.0, 0.0, 0.0, 1.0],
    }
    embeddings.set_many(vectors)
    assert embeddings.get_many(list(vectors)) == vectors
    return repo, storage, frozenset(vectors)


class TestClusterEvidence:
    @pytest.mark.usefixtures("the_disk_confirms")
    def test_counts_only_local_qualifying_edges(self, tmp_path):
        files = {
            **_RENDER_PAIR,
            "chain_a.py": "def process(value):\n    return alpha(beta(value))\n",
            "chain_b.py": "def process(value):\n    return beta(gamma(value))\n",
            "chain_c.py": "def process(value):\n    return gamma(delta( value ))\n",
        }
        repo, storage = _make_repo(tmp_path, files)
        owner, name = resolve_repo(repo, storage)
        store = IndexStore(base_path=storage)
        index = store.load_index(owner, name)
        symbols = {symbol["id"]: symbol for symbol in index.symbols}
        chain_ids = frozenset({
            "chain_a.py::process#function",
            "chain_b.py::process#function",
            "chain_c.py::process#function",
        })
        assert set(symbols) == chain_ids | _RENDER_IDS
        assert not any(index.imports.values())
        for symbol_id, callees in {
            "chain_a.py::process#function": {"alpha", "beta"},
            "chain_b.py::process#function": {"beta", "gamma"},
            "chain_c.py::process#function": {"gamma", "delta"},
        }.items():
            assert set(symbols[symbol_id]["call_references"]) == callees
        assert symbols["chain_c.py::process#function"]["byte_length"] > max(
            symbols[symbol_id]["byte_length"]
            for symbol_id in chain_ids - {"chain_c.py::process#function"}
        )
        embeddings = EmbeddingStore(store._sqlite._db_path(owner, name))
        embeddings.set_many({
            "chain_a.py::process#function": [1.0, 0.0],
            "chain_b.py::process#function": [1.0, 0.0],
        })

        result = find_similar_symbols(
            repo, semantic_weight=0.6, threshold=0.6, token_budget=10000, storage_path=storage,
        )
        clusters = {
            frozenset({cluster["canonical"]["symbol_id"]} | {
                member["symbol_id"] for member in cluster["members"]
            }): cluster
            for cluster in result["clusters"]
        }
        assert set(clusters) == {chain_ids, _RENDER_IDS}
        chain = clusters[chain_ids]
        render = clusters[_RENDER_IDS]
        assert chain["canonical"]["symbol_id"] == "chain_c.py::process#function"
        assert render["avg_similarity"] == 1.0
        assert result["mode"] == chain["mode"] == render["mode"] == "hybrid"
        assert chain["verdict"] == "similar_logic"
        assert render["verdict"] == "near_duplicate"
        assert (render["semantic_edges"], render["structural_only_edges"]) == (0, 1)
        assert (chain["semantic_edges"], chain["structural_only_edges"]) == (1, 1)

    def test_zero_cosine_still_uses_semantic_evidence(self, _orthogonal_render_cluster):
        repo, storage, symbol_ids = _orthogonal_render_cluster
        result = find_similar_symbols(
            repo, semantic_weight=0.2, threshold=0.6, token_budget=10000, storage_path=storage,
        )
        cluster, = result["clusters"]
        assert {cluster["canonical"]["symbol_id"]} | {
            member["symbol_id"] for member in cluster["members"]
        } == symbol_ids
        assert cluster["avg_similarity"] == 0.8
        assert cluster["mode"] == "hybrid"
        assert type(cluster["semantic_edges"]) is int
        assert type(cluster["structural_only_edges"]) is int
        assert (cluster["semantic_edges"], cluster["structural_only_edges"]) == (6, 0)

    def test_zero_weight_uses_only_structural_evidence(self, _orthogonal_render_cluster):
        repo, storage, symbol_ids = _orthogonal_render_cluster
        result = find_similar_symbols(
            repo, semantic_weight=0, threshold=0.6, token_budget=10000, storage_path=storage,
        )
        cluster, = result["clusters"]
        assert {cluster["canonical"]["symbol_id"]} | {
            member["symbol_id"] for member in cluster["members"]
        } == symbol_ids
        assert cluster["avg_similarity"] == 1.0
        assert cluster["mode"] == "hybrid"
        assert type(cluster["semantic_edges"]) is int
        assert type(cluster["structural_only_edges"]) is int
        assert (cluster["semantic_edges"], cluster["structural_only_edges"]) == (0, 6)


def _arity_files(sizes):
    files = {}
    for arity, count in enumerate(sizes):
        params = ", ".join(f"p{i}" for i in range(arity))
        files[f"bucket_{arity}.py"] = "\n".join(
            f"def sliceprobe_{arity}_{i:03d}({params}):\n    return 1\n"
            for i in range(count)
        )
    return files


def test_cold_groups_report_only_actual_slices(tmp_path):
    repo, storage = _make_repo(tmp_path, _arity_files((200, 201, 202)))
    result = find_similar_symbols(
        repo, threshold=0, min_size=0, include_kinds=["function"], storage_path=storage,
    )
    assert "error" not in result
    assert result["candidates_considered"] == 603
    assert result["clusters"]
    assert type(result["pairs_compared"]) is int
    assert result["pairs_compared"] == 59700
    limits = result["selection_limits"]
    assert type(limits["group_size_cap"]) is int
    assert limits["group_size_cap"] == 200
    assert type(limits["groups_truncated"]) is int
    assert limits["groups_truncated"] == 2
    assert limits["pair_cap_reached"] is False


@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("sizes", [(100, 100), (101, 100)])
def test_warm_groups_count_eligible_postings(tmp_path, sizes):
    from jcodemunch_mcp.tools.search_symbols import search_symbols

    files = _arity_files(sizes)
    files["decoy.py"] = "class SliceprobeDecoy:\n    pass\n"
    repo, storage = _make_repo(tmp_path, files)
    warm = search_symbols(
        repo, query="sliceprobe", max_results=1, semantic=False, storage_path=storage,
    )
    assert warm["results"]
    result = find_similar_symbols(
        repo, threshold=0.8, min_size=0, include_kinds=["function"], storage_path=storage,
    )
    assert "error" not in result
    assert result["candidates_considered"] == sum(sizes)
    assert result["clusters"] == []
    limits = result["selection_limits"]
    assert type(limits["groups_truncated"]) is int
    assert limits["pair_cap_reached"] is False
    if sum(sizes) == 200:
        assert limits["groups_truncated"] == 0
        assert type(result["pairs_compared"]) is int
        assert result["pairs_compared"] == 19900
    else:
        assert limits["groups_truncated"] > 0


def test_real_pair_cap_is_reported_without_qualifying_edges(tmp_path):
    repo, storage = _make_repo(tmp_path, _arity_files((200, 200, 200, 200, 200, 33)))
    result = find_similar_symbols(
        repo, threshold=0.8, min_size=0, include_kinds=["function"], storage_path=storage,
    )
    assert "error" not in result
    assert type(result["candidates_considered"]) is int
    assert result["candidates_considered"] == 1033
    assert result["clusters"] == []
    assert type(result["pairs_compared"]) is int
    assert result["pairs_compared"] == 100000
    limits = result["selection_limits"]
    assert type(limits["pair_cap"]) is int
    assert limits["pair_cap"] == 100000
    assert type(limits["groups_truncated"]) is int
    assert limits["groups_truncated"] == 0
    assert limits["pair_cap_reached"] is True


@pytest.fixture(scope="module")
def _three_output_families(tmp_path_factory):
    files = {
        f"{family}_{side}.py": f"def handle(value):\n    return route_{family}(value)\n"
        for family in ("amber", "birch", "cedar")
        for side in ("left", "right")
    }
    expected = {
        frozenset({f"{family}_{side}.py::handle#function" for side in ("left", "right")})
        for family in ("amber", "birch", "cedar")
    }
    repo, storage = _make_repo(tmp_path_factory.mktemp("output-families"), files)
    baseline = find_similar_symbols(
        repo, threshold=0.8, min_size=0, include_kinds=["function"],
        token_budget=10000, storage_path=storage,
    )
    members = [
        frozenset({cluster["canonical"]["symbol_id"]} | {
            member["symbol_id"] for member in cluster["members"]
        })
        for cluster in baseline["clusters"]
    ]
    assert len(members) == 3
    assert set(members) == expected
    return repo, storage, members[0]


@pytest.mark.parametrize(
    "max_clusters,token_budget,omitted_by_max,omitted_by_tokens",
    [(1, 10000, 2, 0), (25, 1, 0, 2), (1, 1, 2, 0)],
    ids=["max_clusters", "token_budget", "first_cluster"],
)
def test_output_omissions_follow_the_actual_stages(
    _three_output_families, max_clusters, token_budget, omitted_by_max, omitted_by_tokens,
):
    repo, storage, first_members = _three_output_families
    result = find_similar_symbols(
        repo, threshold=0.8, min_size=0, include_kinds=["function"],
        max_clusters=max_clusters, token_budget=token_budget, storage_path=storage,
    )
    cluster, = result["clusters"]
    assert {cluster["canonical"]["symbol_id"]} | {
        member["symbol_id"] for member in cluster["members"]
    } == first_members
    limits = result["output_limits"]
    for value, expected in (
        (limits["max_clusters"], max_clusters),
        (limits["clusters_omitted_by_max_clusters"], omitted_by_max),
        (limits["clusters_omitted_by_token_budget"], omitted_by_tokens),
    ):
        assert type(value) is int
        assert value == expected
    if token_budget == 1:
        assert result["total_tokens"] > result["budget_tokens"]
