"""A folder reported as modified does not send the watcher into a full re-walk (L-256).

Writing a file inside a folder makes Windows report the folder itself as
modified, beside the file's own event. The watcher read any changed path that
is a directory as a topology change and called `index_folder` with
`changed_paths=None`, which re-discovers the whole repo: every file stat-ed,
gitignore-checked, secret-checked and opened for the binary test. Measured on
a maintainer box over one idle hour with 23 watched repos, 40 of 109 change
batches carried such a folder path, and the repos where agent sessions write
notes all day were re-walked on every note.

A modified folder carries no information its children's own events do not:
only an ADDED folder (a tree moved in) or the watched root (the watcher's own
rescan) needs discovery. A deleted folder is handled by the cached-prefix check
and is unchanged.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from jcodemunch_mcp import watcher
from jcodemunch_mcp.tools.index_folder import index_folder


def _indexed(tmp_path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    (root / "notes").mkdir(parents=True)
    (root / "code.py").write_text("def first():\n    return 1\n", encoding="utf-8")
    (root / "notes" / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    storage = str(tmp_path / "store")
    result = index_folder(str(root), use_ai_summaries=False, storage_path=storage, context_providers=False)
    assert result["success"] is True, result
    return root, storage


def _run_all(monkeypatch, cases: dict[str, tuple[Path, str, list[set]]]) -> dict[str, list[dict]]:
    """Feed one watch loop per case its batches, return each one's `index_folder` calls.

    The loops run side by side, so they share the 2.5 s in which a late call
    would still be seen. Each has its own folder and store, and a call is
    filed under the folder it names.
    """
    batches = {str(root): own for root, _storage, own in cases.values()}
    calls: dict[str, list[dict]] = {folder: [] for folder in batches}

    async def fake_awatch(folder_path, debounce_ms, yield_idle=False):
        for batch in batches[folder_path]:
            yield batch
        await asyncio.sleep(3600)
        yield set()

    monkeypatch.setattr(watcher, "_safe_awatch", fake_awatch)
    monkeypatch.setattr(watcher, "index_folder", lambda **kw: calls[kw["path"]].append(kw) or {"success": True, "message": "No changes detected"})

    async def drive():
        tasks = [
            asyncio.create_task(watcher._watch_single(
                str(root), 200, False, storage, None, False,
                skip_initial_index=True, quiet=True, context_providers=False,
            ))
            for root, storage, _own in cases.values()
        ]
        for _ in range(50):
            await asyncio.sleep(0.05)
            for task in tasks:
                if task.done():
                    task.result()
        for task in tasks:
            task.cancel()
        for ended in await asyncio.gather(*tasks, return_exceptions=True):
            assert ended is None or isinstance(ended, asyncio.CancelledError), ended

    asyncio.run(drive())
    return {name: calls[str(root)] for name, (root, _storage, _own) in cases.items()}


@pytest.fixture(scope="module")
def seen(tmp_path_factory) -> dict[str, tuple[Path, list[dict]]]:
    """Each case's folder and what the watcher did there, by the name of the case."""
    change = pytest.importorskip("watchfiles").Change
    cases = {}

    def case(name, prepare):
        root, storage = _indexed(tmp_path_factory.mktemp(name))
        cases[name] = (root, storage, [prepare(root)])

    def new_file(root):
        (root / "notes" / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
        return {(change.modified, str(root / "notes")), (change.added, str(root / "notes" / "b.py"))}

    def added_folder(root):
        (root / "moved_in").mkdir()
        (root / "moved_in" / "c.py").write_text("def c():\n    return 3\n", encoding="utf-8")
        return {(change.added, str(root / "moved_in"))}

    def modified_file(root):
        (root / "code.py").write_text("def second():\n    return 2\n", encoding="utf-8")
        return {(change.modified, str(root / "code.py"))}

    case("new_file", new_file)
    case("modified_folder", lambda root: {(change.modified, str(root / "notes"))})
    case("added_folder", added_folder)
    case("root", lambda root: {(change.modified, str(root))})
    case("modified_file", modified_file)
    case("late", lambda root: set())
    watch = watcher._watch_single

    async def watch_or_call_late(folder, *args, **kwargs):
        if folder != str(cases["late"][0]):
            return await watch(folder, *args, **kwargs)
        asyncio.get_running_loop().call_later(2.0, lambda: watcher.index_folder(path=folder, changed_paths=None))
        await asyncio.sleep(3600)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(watcher, "_watch_single", watch_or_call_late)
        calls = _run_all(patch, cases)
    return {name: (cases[name][0], calls[name]) for name in cases}


def _rewalks(calls: list[dict]) -> int:
    # A walk is `discover=True` (it still names the batch's files) or, from a
    # caller that names none, `changed_paths=None`.
    return sum(1 for c in calls if c.get("discover") or c.get("changed_paths") is None)


def test_a_new_file_beside_its_modified_folder_is_a_targeted_reindex(seen):
    """The reported shape: a note written into an existing folder."""
    root, calls = seen["new_file"]
    assert calls, "the new file was not indexed"
    assert _rewalks(calls) == 0, calls
    paths = {Path(c.path) for c in calls[0]["changed_paths"]}
    assert paths == {root / "notes" / "b.py"}, paths


def test_a_modified_folder_alone_triggers_no_rewalk(seen):
    _root, calls = seen["modified_folder"]
    assert _rewalks(calls) == 0, calls


def test_an_added_folder_still_triggers_discovery(seen):
    """A tree moved in arrives as one added folder, with no events for its files."""
    _root, calls = seen["added_folder"]
    assert _rewalks(calls) == 1, calls


def test_the_watchers_own_root_rescan_still_triggers_discovery(seen):
    """`_safe_awatch` yields `(modified, root)` after registering, to cover the arm gap."""
    _root, calls = seen["root"]
    assert _rewalks(calls) == 1, calls


def test_a_modified_file_is_still_a_targeted_reindex(seen):
    _root, calls = seen["modified_file"]
    assert calls and _rewalks(calls) == 0, calls


def test_a_call_that_comes_late_is_still_seen(seen):
    """Two cases above prove that something did NOT happen, so the wait must be long enough."""
    _root, calls = seen["late"]
    assert _rewalks(calls) == 1, calls
