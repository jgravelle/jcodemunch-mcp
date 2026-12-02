"""Count-limited provenance through real indexing and the public dispatcher."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def _public_history(tmp_path, versions, max_commits):
    """Run with a fresh process and temporary config, index, and cache paths."""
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
        [sys.executable, str(Path(__file__).resolve()), "--observe", str(tmp_path),
         json.dumps(versions), str(max_commits)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    observation = json.loads(completed.stdout)
    print(json.dumps(observation, sort_keys=True))
    return observation


def test_capped_line_history_does_not_report_a_later_edit_as_origin(tmp_path):
    observation = _public_history(
        tmp_path,
        [f"def work():\n    value = {value}\n    return value\n" for value in (1, 2, 3)],
        2,
    )
    result = observation["result"]
    _creation, bugfix, refactor = observation["commits"]
    assert result["origin"] is None
    assert result["history_coverage"] == {"max_commits": 2, "truncated": True}
    assert [entry["sha"] for entry in result["lineage"]] == [refactor[:12], bugfix[:12]]


def test_exact_count_limit_preserves_the_available_origin(tmp_path):
    observation = _public_history(
        tmp_path,
        [f"def work():\n    value = {value}\n    return value\n" for value in (1, 2, 3)],
        3,
    )
    result = observation["result"]
    creation, bugfix, refactor = observation["commits"]
    assert result["origin"]["sha"] == creation[:12]
    assert result["history_coverage"] == {"max_commits": 3, "truncated": False}
    assert [entry["sha"] for entry in result["lineage"]] == [refactor[:12], bugfix[:12], creation[:12]]


def test_file_filtering_does_not_hide_the_query_count_limit(tmp_path):
    observation = _public_history(
        tmp_path,
        [f"marker = {value}\n" + "\n" * 10 + "def work(): return 1\n" for value in (0, 1, 2)],
        2,
    )
    result = observation["result"]
    _creation, _bugfix, refactor = observation["commits"]
    assert [entry["sha"] for entry in result["lineage"]] == [refactor[:12]]
    assert result["origin"] is None
    assert result["history_coverage"] == {"max_commits": 2, "truncated": True}


async def _observe(root, versions, max_commits):
    from jcodemunch_mcp.server import call_tool

    repo = root / "project"
    repo.mkdir()

    def git(*args, date=None):
        env = dict(os.environ)
        env.update({"GIT_AUTHOR_NAME": "Fixture Author", "GIT_COMMITTER_NAME": "Fixture Author",
                    "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})
        if date:
            env.update({"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
        return subprocess.run(
            ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True,
        ).stdout.strip()

    git("init", "-q")
    commits = []
    for number, (source, subject) in enumerate(zip(versions, ("create work", "fix work", "refactor work")), 1):
        (repo / "plain.py").write_text(source, encoding="utf-8")
        git("add", "--", "plain.py")
        git("commit", "-q", "-m", subject, date=f"2026-01-0{number}T12:00:00Z")
        commits.append(git("rev-parse", "HEAD"))

    async def call(name, arguments):
        response = await call_tool(name, arguments)
        assert not getattr(response, "isError", False), response
        content = response.content if hasattr(response, "content") else response
        payload = json.loads(content[0].text)
        assert "error" not in payload, payload
        return payload

    indexed = await call("index_folder", {"path": str(repo), "use_ai_summaries": False})
    result = await call("get_symbol_provenance", {
        "repo": indexed["repo"], "symbol": "work", "max_commits": max_commits,
    })
    return {"commits": commits, "result": result}


if __name__ == "__main__":
    assert sys.argv[1] == "--observe"
    print(json.dumps(asyncio.run(_observe(Path(sys.argv[2]), json.loads(sys.argv[3]), int(sys.argv[4])))))
