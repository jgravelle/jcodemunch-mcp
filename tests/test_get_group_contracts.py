"""Tests for get_group_contracts — cross-repo shared-symbol API surface."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from jcodemunch_mcp.tools.get_group_contracts import get_group_contracts
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.package_registry import invalidate_registry_cache

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _index(folder: Path, store: Path) -> str:
    result = index_folder(str(folder), use_ai_summaries=False, storage_path=str(store))
    assert result["success"] is True, result
    return result["repo"]


def _build_group(tmp_path: Path):
    """Build three repos: provider (mylib), consumer_a, consumer_b — both consumers
    import named symbols from mylib."""
    provider_src = tmp_path / "provider"
    consumer_a_src = tmp_path / "consumer_a"
    consumer_b_src = tmp_path / "consumer_b"
    store = tmp_path / "store"
    for d in (provider_src, consumer_a_src, consumer_b_src, store):
        d.mkdir()

    # Provider publishes "mylib" with one public and one internal symbol.
    _write(provider_src / "pyproject.toml", '[project]\nname = "mylib"\n')
    _write(
        provider_src / "__init__.py",
        "def validate_token(t):\n    return bool(t)\n\n"
        "def _internal_helper(x):\n    return x + 1\n\n"
        "def unused_export():\n    return 42\n",
    )

    # Consumer A imports validate_token AND _internal_helper (leaky!)
    _write(consumer_a_src / "pyproject.toml", '[project]\nname = "consumer-a"\n')
    _write(
        consumer_a_src / "app.py",
        "from mylib import validate_token, _internal_helper\n\n"
        "def login(t):\n    return validate_token(t)\n\n"
        "def helper_call(x):\n    return _internal_helper(x)\n",
    )

    # Consumer B imports only validate_token
    _write(consumer_b_src / "pyproject.toml", '[project]\nname = "consumer-b"\n')
    _write(
        consumer_b_src / "service.py",
        "from mylib import validate_token\n\n"
        "def authenticate(t):\n    return validate_token(t)\n",
    )

    provider_id = _index(provider_src, store)
    consumer_a_id = _index(consumer_a_src, store)
    consumer_b_id = _index(consumer_b_src, store)
    invalidate_registry_cache()
    return provider_id, consumer_a_id, consumer_b_id, str(store)


def _public_group_history(tmp_path):
    """Observe the real dispatcher with owned config, index, home, and caches."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "config.jsonc").write_text(
        json.dumps({"context_providers": False, "share_savings": False, "server_output": "raw"}),
        encoding="utf-8",
    )
    cache = tmp_path / "token-cache"
    existing_cache = os.environ.get("TIKTOKEN_CACHE_DIR")
    if existing_cache and Path(existing_cache).is_dir():
        shutil.copytree(existing_cache, cache)
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    owned_home = tmp_path / "home"
    owned_home.mkdir()
    env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR")
        if key in os.environ
    }
    env.update({
        "CODE_INDEX_PATH": str(store),
        "HOME": str(owned_home),
        "USERPROFILE": str(owned_home),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "TIKTOKEN_CACHE_DIR": str(cache),
        "TMPDIR": str(temporary),
        "TEMP": str(temporary),
        "TMP": str(temporary),
    })
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--observe-history", str(tmp_path)],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=True, timeout=30,
    )
    observation = json.loads(completed.stdout)
    print(json.dumps(observation, sort_keys=True))
    return observation


def test_group_history_uses_latest_qualifying_date(tmp_path):
    observation = _public_group_history(tmp_path)
    contracts = {
        record["name"]: record
        for record in observation["result"]["contracts"]
        if record["exporting_repo"] == observation["provider"]
    }
    assert contracts["preferred"]["last_breaking_change"] == "2026-01-03"
    assert "last_breaking_change" not in contracts["ordinary"]


async def _observe_group_history(root):
    from jcodemunch_mcp.server import call_tool

    provider = root / "provider"
    provider.mkdir()
    _write(provider / "pyproject.toml", '[project]\nname = "mylib"\n')

    def write_symbol(name, value):
        _write(provider / f"{name}.py", f"def {name}(value):\n    option = {value}\n    return value + option\n")

    def git(*args, day=None):
        env = dict(os.environ)
        env.update({"GIT_AUTHOR_NAME": "Fixture Author", "GIT_COMMITTER_NAME": "Fixture Author",
                    "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})
        if day:
            date = f"2026-01-{day:02}T12:00:00Z"
            env.update({"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
        return subprocess.run(
            ["git", *args], cwd=provider, env=env, check=True, capture_output=True, text=True,
        ).stdout.strip()

    git("init", "-q")
    write_symbol("preferred", 1)
    write_symbol("ordinary", 1)
    git("add", "--", "pyproject.toml", "preferred.py", "ordinary.py")
    git("commit", "-q", "-m", "seed provider", day=1)
    for day, subject in (
        (2, "rename temporary value"),
        (3, "add fixture option"),
        (4, "test fixture note"),
        (5, "docs fixture note"),
    ):
        write_symbol("preferred", day)
        git("add", "--", "preferred.py")
        git("commit", "-q", "-m", subject, day=day)
    for day, subject in ((6, "correct fixture"), (7, "test fixture note"), (8, "docs fixture note")):
        write_symbol("ordinary", day)
        git("add", "--", "ordinary.py")
        git("commit", "-q", "-m", subject, day=day)

    consumers = [root / "consumer_a", root / "consumer_b"]
    for consumer in consumers:
        _write(consumer / "pyproject.toml", f'[project]\nname = "{consumer.name}"\n')
        _write(
            consumer / "app.py",
            "from mylib.preferred import preferred\nfrom mylib.ordinary import ordinary\n\n"
            "def use(value):\n    return preferred(value) + ordinary(value)\n",
        )

    async def call(name, arguments):
        response = await call_tool(name, arguments)
        assert not getattr(response, "isError", False), response
        content = response.content if hasattr(response, "content") else response
        payload = json.loads(content[0].text)
        assert "error" not in payload, payload
        return payload

    repos = []
    for repo in [provider, *consumers]:
        indexed = await call("index_folder", {"path": str(repo), "use_ai_summaries": False})
        repos.append(indexed["repo"])
    result = await call("get_group_contracts", {"repos": repos})
    return {"provider": repos[0], "result": result}


class TestGroupContractsHappyPath:
    def test_shared_symbol_becomes_de_facto_api(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=2, storage_path=store,
        )
        assert "error" not in result, result
        names = [c["name"] for c in result["contracts"]]
        assert "validate_token" in names
        vt = next(c for c in result["contracts"] if c["name"] == "validate_token")
        assert vt["verdict"] == "de_facto_api"
        assert vt["importer_count"] == 2

    def test_unresolvable_member_reported(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, "does-not-exist-anywhere"],
            min_importers=1, storage_path=store,
        )
        # Should still succeed (we have 2 resolved members) and surface the unresolved
        if "error" in result:
            # Acceptable: if too many unresolved, error is reasonable
            assert "Could not resolve" in result["error"]
        else:
            assert "unresolved_repos" in result
            assert "does-not-exist-anywhere" in result["unresolved_repos"]


class TestGroupContractsClassification:
    def test_leaky_internal_detected(self, tmp_path):
        """Underscore-prefixed symbol imported externally → leaky_internal verdict."""
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=1,
            include_internal=True, storage_path=store,
        )
        assert "error" not in result
        leaky = [c for c in result["contracts"] if c["verdict"] == "leaky_internal"]
        assert len(leaky) >= 1
        # _internal_helper should be the leaky one
        leaky_names = [c["name"] for c in leaky]
        assert "_internal_helper" in leaky_names

    def test_include_internal_false_hides_leaky(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=1,
            include_internal=False, storage_path=store,
        )
        assert "error" not in result
        leaky = [c for c in result["contracts"] if c["verdict"] == "leaky_internal"]
        assert leaky == []

    def test_dead_contract_opt_in_surfaces_unused_public_symbol(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=1,
            include_dead_contracts=True, storage_path=store,
        )
        assert "error" not in result
        dead = [c for c in result["contracts"] if c["verdict"] == "dead_contract"]
        names = [c["name"] for c in dead]
        # unused_export was public but never imported externally
        assert "unused_export" in names

    def test_dead_contract_off_by_default(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=1, storage_path=store,
        )
        assert "error" not in result
        dead = [c for c in result["contracts"] if c["verdict"] == "dead_contract"]
        assert dead == []


class TestGroupContractsFilters:
    def test_min_importers_gates(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        # min_importers=2: only validate_token qualifies (imported by both consumers)
        # _internal_helper is only imported by consumer_a (1)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=2, storage_path=store,
        )
        assert "error" not in result
        for c in result["contracts"]:
            assert c["importer_count"] >= 2

    def test_classify_false_emits_shared(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=1, classify=False, storage_path=store,
        )
        assert "error" not in result
        for c in result["contracts"]:
            assert c["verdict"] == "shared"


class TestGroupContractsMetadata:
    def test_stability_score_present(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=1, storage_path=store,
        )
        assert "error" not in result
        for c in result["contracts"]:
            assert "stability_score" in c
            # (L-398) This fixture is not a git repository, so churn is
            # unmeasured and the score is withheld, never read as 1.0.
            if c.get("churn_unmeasured"):
                assert c["stability_score"] is None
                assert c["churn_commits_window"] is None
            else:
                assert 0.0 <= c["stability_score"] <= 1.0

    def test_verdict_counts_present(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=1, storage_path=store,
        )
        assert "verdict_counts" in result
        assert isinstance(result["verdict_counts"], dict)

    def test_group_field_echoed(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=1, storage_path=store,
        )
        assert "error" not in result
        assert set(result["group"]) == {provider, a, b}


class TestGroupContractsErrors:
    def test_single_repo_rejected(self, tmp_path):
        provider, _a, _b, store = _build_group(tmp_path)
        result = get_group_contracts(repos=[provider], storage_path=store)
        assert "error" in result

    def test_empty_repos_rejected(self, tmp_path):
        result = get_group_contracts(repos=[], storage_path=str(tmp_path))
        assert "error" in result

    def test_all_unresolved_rejected(self, tmp_path):
        provider, _a, _b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=["nope-a", "nope-b"], storage_path=store,
        )
        assert "error" in result

    def test_invalid_min_importers(self, tmp_path):
        provider, a, b, store = _build_group(tmp_path)
        result = get_group_contracts(
            repos=[provider, a, b], min_importers=0, storage_path=store,
        )
        assert "error" in result

    def test_no_indexed_repos(self, tmp_path):
        result = get_group_contracts(
            repos=["foo", "bar"], storage_path=str(tmp_path / "empty"),
        )
        assert "error" in result


if __name__ == "__main__":
    assert sys.argv[1] == "--observe-history"
    print(json.dumps(asyncio.run(_observe_group_history(Path(sys.argv[2])))))
