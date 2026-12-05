"""A full re-index keeps the embedding metadata beside the vectors it describes (#522).

`save_index` cleared the whole `meta` table, and `EmbeddingStore` keeps
`embed_dimension` / `embed_model` / `embed_task_type` there. A full save left
`symbol_embeddings` in place, so the store held vectors with no record of what
produced them. A semantic `search_symbols` then stamped the store with the
current model as it embedded the symbols with no vector, and after a model
change `embed_repo`'s check (#500) compared the new model with itself.

The keys are read off `embedding_store` rather than listed here, so a key the
embedding store adds later is covered on arrival.

Eligible complete root publications reclaim vectors without current symbols.
Empty discoveries, targeted updates and incomplete coverage retain the cohort.
The matrix reader and public reclaimed count observe the committed result;
live values and the embedding model stamp survive either outcome.
"""

import sqlite3
import subprocess

import pytest

from jcodemunch_mcp.reindex_state import WatcherChange
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.storage import embedding_store as es_mod
from jcodemunch_mcp.storage.embedding_matrix import get_matrix
from jcodemunch_mcp.storage.embedding_store import EmbeddingStore
from jcodemunch_mcp.storage.index_store import PARSER_GENERATION
from jcodemunch_mcp.tools import _indexing_pipeline
from jcodemunch_mcp.tools import index_folder as index_folder_module
from jcodemunch_mcp.tools.index_file import index_file
from jcodemunch_mcp.tools.index_folder import index_folder

EMBED_KEYS = sorted(
    value for name, value in vars(es_mod).items()
    if name.startswith("_EMBED_") and name.endswith("_KEY")
)


def _index(src, store, **kw):
    result = index_folder(str(src), use_ai_summaries=False, storage_path=str(store), **kw)
    assert result["success"] is True, result
    return result


def _db_path(store, repo):
    owner, name = repo.split("/", 1)
    return IndexStore(base_path=str(store))._sqlite._db_path(owner, name)


def _meta(db):
    conn = sqlite3.connect(str(db))
    try:
        return dict(conn.execute("SELECT key, value FROM meta").fetchall())
    finally:
        conn.close()


@pytest.fixture
def embedded(tmp_path):
    src = tmp_path / "src"
    store = tmp_path / "store"
    src.mkdir()
    store.mkdir()
    (src / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    result = _index(src, store)
    db = _db_path(store, result["repo"])
    es = EmbeddingStore(db)
    # what a completed embed_repo leaves behind
    es.set_dimension(8, "BAAI/bge-m3")
    es.set_task_type("")
    es.set_many({"main.py::main#function": [0.1] * 8})
    return src, store, db, es


def test_the_embedding_store_declares_its_meta_keys():
    assert len(EMBED_KEYS) >= 3
    assert all(key.startswith(es_mod.META_KEY_PREFIX) for key in EMBED_KEYS)


def test_a_full_reindex_keeps_the_embedding_metadata(embedded):
    src, store, db, es = embedded
    before = {k: v for k, v in _meta(db).items() if k in EMBED_KEYS}
    assert sorted(before) == EMBED_KEYS

    (src / "extra.py").write_text("def extra():\n    return 2\n", encoding="utf-8")
    _index(src, store, incremental=False)

    assert es.count() == 1
    assert {k: v for k, v in _meta(db).items() if k in EMBED_KEYS} == before
    assert (es.get_dimension(), es.get_model(), es.get_task_type()) == (8, "BAAI/bge-m3", "")


def test_a_full_save_still_replaces_the_index_own_keys(embedded):
    """The save drops what it owns: an index key the new index does not write
    must not survive from the old one."""
    src, store, db, _es = embedded
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('stale_index_key', 'old')")
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('embedx', 'not the store')")
    conn.commit()
    conn.close()

    _index(src, store, incremental=False)

    meta = _meta(db)
    assert "stale_index_key" not in meta
    assert "embedx" not in meta
    assert meta["index_version"]


@pytest.fixture
def vector_cohort(tmp_path):
    src = tmp_path / "src"
    store = tmp_path / "store"
    src.mkdir()
    (src / "main.py").write_text("def old_name():\n    return 1\n", encoding="utf-8")
    (src / "keep.py").write_text("def keep():\n    return 2\n", encoding="utf-8")
    result = _index(src, store, context_providers=False, identity_mode="local")
    es, vectors = _stored_vector_cohort(store, result["repo"])
    return src, store, result["repo"], es, vectors


def _stored_vector_cohort(
    store, repo, old_id="main.py::old_name#function", keep_id="keep.py::keep#function",
):
    es = EmbeddingStore(_db_path(store, repo))
    vectors = {
        old_id: [1.0, 0.0, 0.0],
        keep_id: [0.25, 0.5, 0.75],
        "retired.py::retired#function": [0.0, 1.0, 0.0],
    }
    es.set_dimension(3, "fixture/model")
    es.set_task_type("search_document")
    es.set_many(vectors)
    return es, vectors


@pytest.mark.parametrize("incremental", [True, False])
def test_complete_root_publication_reclaims_only_unowned_vectors(vector_cohort, incremental):
    src, store, repo, es, vectors = vector_cohort
    (src / "main.py").write_text("def renamed():\n    return 1\n", encoding="utf-8")
    db = _db_path(store, repo)
    assert get_matrix(db).id_set == set(vectors)

    result = _index(src, store, context_providers=False, identity_mode="local", incremental=incremental)

    assert get_matrix(db).id_set == {"keep.py::keep#function"}
    assert result["embeddings_reclaimed"] == 2
    index = IndexStore(base_path=str(store)).load_index(*repo.split("/", 1))
    assert "main.py::renamed#function" in {s["id"] for s in index.symbols}
    assert es.get_all_ids() == {"keep.py::keep#function"}
    assert es.get("keep.py::keep#function") == vectors["keep.py::keep#function"]
    assert es.read_meta() == {
        "has_vectors": True, "dimension": 3,
        "model": "fixture/model", "task_type": "search_document",
    }


@pytest.mark.parametrize("incremental", [True, False])
def test_incomplete_root_publication_keeps_the_entire_vector_cohort(vector_cohort, incremental):
    src, store, repo, es, vectors = vector_cohort
    (src / "main.py").write_text(
        "def old_name():\n    return 1\n#" + "x" * 200 + "\n", encoding="utf-8",
    )
    (src / "keep.py").write_text(
        "def keep():\n    return 3\n\ndef added():\n    return 4\n", encoding="utf-8",
    )

    result = _index(
        src, store, context_providers=False, identity_mode="local",
        max_size=100, incremental=incremental,
    )

    index = IndexStore(base_path=str(store)).load_index(*repo.split("/", 1))
    assert "keep.py::added#function" in {s["id"] for s in index.symbols}
    assert index.coverage["complete"] is False
    assert index.coverage["withheld"]["too_large"] == 1
    assert es.get_all_ids() == set(vectors)
    assert {sid: es.get(sid) for sid in vectors} == vectors
    assert es.read_meta() == {
        "has_vectors": True, "dimension": 3,
        "model": "fixture/model", "task_type": "search_document",
    }
    assert result["embeddings_reclaimed"] == 0


@pytest.mark.parametrize("parser_upgrade", [False, True])
def test_empty_root_reconciliation_keeps_vectors_for_repair(vector_cohort, parser_upgrade):
    src, store, repo, es, vectors = vector_cohort
    stamp = es.read_meta()
    if parser_upgrade:
        with sqlite3.connect(str(_db_path(store, repo))) as conn:
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'parser_generation'",
                (str(PARSER_GENERATION - 1),),
            )
        conn.close()
    for path in src.glob("*.py"):
        path.unlink()

    result = _index(src, store, context_providers=False, identity_mode="local")

    assert result["requested_incremental"] is True
    assert result["performed_incremental"] is (not parser_upgrade)
    if parser_upgrade:
        assert result["rebuild_reason"] == "parser_generation_upgrade"
    else:
        assert result["full_deletion"] is True
    index = IndexStore(base_path=str(store)).load_index(*repo.split("/", 1))
    assert index.symbols == []
    assert es.get_all_ids() == set(vectors)
    assert {sid: es.get(sid) for sid in vectors} == vectors
    assert es.read_meta() == stamp
    assert result["embeddings_reclaimed"] == 0


def test_listed_publication_keeps_the_vector_cohort(vector_cohort):
    src, store, repo, es, vectors = vector_cohort
    stamp = es.read_meta()
    (src / "main.py").write_text("def renamed():\n    return 1\n", encoding="utf-8")

    result = _index(
        src, store, context_providers=False, identity_mode="local", paths=["main.py"],
    )

    index = IndexStore(base_path=str(store)).load_index(*repo.split("/", 1))
    assert "main.py::renamed#function" in {s["id"] for s in index.symbols}
    assert es.get_all_ids() == set(vectors)
    assert {sid: es.get(sid) for sid in vectors} == vectors
    assert es.read_meta() == stamp
    assert result["embeddings_reclaimed"] == 0


def test_subfolder_publication_keeps_the_vector_cohort(tmp_path):
    src, store = tmp_path / "src", tmp_path / "store"
    (src / "a").mkdir(parents=True)
    (src / "b").mkdir()
    subprocess.run(["git", "init", "-q", str(src)], check=True, capture_output=True)
    (src / "a/main.py").write_text("def old_name():\n    return 1\n", encoding="utf-8")
    (src / "b/keep.py").write_text("def keep():\n    return 2\n", encoding="utf-8")
    first = _index(src, store, context_providers=False, identity_mode="git")
    repo = first["repo"]
    es, vectors = _stored_vector_cohort(
        store, repo, "a/main.py::old_name#function", "b/keep.py::keep#function",
    )
    stamp = es.read_meta()
    (src / "a/main.py").write_text("def renamed():\n    return 1\n", encoding="utf-8")

    result = _index(src / "a", store, context_providers=False, identity_mode="git")

    assert result["repo"] == repo
    index = IndexStore(base_path=str(store)).load_index(*repo.split("/", 1))
    assert "a/main.py::renamed#function" in {s["id"] for s in index.symbols}
    assert "b/keep.py::keep#function" in {s["id"] for s in index.symbols}
    assert es.get_all_ids() == set(vectors)
    assert {sid: es.get(sid) for sid in vectors} == vectors
    assert es.read_meta() == stamp
    assert result["embeddings_reclaimed"] == 0


def test_watcher_publication_keeps_the_vector_cohort(vector_cohort):
    src, store, repo, es, vectors = vector_cohort
    stamp = es.read_meta()
    main = src / "main.py"
    main.write_text("def renamed():\n    return 1\n", encoding="utf-8")

    result = _index(
        src, store, context_providers=False, identity_mode="local",
        changed_paths=[WatcherChange("modified", str(main.resolve()), "__cache_miss__")],
    )

    assert result["fast_path"] is True
    index = IndexStore(base_path=str(store)).load_index(*repo.split("/", 1))
    assert "main.py::renamed#function" in {s["id"] for s in index.symbols}
    assert es.get_all_ids() == set(vectors)
    assert {sid: es.get(sid) for sid in vectors} == vectors
    assert es.read_meta() == stamp
    assert result["embeddings_reclaimed"] == 0


def test_parse_failed_publication_keeps_the_vector_cohort(vector_cohort, monkeypatch):
    src, store, repo, es, vectors = vector_cohort
    stamp = es.read_meta()
    (src / "main.py").write_text("def renamed():\n    return 1\n", encoding="utf-8")
    for module in (index_folder_module, _indexing_pipeline):
        real = module.parse_file

        def parse(content, rel_path, language, *args, _real=real, **kwargs):
            if rel_path == "main.py":
                raise RuntimeError("grammar raised")
            return _real(content, rel_path, language, *args, **kwargs)

        monkeypatch.setattr(module, "parse_file", parse)

    result = _index(src, store, context_providers=False, identity_mode="local")

    index = IndexStore(base_path=str(store)).load_index(*repo.split("/", 1))
    assert index.coverage["complete"] is False
    assert index.coverage["withheld"]["parse_failed"] == 1
    assert index.coverage["parse_failed_files"] == ["main.py"]
    assert es.get_all_ids() == set(vectors)
    assert {sid: es.get(sid) for sid in vectors} == vectors
    assert es.read_meta() == stamp
    assert result["embeddings_reclaimed"] == 0


def test_unknown_carried_coverage_stays_unknown_until_reparsed(vector_cohort):
    src, store, repo, es, vectors = vector_cohort
    index_store = IndexStore(base_path=str(store))
    owner, name = repo.split("/", 1)
    generation = index_store.load_index(owner, name).parser_generation
    index_store._sqlite.set_coverage(owner, name, {})
    unknown = index_store.load_index(owner, name)
    assert unknown.coverage == {}
    assert unknown.parser_generation == generation
    stamp = {
        "has_vectors": True, "dimension": 3,
        "model": "fixture/model", "task_type": "search_document",
    }

    def assert_retained_cohort():
        assert es.get_all_ids() == set(vectors)
        assert {sid: es.get(sid) for sid in vectors} == vectors
        assert es.read_meta() == stamp

    # A known current gap remains False while keep.py carries unknown history.
    (src / "main.py").write_text(
        "def old_name():\n    return 1\n#" + "x" * 200 + "\n", encoding="utf-8",
    )
    result = _index(src, store, context_providers=False, identity_mode="local", max_size=100)
    index = index_store.load_index(owner, name)
    assert result["incremental"] is True
    assert result["deleted"] == 1
    assert "main.py::old_name#function" not in {s["id"] for s in index.symbols}
    assert index.coverage["complete"] is False
    assert index.coverage["withheld"]["too_large"] == 1
    assert index.coverage["parse_history_unknown"] is True
    assert_retained_cohort()

    (src / "main.py").write_text("def renamed():\n    return 1\n", encoding="utf-8")
    _index(src, store, context_providers=False, identity_mode="local", max_size=100)
    index = index_store.load_index(owner, name)
    assert "main.py::renamed#function" in {s["id"] for s in index.symbols}
    assert not index.coverage.get("withheld")
    assert index.coverage["complete"] is None
    assert index.coverage["parse_history_unknown"] is True
    assert_retained_cohort()

    # A real retained-row unreadable record, repaired by the public unchanged
    # file path, must not erase the remaining file's unknown parse history.
    coverage = dict(index_store._sqlite.get_coverage(owner, name))
    coverage.update(complete=False, unreadable_files=["main.py"])
    coverage["skip_counts"] = {**coverage.get("skip_counts", {}), "unreadable": 1}
    coverage["withheld"] = {**coverage.get("withheld", {}), "unreadable": 1}
    index_store._sqlite.set_coverage(owner, name, coverage)
    repaired = index_file(
        str(src / "main.py"), use_ai_summaries=False,
        context_providers=False, storage_path=str(store),
    )
    assert repaired["message"] == "File unchanged"
    index = index_store.load_index(owner, name)
    assert "unreadable_files" not in index.coverage
    assert not index.coverage.get("withheld")
    assert index.coverage["complete"] is None
    assert index.coverage["parse_history_unknown"] is True
    assert_retained_cohort()

    (src / "main.py").write_text("def renamed_again():\n    return 1\n", encoding="utf-8")
    _index(src, store, context_providers=False, identity_mode="local", max_size=100)
    index = index_store.load_index(owner, name)
    assert "main.py::renamed_again#function" in {s["id"] for s in index.symbols}
    assert index.coverage["complete"] is None
    assert index.coverage["parse_history_unknown"] is True
    assert_retained_cohort()

    _index(
        src, store, context_providers=False, identity_mode="local",
        max_size=100, incremental=False,
    )
    index = index_store.load_index(owner, name)
    assert index.coverage["complete"] is True
    assert "parse_history_unknown" not in index.coverage
    assert es.get_all_ids() == {"keep.py::keep#function"}
    assert es.get("keep.py::keep#function") == vectors["keep.py::keep#function"]
    assert es.read_meta() == stamp
