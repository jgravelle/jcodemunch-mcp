"""Tests for get_extraction_candidates tool."""

import pytest
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.tools.get_extraction_candidates import get_extraction_candidates
from jcodemunch_mcp.tools.index_folder import index_folder

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")


_PROVIDERS = {
    # Four conditionals plus the straight-through path give complexity 5.
    "py": (
        "def expensive(x):\n"
        "    if x > 0:\n        x += 1\n"
        "    if x > 1:\n        x += 1\n"
        "    if x > 2:\n        x += 1\n"
        "    if x > 3:\n        x += 1\n"
        "    return x\n"
    ),
    "ts": (
        "export function expensive(x: number): number {\n"
        "    if (x > 0) { x += 1; }\n"
        "    if (x > 1) { x += 1; }\n"
        "    if (x > 2) { x += 1; }\n"
        "    if (x > 3) { x += 1; }\n"
        "    return x;\n}\n"
    ),
}


def _index_callers(src, store):
    result = index_folder(
        str(src), use_ai_summaries=False, storage_path=str(store),
        context_providers=False,
    )
    assert result["success"] is True
    return result["repo"]


@pytest.mark.usefixtures("the_disk_confirms")
@pytest.mark.parametrize("extension", ["py", "ts"])
def test_only_invoking_importers_cross_the_caller_threshold(tmp_path, extension):
    src = tmp_path / "src"
    src.mkdir()
    store = tmp_path / "store"
    (src / f"provider.{extension}").write_text(_PROVIDERS[extension])
    if extension == "py":
        first = "from provider import expensive as invoke\ninvoke(1)\n"
        # A module import has no imported names, but still resolves to provider.
        # The invoked alias belongs to legacy, not the target provider.
        (src / "legacy.py").write_text("def expensive(x):\n    return x\n")
        second = (
            "import provider\nfrom legacy import expensive as legacy_call\nlegacy_call(1)\n"
        )
        invocation = "\ndef consume(x):\n    return provider.expensive(x)\n"
    else:
        first = "import { expensive as invoke } from './provider';\ninvoke(1);\n"
        second = "import { expensive } from './provider';\n"
        invocation = "\nfunction consume(x: number) { return expensive(x); }\n"
    (src / f"a.{extension}").write_text(first)
    (src / f"b.{extension}").write_text(second)
    repo = _index_callers(src, store)

    before = get_extraction_candidates(
        repo, f"provider.{extension}", min_complexity=5, min_callers=2,
        storage_path=str(store),
    )
    assert before["candidates"] == []
    assert before["call_analysis"] == {
        "complete": True, "unavailable_files": [],
        "unavailable_files_total": 0, "unavailable_files_truncated": False,
    }

    (src / f"b.{extension}").write_text(second + invocation)
    repo = _index_callers(src, store)
    after = get_extraction_candidates(
        repo, f"provider.{extension}", min_complexity=5, min_callers=2,
        storage_path=str(store),
    )
    assert len(after["candidates"]) == 1
    candidate = after["candidates"][0]
    assert candidate["name"] == "expensive"
    assert candidate["cyclomatic"] == 5
    assert candidate["caller_count"] == 2
    assert set(candidate["caller_files"]) == {f"a.{extension}", f"b.{extension}"}
    assert candidate["score"] == 10
    assert after["call_analysis"] == {
        "complete": True, "unavailable_files": [],
        "unavailable_files_total": 0, "unavailable_files_truncated": False,
    }


def test_unavailable_importer_keeps_the_supported_caller(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    store = tmp_path / "store"
    (src / "provider.ts").write_text(_PROVIDERS["ts"])
    (src / "zz_supported.ts").write_text(
        "import { expensive as invoke } from './provider';\ninvoke(1);\n"
    )
    # One more unavailable file than the diagnostic sample can show. Keep the
    # supported caller after these names so a sample must not stop analysis.
    unavailable = {f"view_{i:02d}.svelte" for i in range(21)}
    for name in sorted(unavailable):
        (src / name).write_text(
            "<script>\nimport { expensive } from './provider';\nexpensive(1);\n</script>\n"
        )
    repo = _index_callers(src, store)
    result = get_extraction_candidates(
        repo, "provider.ts", min_complexity=5, min_callers=1, storage_path=str(store),
    )
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate["caller_files"] == ["zz_supported.ts"]
    assert candidate["caller_count"] == 1
    assert candidate["score"] == 5
    analysis = result["call_analysis"]
    assert analysis["complete"] is False
    sample = analysis["unavailable_files"]
    sample_files = [item["file"] for item in sample]
    assert len(sample_files) == 20
    assert analysis["unavailable_files_total"] == len(unavailable)
    assert analysis["unavailable_files_truncated"] is True
    assert sample_files == sorted(unavailable)[:len(sample_files)]
    assert all(item["reason"] for item in sample)


def test_python_decorators_and_callback_arguments_count_as_uses(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    store = tmp_path / "store"
    (src / "provider.py").write_text(
        "def expensive(value):\n"
        "    if value is None:\n        return value\n"
        "    if value is False:\n        return value\n"
        "    if value is True:\n        return value\n"
        "    if value == '':\n        return value\n"
        "    return value\n"
    )
    (src / "decorated.py").write_text(
        "from provider import expensive as decorate\n"
        "@decorate\ndef identity(value):\n    return value\n"
    )
    (src / "positional.py").write_text(
        "from provider import expensive as callback\n"
        "values = list(map(callback, [1, 2]))\n"
    )
    (src / "keyword.py").write_text(
        "from provider import expensive as callback\n"
        "values = sorted([2, 1], key=callback)\n"
    )
    (src / "import_only.py").write_text("from provider import expensive\n")
    repo = _index_callers(src, store)

    result = get_extraction_candidates(
        repo, "provider.py", min_complexity=5, min_callers=0, storage_path=str(store),
    )
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate["name"] == "expensive"
    assert candidate["cyclomatic"] == 5
    assert candidate["caller_count"] == 3
    assert set(candidate["caller_files"]) == {"decorated.py", "positional.py", "keyword.py"}
    assert candidate["score"] == 15
    assert result["call_analysis"]["complete"] is True


@pytest.mark.usefixtures("the_disk_confirms")
def test_missing_cached_importer_keeps_the_supported_caller(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    store = tmp_path / "store"
    (src / "provider.py").write_text(_PROVIDERS["py"])
    for name in ("a_missing.py", "z_supported.py"):
        (src / name).write_text("from provider import expensive\nexpensive(1)\n")
    repo = _index_callers(src, store)
    owner, name = repo.split("/", 1)
    cached = IndexStore(base_path=str(store))._content_dir(owner, name) / "a_missing.py"
    assert cached.is_file()
    cached.unlink()

    result = get_extraction_candidates(
        repo, "provider.py", min_complexity=5, min_callers=1, storage_path=str(store),
    )
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate["caller_files"] == ["z_supported.py"]
    assert candidate["caller_count"] == 1
    assert candidate["score"] == 5
    analysis = result["call_analysis"]
    assert analysis["complete"] is False
    assert [item["file"] for item in analysis["unavailable_files"]] == ["a_missing.py"]
    assert analysis["unavailable_files_total"] == 1
    assert analysis["unavailable_files_truncated"] is False
    assert analysis["unavailable_files"][0]["reason"]


def test_unavailable_call_recognition_is_not_a_complete_zero(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    store = tmp_path / "store"
    (src / "provider.dart").write_text("int expensive(int x) { return x; }\n")
    (src / "consumer.dart").write_text(
        "import './provider.dart';\nvoid main() { expensive(1); }\n"
    )
    repo = _index_callers(src, store)
    result = get_extraction_candidates(
        repo, "provider.dart", min_complexity=1, min_callers=1, storage_path=str(store),
    )
    assert result["candidates"] == []
    analysis = result["call_analysis"]
    assert analysis["complete"] is False
    assert [item["file"] for item in analysis["unavailable_files"]] == ["consumer.dart"]
    assert analysis["unavailable_files_total"] == 1
    assert analysis["unavailable_files_truncated"] is False
    assert analysis["unavailable_files"][0]["reason"]


def test_over_budget_importer_is_excluded_and_disclosed(tmp_path, monkeypatch):
    # The small slow-Python shape from test_parse_budget_cancels.py. Keep the
    # existing budget on for indexing too: a parse-failed file remains reachable.
    monkeypatch.setenv("JCODEMUNCH_PARSE_BUDGET_SECONDS", "0.25")
    src = tmp_path / "src"
    src.mkdir()
    store = tmp_path / "store"
    (src / "provider.py").write_text(_PROVIDERS["py"])
    (src / "slow.py").write_text(
        "from provider import expensive\nexpensive(1)\n\n" + "#\n" * 15000
    )
    repo = _index_callers(src, store)
    result = get_extraction_candidates(
        repo, "provider.py", min_complexity=5, min_callers=1, storage_path=str(store),
    )
    assert result["candidates"] == []
    analysis = result["call_analysis"]
    assert analysis["complete"] is False
    assert [item["file"] for item in analysis["unavailable_files"]] == ["slow.py"]
    assert analysis["unavailable_files"][0]["reason"]


def _build_repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    store = tmp_path / "store"
    store.mkdir()

    # A utility module with a complex function called from multiple files
    (src / "utils.py").write_text(
        "def complex_util(x, y, z):\n"
        "    if x > 0:\n"
        "        if y > 0:\n"
        "            if z > 0:\n"
        "                return x + y + z\n"
        "            else:\n"
        "                return x + y\n"
        "        elif y < 0:\n"
        "            return x - y\n"
        "        else:\n"
        "            return x\n"
        "    elif x < 0:\n"
        "        return -x\n"
        "    else:\n"
        "        return 0\n\n"
        "def simple_fn():\n"
        "    return 42\n"
    )
    (src / "a.py").write_text("from utils import complex_util\nresult = complex_util(1, 2, 3)\n")
    (src / "b.py").write_text("from utils import complex_util\nresult = complex_util(4, 5, 6)\n")
    (src / "c.py").write_text("from utils import complex_util\nresult = complex_util(7, 8, 9)\n")

    r = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert r["success"] is True
    return r["repo"], str(store)


class TestGetExtractionCandidates:
    def test_returns_candidates_structure(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        result = get_extraction_candidates(
            repo=repo, file_path="utils.py", storage_path=store
        )
        assert "candidates" in result
        assert "file" in result
        assert isinstance(result["candidates"], list)

    def test_candidate_has_required_fields(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        result = get_extraction_candidates(
            repo=repo, file_path="utils.py", min_complexity=1, min_callers=1,
            storage_path=store,
        )
        for c in result["candidates"]:
            assert "id" in c
            assert "name" in c
            assert "cyclomatic" in c
            assert "caller_count" in c
            assert "caller_files" in c
            assert "score" in c
            assert c["score"] >= 0

    def test_min_complexity_filters(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        result_low = get_extraction_candidates(
            repo=repo, file_path="utils.py", min_complexity=1, min_callers=1,
            storage_path=store,
        )
        result_high = get_extraction_candidates(
            repo=repo, file_path="utils.py", min_complexity=100, min_callers=1,
            storage_path=store,
        )
        assert len(result_low["candidates"]) >= len(result_high["candidates"])

    def test_min_callers_filters(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        result_low = get_extraction_candidates(
            repo=repo, file_path="utils.py", min_complexity=1, min_callers=1,
            storage_path=store,
        )
        result_high = get_extraction_candidates(
            repo=repo, file_path="utils.py", min_complexity=1, min_callers=100,
            storage_path=store,
        )
        assert len(result_low["candidates"]) >= len(result_high["candidates"])

    def test_results_sorted_by_score(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        result = get_extraction_candidates(
            repo=repo, file_path="utils.py", min_complexity=1, min_callers=1,
            storage_path=store,
        )
        scores = [c["score"] for c in result["candidates"]]
        assert scores == sorted(scores, reverse=True)

    def test_missing_repo_returns_error(self, tmp_path):
        result = get_extraction_candidates(
            repo="no_such_repo", file_path="utils.py", storage_path=str(tmp_path)
        )
        assert "error" in result

    def test_missing_file_returns_error(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        result = get_extraction_candidates(
            repo=repo, file_path="nonexistent_xyz.py", storage_path=store
        )
        assert "error" in result

    def test_timing_present(self, tmp_path):
        repo, store = _build_repo(tmp_path)
        result = get_extraction_candidates(
            repo=repo, file_path="utils.py", storage_path=store
        )
        assert "_meta" in result
        assert "timing_ms" in result["_meta"]
