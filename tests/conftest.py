"""Shared pytest fixtures for jcodemunch-mcp tests."""

import os
import sys
from pathlib import Path

import pytest

# `harness/` (thresholds, tiers) is a root-level dev package, deliberately
# outside src/ and the wheel. Tests reach it through the repo root, which
# pytest's prepend import mode does not put on sys.path by itself.
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def pytest_configure(config):
    """The workers share the compiling of the test files (see `compile_once.py`)."""
    from tests.compile_once import compile_my_share

    compile_my_share(config)


@pytest.fixture(autouse=True, scope="session")
def _no_network():
    """No test reaches the network (STANDARD N5).

    Before 2026-09-03 this was established by inspection only. Any outbound
    `socket.connect` to a non-loopback address raises; the in-process ASGI
    transports the HTTP tests use never touch a socket. A test that genuinely
    needs the network opts out with `@pytest.mark.network` (zero users today)
    and is excluded from every harness tier by that marker.
    """
    import socket

    real_connect = socket.socket.connect

    def guarded_connect(self, address, *a, **kw):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in ("127.0.0.1", "::1", "localhost", ""):
            raise RuntimeError(
                f"test attempted a network connection to {host!r}; tests are offline "
                "(STANDARD N5). Mark it @pytest.mark.network if it must reach out. "
                "If this is tiktoken fetching its BPE asset on a cold box, run "
                "`uv run python -m harness warm` once before pytest (FINDINGS F-14)."
            )
        return real_connect(self, address, *a, **kw)

    socket.socket.connect = guarded_connect
    try:
        yield
    finally:
        socket.socket.connect = real_connect


@pytest.fixture(autouse=True, scope="session")
def _shipped_sharing_default():
    """Tests see the SHIPPED `share_savings` default, whatever the runner sets.

    CI and the harness export `JCODEMUNCH_SHARE_SAVINGS=0` so that benchmark and
    smoke steps, which run outside this suite, do not report to the public
    savings total (cicd C-23). The variable is the fallback when no config file
    sets `share_savings`, so left in place a test reading the effective setting
    without a config file would read `False` where a user's box reads `True`.
    Nothing here can post: `_no_network` refuses the connection.
    """
    previous = os.environ.pop("JCODEMUNCH_SHARE_SAVINGS", None)
    yield
    if previous is not None:
        os.environ["JCODEMUNCH_SHARE_SAVINGS"] = previous


@pytest.fixture(autouse=True, scope="session")
def _pin_code_index_path(tmp_path_factory):
    """Point `CODE_INDEX_PATH` at a per-worker temp store for the whole run.

    ⚠⚠ Without this, any test calling `index_folder()` or constructing an
    `IndexStore` WITHOUT an explicit `storage_path` / `base_path` writes the
    DEVELOPER'S REAL `~/.code-index`. That was tolerable serially and is not
    under `pytest-xdist`: four workers index into one store, contend on the
    same `indexwrite` / `watcher` process-lock scopes, and produce failures
    that do not reproduce in isolation. `test_v1_108_2.py::
    test_probe_runs_when_identity_true` failed exactly once on a Linux CI leg
    on 2026-08-17, passed on a re-run of the identical tree, and survived all
    14 bisect pairings -- the signature of contention rather than a defect.

    ⚠ **SESSION-scoped, deliberately, not `tmp_path`.** Some fixtures are
    module-scoped and index once for several tests -- `served_repo` in
    `test_blast_radius_package_granular_verdict.py` indexes "where the SERVER
    looks", because `server.call_tool` hands `IndexStore` no `base_path`. A
    per-test pin would move the store out from under that write and turn a
    real assertion into a not-found path. One store per session keeps
    write-then-read fixtures working while still isolating from the real one.

    ⚠ Under xdist each worker is a separate process with its own
    `tmp_path_factory` base, so workers cannot collide with each other either.

    ⚠ A test that sets `CODE_INDEX_PATH` itself still wins: `monkeypatch`
    applies over this and restores to it, so per-test isolation composes on
    top rather than fighting it.
    """
    store = tmp_path_factory.mktemp("code-index")
    previous = os.environ.get("CODE_INDEX_PATH")
    os.environ["CODE_INDEX_PATH"] = str(store)
    try:
        yield store
    finally:
        if previous is None:
            os.environ.pop("CODE_INDEX_PATH", None)
        else:
            os.environ["CODE_INDEX_PATH"] = previous


@pytest.fixture
def the_disk_confirms():
    """For a test about saving, locks or two writers in a file that asks for
    `no_wait_for_the_disk`: it keeps the shipped setting."""


@pytest.fixture
def no_wait_for_the_disk(monkeypatch, request):
    """The index databases of this test don't wait until the disk has their writes.

    SQLite asks the disk to confirm each checkpoint, so that a crash of the
    OPERATING SYSTEM or a power cut loses nothing. No test can crash the machine
    and every database here is thrown away, yet on Linux that wait was most of
    what a test that indexes many folders cost. What a reader sees, the order of
    writes, locks and a killed PROCESS are the same either way.

    A file asks for it by name: `pytestmark = pytest.mark.usefixtures(...)`.
    ⚠ Not for every test, and never for one about saving, crash recovery, locks,
    two processes on one index or the time between two writes: in a file that
    asks, such a test takes `the_disk_confirms`. The wait also spaces writes in
    time, and a Linux file time moves in steps of some milliseconds. A file that
    joins must pass many times over on Linux. ⚠ This process only: a server or
    command a test starts keeps the shipped setting.
    """
    if "the_disk_confirms" in request.fixturenames:
        return
    from jcodemunch_mcp.storage import sqlite_store, text_filter

    waits, off = "PRAGMA synchronous = NORMAL", "PRAGMA synchronous = OFF"
    assert waits in sqlite_store._PRAGMAS, "the shipped setting moved: this fixture does nothing"
    monkeypatch.setattr(sqlite_store, "_PRAGMAS", [off if p == waits else p for p in sqlite_store._PRAGMAS])
    connect = text_filter._connect

    def without_waiting(content_dir):
        conn = connect(content_dir)
        conn.execute(off)
        return conn

    monkeypatch.setattr(text_filter, "_connect", without_waiting)


_TEMP_ENV = ("TMP", "TEMP", "TMPDIR")
# A directory a test leaves behind under one of these prefixes fails the test.
# `tmp` is what `tempfile.mkdtemp()` and `TemporaryDirectory()` name a directory
# with no prefix; `jcm` is the prefix this project's own code and tests use.
_LEAK_PREFIXES = ("tmp", "jcm")


@pytest.fixture(autouse=True, scope="session")
def _temp_inside_basetemp(tmp_path_factory):
    """Every temp directory a test makes lands inside pytest's own temp tree.

    Tests that called `tempfile.mkdtemp()` or `TemporaryDirectory()` wrote to
    the system temp, where nothing ever removed them, and subprocesses did
    the same. Pointing `tempfile.tempdir` and the `TMP`/`TEMP`/`TMPDIR`
    variables (which subprocesses read) at `<basetemp>/systemp` puts all of
    it where `tmp_path_retention_count` in pyproject cleans it. Under xdist
    each worker has its own basetemp.

    ⚠ A folder of its own, NOT the basetemp itself: every `tmp_path` is an
    entry of the basetemp (two, with pytest's `*current` link), so a
    worker's basetemp grows to thousands of entries, and the per-test leak
    check below lists the redirect target twice per test. Measured on
    Windows: 1 ms per listing at 500 entries, 10 ms at 5000; the first
    version of this fixture redirected to the basetemp and its Windows 3.12
    CI leg went over the full-tier wall Floor. `systemp` holds only leaks.
    ⚠ So `tmp_path` is NOT under `tempfile.gettempdir()` during a run;
    `test_watch_all_scope.py`, which needs it to be, points `tempfile.tempdir`
    at the basetemp for its own tests.
    """
    d = tmp_path_factory.mktemp("systemp", numbered=False)
    import tempfile

    # tiktoken keeps its BPE asset in `<system temp>/data-gym-cache` unless
    # TIKTOKEN_CACHE_DIR is set; moving the temp dir would hide the copy
    # `harness warm` fetched and send every token count to the network.
    pinned_tiktoken = "TIKTOKEN_CACHE_DIR" not in os.environ
    if pinned_tiktoken:
        os.environ["TIKTOKEN_CACHE_DIR"] = os.path.join(tempfile.gettempdir(), "data-gym-cache")
    previous_env = {k: os.environ.get(k) for k in _TEMP_ENV}
    previous_tempdir = tempfile.tempdir
    for k in _TEMP_ENV:
        os.environ[k] = str(d)
    tempfile.tempdir = str(d)
    try:
        yield d
    finally:
        tempfile.tempdir = previous_tempdir
        if pinned_tiktoken:
            os.environ.pop("TIKTOKEN_CACHE_DIR", None)
        for k, v in previous_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(autouse=True)
def _no_leaked_temp_dirs(_temp_inside_basetemp):
    """A test that leaves a `tmp*` or `jcm*` entry (folder or file) behind fails.

    The redirect above makes a leak harmless during the run; this makes it
    visible, so the test is fixed to use `tmp_path` (or to clean up) instead
    of relying on the redirect. Only top-level entries of the redirected temp
    folder are compared, before and after the test, so the check costs one
    small `listdir` per test.

    ⚠ Function scope only: a module- or session-scoped fixture is set up
    before `before` and torn down after the check, so its leak is not
    reported. The redirect still keeps it inside the basetemp.
    """
    d = _temp_inside_basetemp
    before = set(os.listdir(d))
    yield
    left = sorted(
        n for n in set(os.listdir(d)) - before if n.lower().startswith(_LEAK_PREFIXES)
    )
    if left:
        pytest.fail(
            f"this test left {len(left)} temp entr{'y' if len(left) == 1 else 'ies'} "
            f"behind: {left[:5]}. Use the tmp_path fixture, or remove what you create.",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _fresh_session(monkeypatch):
    """Every test starts from a fresh SESSION, as a fresh server process does (#801).

    The delivery ledger behind `_meta.already_delivered` (v1.108.167) and the
    steering counter behind `_meta.hint` (v1.108.158) live for the whole
    process, so a test reading `_meta` saw whatever earlier tests had served:
    `test_a_call_without_receipt_is_byte_identical` passed with its file and
    failed when selected by id. ⚠ The swap is the pattern
    `test_v1_108_167.py`'s `fresh_state` already used locally; nothing in `src/`
    holds `_state` or `_steer_state` by reference, so replacing the module
    globals reaches every reader. ⚠ `server` is patched only when something
    already imported it: importing it here would load the server for every
    test, and a first import builds a fresh `_steer_state` anyway.
    ⚠ (LEDGER L-74) The turn budget and the session journal are session state
    too, each a singleton its getter builds on first use: output served by
    earlier tests added up to a `budget_warning`, and negative evidence they
    recorded is what `plan_turn` cites as absence. Clearing the module globals
    gives each test what a fresh process starts with. Every reader calls the
    getter per call; nothing holds either instance.
    """
    from jcodemunch_mcp.storage import token_tracker
    from jcodemunch_mcp.tools import session_journal, turn_budget

    monkeypatch.setattr(token_tracker, "_state", token_tracker._State())
    monkeypatch.setattr(turn_budget, "_budget", None)
    monkeypatch.setattr(session_journal, "_journal", None)
    # The once-per-install surface notice rides in the first `resolve_repo`
    # answer of an install. Under test that would be whichever test asked first,
    # so it is off unless a test turns it on (the flag lives in a leaf module so
    # this costs no server import).
    from jcodemunch_mcp import surface_offer

    monkeypatch.setitem(surface_offer.NOTICE_STATE, "checked", True)
    # Same for the policy refresh notice, which reads the CLAUDE.md files.
    from jcodemunch_mcp.cli import policy_refresh

    monkeypatch.setitem(policy_refresh.NOTICE_STATE, "checked", True)
    # Same for the one-time license notice, which rides on any tool's first answer.
    from jcodemunch_mcp import license_notice

    monkeypatch.setitem(license_notice.NOTICE_STATE, "checked", True)
    # Same for the work-license reminder's tool-answer copy (item 650).
    from jcodemunch_mcp import license_reminder

    monkeypatch.setitem(license_reminder.REMINDER_STATE, "checked", True)
    # The per-tool counters hold counts not yet on disk and write every 20
    # calls: carried across tests, a write would arrive in whichever test made
    # the twentieth call. A fresh state per test, as a fresh process has.
    from jcodemunch_mcp.storage import tool_counters

    monkeypatch.setattr(tool_counters, "_state", tool_counters._State())
    server = sys.modules.get("jcodemunch_mcp.server")
    if server is not None:
        monkeypatch.setattr(server, "_steer_state", {"hops": 0, "bundles": 0, "nudged": False, "repos": []})
    yield


@pytest.fixture(autouse=True)
def _clear_index_cache():
    """Clear the in-memory SQLite index cache before and after each test.

    Tests that modify the SQLite DB directly (e.g. changing index_version)
    can leave stale entries in the module-level cache.  SQLite WAL mode does
    not always update the main DB file mtime on write, so the cache key
    (owner, name, mtime_ns) may still match after a direct DB modification.
    Clearing before each test ensures no cross-test contamination; clearing
    after ensures no stale entries persist for the next test.
    """
    try:
        from jcodemunch_mcp.storage.sqlite_store import _cache_clear
        _cache_clear()
    except ImportError:
        pass
    yield
    try:
        from jcodemunch_mcp.storage.sqlite_store import _cache_clear
        _cache_clear()
    except ImportError:
        pass


@pytest.fixture(autouse=True)
def _reset_global_config():
    """Reset the global config state between tests.

    Tests that call main() or load_config() modify _GLOBAL_CONFIG and
    _PROJECT_CONFIGS at module level.  Without cleanup, subsequent tests
    see config values left by earlier tests (e.g. 'watch': true from the
    user's disk config bleeds into tests that expect the default).

    ⚠ The reset runs BEFORE the test as well as after (v1.108.258, #426).
    Teardown alone leaves exactly one hole: `_GLOBAL_CONFIG` is `{}` until the
    first test's teardown fires, and `config.get()` now lazily loads out of that
    state -- which would pull the DEVELOPER's real `~/.code-index/config.jsonc`
    into whichever test happened to read config first. Same family as #411,
    where a test broke on any box that had the key it was testing actually set.
    """
    _reset_config_state()
    yield
    _reset_config_state()
    _close_perf_dbs()


def _close_perf_dbs():
    """Drop any perf telemetry connection a test left open (v1.108.276, #442).

    ⚠ Those connections are now held for the PROCESS rather than closed after
    each write. Without this, a handle opened against one test's `tmp_path`
    survives into the next test, and on Windows an open handle also blocks
    removal of the directory holding it. Same isolation principle as the config
    reset above: process-lifetime state must not cross a test boundary.
    """
    try:
        from jcodemunch_mcp.storage import token_tracker
        token_tracker.close_perf_dbs()
    except ImportError:
        pass


def _reset_config_state():
    try:
        from jcodemunch_mcp import config as cfg
        from copy import deepcopy
        cfg._GLOBAL_CONFIG = deepcopy(cfg.DEFAULTS)
        cfg._CONFIG_LOADED = True  # DEFAULTS is a deliberate load, not an absence
        cfg._PROJECT_CONFIGS.clear()
        cfg._PROJECT_CONFIG_HASHES.clear()
        cfg._REPO_PATH_CACHE.clear()
        cfg._REPO_MISS_CACHE.clear()
    except ImportError:
        pass


# ---------------------------------------------------------------------------
# T12 — Correctness fixture library
# ---------------------------------------------------------------------------
# Small, medium, and graph-rich synthetic repos used by multiple test modules.
# Each fixture builds a deterministic synthetic codebase with ground-truth
# expected outputs documented inline.
# ---------------------------------------------------------------------------

@pytest.fixture
def small_index(tmp_path):
    """Small synthetic Python repo: 1 file, 3 symbols.

    Ground truth:
        symbols: MAX_RETRIES (constant), add (function), subtract (function)
        files:   ["utils.py"]
        kinds:   {"constant": 1, "function": 2}
    """
    from jcodemunch_mcp.tools.index_folder import index_folder

    src = tmp_path / "src"
    store = tmp_path / "store"
    src.mkdir()
    store.mkdir()
    (src / "utils.py").write_text(
        "MAX_RETRIES = 3\n\n"
        "def add(a, b):\n"
        "    return a + b\n\n"
        "def subtract(a, b):\n"
        "    return a - b\n"
    )
    r = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert r["success"] is True
    return {"repo": r["repo"], "store": str(store), "src": str(src)}


@pytest.fixture
def medium_index(tmp_path):
    """Medium synthetic Python repo: 3 files with cross-imports.

    Ground truth:
        files:   models.py, service.py, api.py
        classes: User, Product (models.py)
        functions: get_user, create_user (service.py), handle_request (api.py)
        imports: service.py imports from models; api.py imports from models + service
        most_imported: models.py (imported by 2 files)
    """
    from jcodemunch_mcp.tools.index_folder import index_folder

    src = tmp_path / "src"
    store = tmp_path / "store"
    src.mkdir()
    store.mkdir()
    (src / "models.py").write_text(
        "class User:\n"
        "    \"\"\"Represents a user.\"\"\"\n"
        "    pass\n\n"
        "class Product:\n"
        "    \"\"\"Represents a product.\"\"\"\n"
        "    pass\n"
    )
    (src / "service.py").write_text(
        "from models import User\n\n"
        "def get_user(user_id):\n"
        "    return User()\n\n"
        "def create_user(name):\n"
        "    return User()\n"
    )
    (src / "api.py").write_text(
        "from models import User, Product\n"
        "from service import get_user\n\n"
        "def handle_request(req):\n"
        "    return get_user(req)\n"
    )
    r = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert r["success"] is True
    return {"repo": r["repo"], "store": str(store), "src": str(src)}


@pytest.fixture
def hierarchy_index(tmp_path):
    """Python class hierarchy: Animal -> Mammal -> Dog, Cat.

    Ground truth:
        Animal:  0 ancestors, 1 descendant (Mammal) [via Mammal, transitively Dog+Cat]
        Mammal:  1 ancestor (Animal), 2 direct descendants (Dog, Cat)
        Dog:     2 ancestors (Mammal, Animal), 0 descendants
        Cat:     2 ancestors (Mammal, Animal), 0 descendants
    """
    from jcodemunch_mcp.tools.index_folder import index_folder

    src = tmp_path / "src"
    store = tmp_path / "store"
    src.mkdir()
    store.mkdir()
    (src / "animals.py").write_text(
        "class Animal:\n"
        "    \"\"\"Base animal class.\"\"\"\n"
        "    pass\n\n"
        "class Mammal(Animal):\n"
        "    \"\"\"A warm-blooded animal.\"\"\"\n"
        "    pass\n\n"
        "class Dog(Mammal):\n"
        "    \"\"\"A domestic dog.\"\"\"\n"
        "    pass\n\n"
        "class Cat(Mammal):\n"
        "    \"\"\"A domestic cat.\"\"\"\n"
        "    pass\n"
    )
    r = index_folder(str(src), use_ai_summaries=False, storage_path=str(store))
    assert r["success"] is True
    return {"repo": r["repo"], "store": str(store), "src": str(src)}


@pytest.fixture(autouse=True)
def _isolate_claude_home(request, monkeypatch, tmp_path_factory):
    """Redirect every home-derived path `cli.init` writes to a per-test dir,
    and fail the test that changes the developer's real Claude Code files.

    W-34 (docs/workflows/FINDINGS.md): five `run_init(yes=True, no_backup=True)`
    tests in `tests/test_init.py` left `_settings_json_path` unredirected, so
    the full tier ran `install_enforcement_hooks` against the REAL
    `~/.claude/settings.json` and `_converge_rule` rewrote every jcm hook
    command to whatever `shutil.which` found -- in a git worktree, that
    worktree's `.venv`, deleted minutes later; the next Claude Code session
    start failed on every product hook. Practice 8's `load_config()` guard
    (#437) is written against that name and never saw this path.

    Two halves, deliberately: the redirect fixes the helpers that exist today;
    the tripwire catches the writer that reaches the real file some other way
    (a new helper, a `Path.home()` inlined at a call site). A test that patches
    one of these helpers itself still wins -- monkeypatch is last-set. The
    per-test directory is created LAZILY, inside the redirected helpers, so
    the ~9,300 tests that never call `run_init` pay nothing.
    `install_agents_md` writes `Path.cwd()/AGENTS.md` and is NOT redirected:
    the repo root's tracked AGENTS.md is watched instead.
    """
    from jcodemunch_mcp.cli import init as _init

    base = tmp_path_factory.getbasetemp() / "claude_home" / request.node.name[:60].replace("/", "_")

    def _under(*parts: str):
        base.mkdir(parents=True, exist_ok=True)
        return base.joinpath(*parts)

    monkeypatch.setattr(_init, "_settings_json_path", lambda: _under(".claude", "settings.json"))
    monkeypatch.setattr(_init, "_claude_md_path", lambda scope: _under(".claude", "CLAUDE.md"))
    monkeypatch.setattr(_init, "_cursor_rules_path", lambda: _under(".cursor", "rules", "jcodemunch.mdc"))
    monkeypatch.setattr(_init, "_windsurf_rules_path", lambda: _under(".windsurfrules"))

    # Same resolution as `_settings_json_path`: USERPROFILE on Windows only.
    if sys.platform == "win32":
        real_home = Path(os.environ.get("USERPROFILE", str(Path.home())))
    else:
        real_home = Path.home()
    watched = [
        real_home / ".claude" / "settings.json",
        real_home / ".claude" / "CLAUDE.md",
        Path(__file__).resolve().parents[1] / "AGENTS.md",
    ]

    def _stamp(p: Path):
        try:
            st = p.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    before = [_stamp(p) for p in watched]
    yield
    after = [_stamp(p) for p in watched]
    changed = [str(p) for p, a, b in zip(watched, before, after) if a != b]
    assert not changed, (
        f"{request.node.nodeid} changed the developer's real Claude Code file(s) "
        f"{changed} (W-34; Practice 8). Redirect the path helper in cli.init or "
        f"point HOME/USERPROFILE at a directory the test owns."
    )
