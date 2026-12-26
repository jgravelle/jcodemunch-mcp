"""SQLite WAL storage backend for code indexes.

Replaces monolithic JSON files with per-repo SQLite databases.
WAL mode enables concurrent readers + single writer with delta writes.
"""

import itertools
import json
import logging
import os
import platform
import shutil
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, Optional, cast

from ..parser.imports import written_imports
from ..parser.symbols import Symbol
from ..path_map import parse_path_map, remap
from ..path_names import any_row_leaves, leaves_its_folder
from .embedding_store import META_KEY_PREFIX as _EMBED_META_PREFIX
from .generation import empty_index, newer_format, newer_format_message, refuse_newer_format
from .volume_presence import is_network_path, volume_present

# Cache of base_path strings that have already had mkdir called — avoids
# a redundant CreateDirectoryW syscall on every tool call.
_VERIFIED_PATHS: set[str] = set()

if TYPE_CHECKING:
    from .index_store import CodeIndex

logger = logging.getLogger(__name__)

from .file_sizes import ContentSizes, carry_fallback, sizes_from_content  # noqa: E402

# `context_metadata` key naming the context providers a time budget cut on the
# last full pass (L-190). Written by `tools/index_folder.py`; a delta save keeps
# it (see `_incremental_save_locked`), and only a full save can end it.
PROVIDERS_CUT_KEY = "providers_cut"

# The `context_metadata` keys only a full `index_folder` pass computes. A delta
# save carries each one the caller does not send (L-190, L-442); every other key
# is provider output and is replaced. A key a full pass adds goes here.
FULL_PASS_METADATA_KEYS = (PROVIDERS_CUT_KEY, "framework_profile", "lsp_edges", "dispatch_edges")

# Repos whose JSON index already failed migration schema validation this
# process. A stale/corrupt JSON index (e.g. a starter pack's `.pack/<id>`)
# never becomes loadable, so every load_index / eager-migrate path retries the
# migration and re-warns — once per indexed repo enumerated, which spams hard
# under `watch-all`. Warn once per (owner, name) instead.
_MIGRATION_SCHEMA_WARNED: set = set()

# SQL to create tables and indexes
_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS symbols (
    id                TEXT PRIMARY KEY,
    file              TEXT NOT NULL,
    name              TEXT NOT NULL,
    kind              TEXT,
    signature         TEXT,
    summary           TEXT,
    docstring         TEXT,
    line              INTEGER,
    end_line          INTEGER,
    byte_offset       INTEGER,
    byte_length       INTEGER,
    parent            TEXT,
    qualified_name    TEXT,
    language          TEXT,
    decorators        TEXT,
    keywords          TEXT,
    content_hash      TEXT,
    ecosystem_context TEXT,
    data              TEXT,
    cyclomatic        INTEGER,
    max_nesting       INTEGER,
    param_count       INTEGER
);

CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_kind ON symbols(kind);

CREATE TABLE IF NOT EXISTS files (
    path       TEXT PRIMARY KEY,
    hash       TEXT,
    mtime_ns   INTEGER,
    language   TEXT,
    summary    TEXT,
    blob_sha   TEXT,
    imports    TEXT,
    size_bytes INTEGER
);

CREATE TABLE IF NOT EXISTS branch_deltas (
    branch    TEXT NOT NULL,
    file      TEXT NOT NULL,
    action    TEXT NOT NULL,
    symbol_data TEXT,
    file_hash TEXT,
    file_mtime_ns INTEGER,
    file_language TEXT,
    file_summary TEXT,
    file_imports TEXT,
    file_size_bytes INTEGER,
    PRIMARY KEY (branch, file)
);

CREATE TABLE IF NOT EXISTS branch_meta (
    branch     TEXT PRIMARY KEY,
    git_head   TEXT,
    indexed_at TEXT,
    base_head  TEXT
);

CREATE TABLE IF NOT EXISTS runtime_calls (
    symbol_id   TEXT NOT NULL,
    source      TEXT NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    p50_ms      REAL,
    p95_ms      REAL,
    first_seen  TEXT,
    last_seen   TEXT,
    content_hash TEXT,
    git_head    TEXT,
    ingest_id   TEXT,
    PRIMARY KEY (symbol_id, source)
);

CREATE INDEX IF NOT EXISTS idx_runtime_calls_last_seen ON runtime_calls(last_seen);

CREATE TABLE IF NOT EXISTS runtime_edges (
    caller_id   TEXT NOT NULL,
    callee_id   TEXT NOT NULL,
    source      TEXT NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    first_seen  TEXT,
    last_seen   TEXT,
    PRIMARY KEY (caller_id, callee_id, source)
);

CREATE INDEX IF NOT EXISTS idx_runtime_edges_callee ON runtime_edges(callee_id);

CREATE TABLE IF NOT EXISTS runtime_imports (
    import_id   TEXT NOT NULL,
    source      TEXT NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    first_seen  TEXT,
    last_seen   TEXT,
    PRIMARY KEY (import_id, source)
);

CREATE TABLE IF NOT EXISTS runtime_unmapped (
    file_path     TEXT,
    line_no       INTEGER,
    function_name TEXT,
    source        TEXT NOT NULL,
    count         INTEGER NOT NULL DEFAULT 0,
    last_seen     TEXT,
    PRIMARY KEY (file_path, line_no, function_name, source)
);

CREATE TABLE IF NOT EXISTS runtime_redaction_log (
    source           TEXT NOT NULL,
    pattern          TEXT NOT NULL,
    redaction_count  INTEGER NOT NULL DEFAULT 0,
    last_redacted    TEXT,
    PRIMARY KEY (source, pattern)
);

CREATE TABLE IF NOT EXISTS runtime_columns (
    model_name   TEXT NOT NULL,
    column_name  TEXT NOT NULL,
    source       TEXT NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0,
    first_seen   TEXT,
    last_seen    TEXT,
    PRIMARY KEY (model_name, column_name, source)
);

CREATE INDEX IF NOT EXISTS idx_runtime_columns_model ON runtime_columns(model_name);
CREATE INDEX IF NOT EXISTS idx_runtime_columns_last_seen ON runtime_columns(last_seen);

CREATE TABLE IF NOT EXISTS runtime_stack_events (
    symbol_id   TEXT NOT NULL,
    source      TEXT NOT NULL,
    severity    TEXT NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    first_seen  TEXT,
    last_seen   TEXT,
    PRIMARY KEY (symbol_id, source, severity)
);

CREATE INDEX IF NOT EXISTS idx_runtime_stack_events_severity ON runtime_stack_events(severity, last_seen);
CREATE INDEX IF NOT EXISTS idx_runtime_stack_events_symbol ON runtime_stack_events(symbol_id);

-- Compiler / linter diagnostics mapped to symbols (docs/prd-compiler-diagnostics.md).
-- A SNAPSHOT, not a runtime_* accumulator: an ingest REPLACES every row for the
-- same tool, because a fixed error must disappear. Created here for new DBs and
-- by runtime/diagnostics_ingest.ensure_diagnostics_table() for older ones; no
-- INDEX_VERSION bump, so no existing index is invalidated.
CREATE TABLE IF NOT EXISTS diagnostics (
    symbol_id      TEXT NOT NULL,
    tool           TEXT NOT NULL,
    severity       TEXT NOT NULL,
    code           TEXT NOT NULL DEFAULT '',
    count          INTEGER NOT NULL DEFAULT 0,
    sample_message TEXT,
    git_head       TEXT,
    ingested_at    TEXT,
    PRIMARY KEY (symbol_id, tool, severity, code)
);
CREATE INDEX IF NOT EXISTS idx_diagnostics_tool ON diagnostics(tool);
CREATE INDEX IF NOT EXISTS idx_diagnostics_severity ON diagnostics(severity);

CREATE TABLE IF NOT EXISTS scip_edges (
    from_symbol_id TEXT NOT NULL,
    to_symbol_id   TEXT NOT NULL,
    kind           TEXT NOT NULL,
    count          INTEGER NOT NULL DEFAULT 0,
    first_seen     TEXT,
    last_seen      TEXT,
    PRIMARY KEY (from_symbol_id, to_symbol_id, kind)
);

CREATE INDEX IF NOT EXISTS idx_scip_edges_to ON scip_edges(to_symbol_id);

CREATE TABLE IF NOT EXISTS scip_unmapped (
    file_path    TEXT,
    line_no      INTEGER,
    scip_symbol  TEXT,
    reason       TEXT NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0,
    last_seen    TEXT,
    PRIMARY KEY (file_path, line_no, scip_symbol, reason)
);

CREATE TABLE IF NOT EXISTS scip_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS token_counts (
    hash   TEXT PRIMARY KEY,
    cl100k INTEGER NOT NULL
);
"""

# Pragmas set on every connection open
_PRAGMAS = [
    "PRAGMA synchronous = NORMAL",
    "PRAGMA wal_autocheckpoint = 1000",
    # A long-lived reader (watcher, long agent session) can starve autocheckpoint
    # and grow the WAL unbounded; this bounds it so a successful checkpoint
    # reclaims the file back to 64 MB.
    "PRAGMA journal_size_limit = 67108864",
    "PRAGMA cache_size = -8000",
    "PRAGMA busy_timeout = 5000",
    "PRAGMA mmap_size = 268435456",   # 256 MB memory-mapped I/O
    "PRAGMA temp_store = MEMORY",
]

# Pragmas set only once per database file (persistent after first set)
_INIT_PRAGMAS = [
    "PRAGMA journal_mode = WAL",
]

# What a SQLite file in the storage directory IS, decided by what is in it
# (LEDGER L-144). ⚠⚠ Never by its name: the name denylist this replaces
# (`telemetry.db`, `org_savings.db`) had a one-name copy in `token_tracker`
# that omitted the second, and it said nothing about the parse cache, a
# half-built index, or the next store someone adds. Every listing reader
# (`list_repos` here and in `IndexStore`, `list_source_roots`, `diagnose`,
# `token_tracker._runtime_signal_summary`) asks this one rule.
INDEX_DB_INDEX = "index"          # `meta` carries a `repo`: a finished index
INDEX_DB_DAMAGED = "damaged"      # index tables with rows, `meta` lost its rows
INDEX_DB_NOT_INDEX = "not_index"  # anything else, including a half-built index


def _classify_index_conn(conn: sqlite3.Connection) -> str:
    """Classify an open connection's database; see ``classify_index_db``."""
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "meta" in tables:
        row = conn.execute("SELECT value FROM meta WHERE key = 'repo'").fetchone()
        if row is not None and row[0]:
            return INDEX_DB_INDEX
    # ⚠ No `repo` row is three things: an index whose meta was lost (its rows,
    # its table, or another index table with it; kept visible so it can be
    # re-indexed, the sqlite_missing_meta / sqlite_corrupt contract), an index
    # still being written for the first time, and a foreign store an earlier
    # release's `_connect` filled with EMPTY index tables plus two meta rows
    # (this box's telemetry.db and org_savings.db). Only the first holds
    # anything worth listing, and rows are the tell. ⚠ `files` alone is too
    # generic a name to vouch for an index, so it counts only beside
    # `symbols`; `symbols` holding rows counts alone.
    if "symbols" in tables:
        for table in ("symbols", "files"):
            if table in tables and conn.execute(
                f"SELECT 1 FROM {table} LIMIT 1"
            ).fetchone():
                return INDEX_DB_DAMAGED
    return INDEX_DB_NOT_INDEX


def classify_index_db(db_path: Path) -> str:
    """Whether ``db_path`` is a code index, read-only and by content.

    Returns ``INDEX_DB_INDEX``, ``INDEX_DB_DAMAGED`` or ``INDEX_DB_NOT_INDEX``.
    Raises ``sqlite3.DatabaseError`` when the file cannot be read as SQLite;
    each caller decides what an unreadable file means to it.
    """
    from .generation import connect_readonly

    conn = connect_readonly(db_path)
    try:
        return _classify_index_conn(conn)
    finally:
        conn.close()


def _create_schema(conn: sqlite3.Connection) -> None:
    """Run ``_SCHEMA_SQL`` as ONE transaction (LEDGER L-144).

    ⚠ In autocommit each statement committed on its own, so a second
    connection opened during a first index saw `meta` with no other table
    and `_connect` ran every migration against it (L-143's
    `no such table: files`). IMMEDIATE takes the write lock up front, so a
    second creator waits on `busy_timeout` and then finds every
    `IF NOT EXISTS` satisfied; a DEFERRED transaction could instead fail
    with a stale snapshot, which the busy handler does not retry.
    """
    try:
        conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_SQL + "\nCOMMIT;")
    except sqlite3.Error:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

# Directory name the starter-pack builder clones into on its CI machine
# (`build_pack.py`: tempfile.gettempdir() / "jcm-pack-clones" / <owner>-<repo>).
# That absolute path is baked into every shipped pack index's meta and exists
# on no user's machine, so `cleanup_orphan_indexes` classified each pack as an
# orphaned local repo and deleted it on the next server start (#419,
# @MotoMato85). Recognising it here is what lets a pack index be told apart
# from a genuinely vanished local clone.
_PACK_CLONE_DIR = "jcm-pack-clones"


def is_pack_clone_path(source_root: str) -> bool:
    """True if `source_root` points into the pack builder's clone directory.

    Matched on a PATH COMPONENT, not a substring: a user directory merely
    named e.g. `my-jcm-pack-clones-backup` must not be mistaken for one, and
    a component match is also what makes this correct for the Windows case
    where the POSIX `/tmp/...` value resolves against the current drive.
    """
    if not source_root:
        return False
    try:
        parts = PurePosixPath(source_root.replace("\\", "/")).parts
    except Exception:
        return False
    return _PACK_CLONE_DIR in parts

# Keys stored in the meta table
_META_KEYS = [
    "repo", "owner", "name", "indexed_at", "index_version",
    "git_head", "source_root", "git_root", "source_roots", "display_name",
    "languages", "context_metadata",
]

# Lazily initialised to avoid circular import with index_store.
# None = not yet loaded; any accidental read before _ensure_index_store_deps()
# fires raises TypeError("'>' not supported between 'NoneType' and 'int'").
_INDEX_VERSION: Optional[int] = None
_PARSER_GENERATION: Optional[int] = None


def _racket_config_digest_for(source_root: str, languages: Optional[dict]) -> Optional[str]:
    """The Racket config fingerprint to stamp on a freshly built index.

    Every LOCAL index is stamped -- `""` for an unconfigured project -- so
    that an absent key means exactly one thing: the index predates the stamp.
    A remote index has no source root, no project config, and no stamp.
    """
    if not source_root:
        return None
    try:
        from .. import config as _config
        return _config.racket_config_digest(source_root)
    except Exception:
        logger.debug("racket config digest unavailable", exc_info=True)
        return ""
def _racket_reader_generation_for(source_root: str, languages: Optional[dict]) -> Optional[int]:
    """The reader generation to stamp beside the config digest: same rule,
    every LOCAL index, so an absent key means parsed-by-tree-sitter."""
    if not source_root:
        return None
    from ..parser.racket_reader import READER_GENERATION
    return READER_GENERATION


_file_hash: Callable[[str], str] = lambda x: ""


def _ensure_index_store_deps() -> None:
    global _INDEX_VERSION, _PARSER_GENERATION, _file_hash
    if _INDEX_VERSION is None:
        from .index_store import INDEX_VERSION, PARSER_GENERATION, _file_hash as _fh
        _INDEX_VERSION = INDEX_VERSION
        _PARSER_GENERATION = PARSER_GENERATION
        _file_hash = _fh


def decode_imports(raw_by_path: dict, index_version: int) -> Optional[dict]:
    """The ``imports`` field from each file row's raw JSON, as every load builds it.

    A row that does not decode is skipped with a warning. An index with no
    imports reads ``{}``, or None for a v3 index, which had no imports field.
    """
    imports: dict = {}
    for p, raw in raw_by_path.items():
        try:
            parsed = json.loads(raw)
            if parsed:
                imports[p] = parsed
        except (json.JSONDecodeError, ValueError):
            logger.warning("Corrupted imports JSON for file %s, skipping", p)
    if not imports:
        return None if index_version < 4 else {}
    return imports


def _languages_of(meta: dict) -> dict:
    """The meta row's languages, {} when absent or unreadable."""
    try:
        value = json.loads(meta.get("languages", "{}") or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _safe_json_load_list(raw: str) -> list[str]:
    """Decode a JSON-encoded list[str] from meta, returning [] on any error.

    Old indexes (v12 and earlier) wrote no `source_roots` row, so the meta
    read returns the default "[]" we hand it. New indexes write a real
    JSON array. Anything malformed (truncated/corrupted) degrades to []
    rather than crashing the load path.
    """
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str)]


# ── In-memory CodeIndex cache ──────────────────────────────────────
# Mirrors the old @functools.lru_cache(maxsize=16) on JSON load.
# Module-level because every tool creates a new IndexStore() per call.
# Thread-safe: watcher runs incremental_save from a background thread.

class _CacheEntry(NamedTuple):
    mtime_ns: int
    code_index: "CodeIndex"
    last_used: float
    # The meta rows read in the load that built `code_index`, or None when the
    # entry came from anywhere else (a save, a patch). Only an entry carrying
    # them can follow a write that changed no symbol (`_revalidate_cached`).
    meta: Optional[dict] = None


_index_cache: OrderedDict[tuple[str, str, str], _CacheEntry] = OrderedDict()
_cache_lock = threading.Lock()
_CACHE_MAX_SIZE = 32

# Idle eviction, OPT-IN and DISABLED by default (jcm#375 follow-up).
#
# A hydrated CodeIndex is large and, until now, was released only under LRU
# pressure. Two independent reports are the same fact: a 665k-symbol index put a
# worker at ~16 GiB (#370), and 20 abandoned stdio servers on one box held ~17 GB
# between them, because the client that spawned them never reaped them at session
# end. We cannot reap another program's children, but we can stop an idle process
# from sitting on indexes nobody is asking for.
#
# ⚠ This MUST NOT default on. Cold hydration of that 665k-symbol index was
# measured at 7.5 to 11.4 minutes (#370). A TTL that evicts during a quiet spell
# hands the next query that bill. Defaulting it on would fix the leaking box by
# breaking the large-index one. Operators whose client leaks servers opt in;
# everyone else is byte-identical to before.
_CACHE_TTL_ENV = "JCODEMUNCH_INDEX_CACHE_TTL"


def _cache_ttl_seconds() -> float:
    """Idle TTL in seconds. 0 or unparseable means disabled (the default)."""
    raw = os.environ.get(_CACHE_TTL_ENV, "")
    if not raw:
        return 0.0
    try:
        ttl = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return ttl if ttl > 0 else 0.0


def _evict_idle_locked(ttl: float, now: float) -> int:
    """Drop entries untouched for longer than ttl. Caller holds _cache_lock.

    Run on every cache access AND by the idle timer below. ⚠ #1626
    (@mmashwani): this used to run on access only, on the reasoning that "a
    leaked process makes no calls, so it needs no timer to stay small". That
    holds for a process that never loaded an index and fails for the one that
    matters: a leaked stdio server served its session first, so its index is
    already hydrated, and since nothing calls it again, an access-only sweep
    never runs and the TTL released nothing.
    """
    if ttl <= 0:
        return 0
    stale = [k for k, e in _index_cache.items() if (now - e.last_used) > ttl]
    for key in stale:
        _index_cache.pop(key, None)
    return len(stale)


# The idle timer (#1626). At most ONE per process, and none at all unless the
# TTL is positive, so a default install starts no thread. It is set for the
# earliest expiry in the cache; when it fires it evicts what is stale and sets
# itself for the next expiry, and it stops once the cache is empty. A hit only
# moves an expiry LATER, so the timer already set fires early, finds nothing
# stale and re-arms. Guarded by _cache_lock.
_IDLE_TIMER_NAME = "jcodemunch-index-cache-ttl"
_idle_timer: Optional[threading.Timer] = None
_idle_timer_due = 0.0
_idle_timer_start_failed = False
# ⚠ L-376: no single wait is longer than this. On Windows a `threading.Timer`
# wait past about 49.7 days raises OverflowError inside the timer thread, the
# thread dies, and a large TTL (or `inf`) never releases the index. A wait cut
# short by the cap fires before the expiry, evicts nothing and arms again.
_IDLE_TIMER_MAX_WAIT = 86400.0


def _arm_idle_timer_locked(ttl: float, now: float) -> None:
    """Set the idle timer for the earliest expiry, or stop it. Caller holds _cache_lock."""
    global _idle_timer, _idle_timer_due, _idle_timer_start_failed
    if ttl <= 0 or not _index_cache:
        if _idle_timer is not None:
            _idle_timer.cancel()
            _idle_timer = None
        return
    due = min(e.last_used for e in _index_cache.values()) + ttl
    if _idle_timer is not None and _idle_timer.is_alive() and _idle_timer_due <= due:
        return
    if _idle_timer is not None:
        _idle_timer.cancel()
    wait = min(max(0.0, due - now), _IDLE_TIMER_MAX_WAIT)
    timer = threading.Timer(wait + 0.01, _idle_timer_fired)
    timer.daemon = True
    timer.name = _IDLE_TIMER_NAME
    try:
        timer.start()
    except RuntimeError:
        # No thread can be started (exhausted, or the interpreter is shutting
        # down). The release is an opt-in saving; it must never fail the load or
        # save that cached the index (review round 1).
        _idle_timer, _idle_timer_due = None, 0.0
        # Every later hit retries; the traceback is logged once per process.
        logger.warning(
            "could not start the idle index-cache timer", exc_info=not _idle_timer_start_failed
        )
        _idle_timer_start_failed = True
        return
    _idle_timer, _idle_timer_due = timer, due


def _idle_timer_fired() -> None:
    global _idle_timer
    with _cache_lock:
        if _idle_timer is threading.current_thread():
            _idle_timer = None
        now = time.monotonic()
        ttl = _cache_ttl_seconds()
        _evict_idle_locked(ttl, now)
        _arm_idle_timer_locked(ttl, now)


def _cache_get(owner: str, name: str, mtime_ns: int, branch: str = "") -> Optional["CodeIndex"]:
    """Return cached CodeIndex if fresh, else None."""
    key = (owner, name, branch)
    now = time.monotonic()
    with _cache_lock:
        _evict_idle_locked(_cache_ttl_seconds(), now)
        entry = _index_cache.get(key)
        if entry is not None and entry.mtime_ns == mtime_ns:
            _index_cache.move_to_end(key)  # LRU touch
            # Refresh idle timestamp so an actively used index is never evicted.
            _index_cache[key] = entry._replace(last_used=now)
            # A TTL turned on after the index was cached still gets its timer.
            _arm_idle_timer_locked(_cache_ttl_seconds(), now)
            return entry.code_index
    return None


def _cache_put(
    owner: str, name: str, mtime_ns: int, code_index: "CodeIndex", branch: str = "",
    meta: Optional[dict] = None,
) -> None:
    """Store a CodeIndex in the cache, evicting LRU if full."""
    key = (owner, name, branch)
    now = time.monotonic()
    with _cache_lock:
        ttl = _cache_ttl_seconds()
        _evict_idle_locked(ttl, now)
        _index_cache[key] = _CacheEntry(mtime_ns, code_index, now, meta)
        _index_cache.move_to_end(key)
        while len(_index_cache) > _CACHE_MAX_SIZE:
            _index_cache.popitem(last=False)
        _arm_idle_timer_locked(ttl, now)


# ── Content generation (BACKLOG row 3, fix 1) ──────────────────────
# The cache stamp is the mtime of the .db and its -wal, and many writers move
# it without touching a symbol: the embedding store, every runtime ingest, the
# SCIP import, the BM25 statistics write-back. Each one used to cost every
# other process holding the index a full reload. Every transaction that writes
# the `symbols` or `files` table also writes a fresh token under this meta key
# (`tests/test_content_generation.py` fails on a writer that does not; a
# schema migration is exempt, because it rewrites `index_version`). A
# reader whose stamp moved reads the meta table, and keeps its copy only when
# every meta row is exactly what its load read, the token included. Anything
# else reloads: a different token, a changed meta row, a token absent on
# either side (an index written before this key, or by an older release).
_CONTENT_GENERATION_KEY = "content_generation"


def _content_generation(conn: sqlite3.Connection) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (_CONTENT_GENERATION_KEY,)).fetchone()
    return row[0] if row is not None else None


def _bump_content_generation(conn: sqlite3.Connection) -> None:
    """Write a new content generation inside the caller's open transaction.

    A random token, not a counter: two writers never need to read the old
    value, and no later write can bring back a value a reader holds.
    """
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (_CONTENT_GENERATION_KEY, uuid.uuid4().hex),
    )


def _revalidate_cached(owner: str, name: str, branch: str, db_path: Path):
    """The cached index if a write since its load changed nothing it holds.

    Returns ``(index, mtime_ns)`` with the entry moved to the .db's current
    stamp, or None (reload). Only a base view (``branch == ""``) qualifies: a
    branch view also depends on its delta rows, which carry no generation.
    The stamp is sampled before and after the meta read and must not move
    between them, so a write that lands during the read is never hidden.
    """
    if branch:
        return None
    key = (owner, name, branch)
    with _cache_lock:
        entry = _index_cache.get(key)
    if entry is None or not entry.meta or _CONTENT_GENERATION_KEY not in entry.meta:
        return None
    from .generation import connect_readonly

    try:
        before = _db_mtime_ns(db_path)
        ro = connect_readonly(db_path)
        try:
            meta = {k: v for k, v in ro.execute("SELECT key, value FROM meta").fetchall()}
        finally:
            ro.close()
        if _db_mtime_ns(db_path) != before:
            return None
    except Exception:
        logger.debug("Content-generation check failed; reloading", exc_info=True)
        return None
    if meta != entry.meta:
        return None
    with _cache_lock:
        current = _index_cache.get(key)
        if current is None or current.code_index is not entry.code_index:
            return None
        _index_cache[key] = current._replace(mtime_ns=before, last_used=time.monotonic())
        _index_cache.move_to_end(key)
    return entry.code_index, before


# Single-flight guards for cold index hydration (#370): concurrent cold
# callers against the same repo must not each independently read the full
# symbol table and build a CodeIndex — one hydrates, the rest wait and take
# the cached object. Keys mirror _index_cache; entries are tiny (one Lock
# per repo ever loaded in this process), so no eviction is needed.
_load_locks: dict[tuple[str, str, str], threading.Lock] = {}
_load_locks_guard = threading.Lock()


def _load_lock_for(key: tuple[str, str, str]) -> threading.Lock:
    with _load_locks_guard:
        lock = _load_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _load_locks[key] = lock
        return lock


# What a symbol's BM25 token bag is built from (`retrieval.scoring._sym_tokens`),
# plus content_hash. A summary can change while the source does not, so the
# carry compares the inputs themselves, not the hash alone.
_TOKEN_INPUTS = ("name", "keywords", "signature", "summary", "docstring", "content_hash")
_BM25_SYMBOL_KEYS = ("_tokens", "_tf", "_dl")


def _carry_bm25_tokens(old_index, new_index) -> int:
    """Copy BM25 token bags from ``old_index`` to the matching symbols of ``new_index``.

    A symbol matches when its id is the same and every token input is equal,
    with a content_hash present on both. Returns how many were carried. Used by
    every path that builds a fresh index from rows while an older copy is in
    hand (a reload after another process's write, and a save that follows one),
    so only what changed is re-tokenized.
    """
    old_by_id = {}
    for sym in getattr(old_index, "symbols", None) or []:
        if sym.get("_tokens") is not None and sym.get("content_hash"):
            old_by_id[sym.get("id")] = sym
    if not old_by_id:
        return 0
    carried = 0
    for sym in new_index.symbols:
        old = old_by_id.get(sym.get("id"))
        if old is None or not sym.get("content_hash"):
            continue
        if any(old.get(k) != sym.get(k) for k in _TOKEN_INPUTS):
            continue
        for k in _BM25_SYMBOL_KEYS:
            if k in old:
                sym[k] = old[k]
        carried += 1
    return carried


def _cache_evict(owner: str, name: str) -> None:
    """Remove a specific repo from cache (all branches)."""
    with _cache_lock:
        keys_to_remove = [k for k in _index_cache if k[0] == owner and k[1] == name]
        for k in keys_to_remove:
            _index_cache.pop(k, None)
        # An emptied cache keeps no timer (#1626).
        _arm_idle_timer_locked(_cache_ttl_seconds(), time.monotonic())


def _stamp_load_provenance(index, db_path: Path, mtime_ns: int):
    """Record which .db an index came from and its mtime at load time.

    Lets a retrieval verdict detect that the index was rewritten UNDERNEATH a
    scan (`retrieval.verdict.index_changed_since_load`). This is deliberately
    a filesystem signal rather than `reindex_state`: that module is in-memory
    and per-process, so a server answering a search cannot see a reindex run by
    a separate `watch-all` service — the common deployment. The .db/.db-wal
    mtime is visible across processes.
    """
    try:
        index._db_path = str(db_path)
        index._loaded_mtime_ns = int(mtime_ns)
    except Exception:  # pragma: no cover - defensive; never break a load
        logger.debug("Could not stamp load provenance", exc_info=True)
    return index


def store_bm25_stats_for_loaded_index(index, blob: bytes) -> bool:
    """Write a search's BM25 statistics into the .db the index came from.

    Runs from ``bm25_stats.flush_pending``. See ``_write_back_to_loaded_index``.
    """
    from . import bm25_stats

    return _write_back_to_loaded_index(
        index, lambda conn: bm25_stats.write_in_txn(conn, blob), "BM25 statistics"
    )


def store_token_counts_for_loaded_index(index, rows) -> bool:
    """Write per-file token counts a call queued into the .db the index came from.

    Runs from ``token_counts.flush_pending``. See ``_write_back_to_loaded_index``.
    """
    from . import token_counts

    return _write_back_to_loaded_index(
        index, lambda conn: token_counts.write_in_txn(conn, rows), "token counts"
    )


def _write_back_target(index):
    """``(db_path, owner, name, loaded_mtime_ns)`` if a write-back to the .db this
    index came from could still be stored, else None.

    THE rule for whether a write-back may be stored (L-346): a base index (not
    a branch view) that knows its .db, its stamp at load, and its repository,
    with the .db still at that stamp. The store applies it again under the lock
    and inside the write transaction; a flush applies it first, so it does not
    compute what the store would then refuse.
    """
    from .generation import describe

    gen = describe(index)
    if not gen.db_path or gen.loaded_mtime_ns is None or getattr(index, "branch", ""):
        return None
    owner, name = getattr(index, "owner", ""), getattr(index, "name", "")
    if not owner or not name:
        return None
    # `describe` already read the .db's current stamp; None means it could not
    # (logged there), which is never "unchanged".
    if gen.db_mtime_ns is None or gen.db_mtime_ns != gen.loaded_mtime_ns:
        return None
    return Path(gen.db_path), owner, name, gen.loaded_mtime_ns


def loaded_index_can_take_a_write_back(index) -> bool:
    """Whether a write-back for this index would pass the store's checks now.

    Costs what `generation.describe` costs (the stat of the .db and its
    -wal). A flush calls it before computing a digest, encoding a
    blob or counting tokens, because the store refuses a write-back to a .db
    that moved since the index was loaded, and that work was then thrown away
    (L-346). The store still checks again under its lock. Never raises.
    """
    try:
        return _write_back_target(index) is not None
    except Exception:
        logger.debug("write-back pre-check failed", exc_info=True)
        return False


def _write_back_to_loaded_index(index, write, what: str) -> bool:
    """Run ``write(conn)`` in a transaction on the .db the index came from.

    Takes the ``indexwrite`` lock
    without waiting, so it never queues behind a writer, and writes only if
    the .db is still exactly as it was loaded, checked again inside the write
    transaction. The file is opened ``mode=rw``, so a deleted index is never
    re-created. The write moves the .db's mtime; ``_restamp_after_bm25_write``
    decides whether the warm index may follow it. Returns whether the row was
    stored. Never raises.
    """
    from . import process_locks

    try:
        target = _write_back_target(index)
        if target is None:
            return False
        db_path, owner, name, loaded_mtime_ns = target
        with process_locks.held("indexwrite", f"{owner}/{name}", str(db_path.parent)) as got:
            if not got:
                return False
            if _db_mtime_ns(db_path) != loaded_mtime_ns:
                return False
            conn = sqlite3.connect(
                db_path.resolve().as_uri() + "?mode=rw", uri=True,
                isolation_level=None, timeout=1.0,
            )
            try:
                conn.execute("BEGIN IMMEDIATE")
                # The meta writers in `_UNLOCKED_META_KEYS` skip `indexwrite`; one could have
                # committed since the check above.
                if _db_mtime_ns(db_path) != loaded_mtime_ns:
                    conn.execute("ROLLBACK")
                    return False
                write(conn)
                # `data_version` changes only when ANOTHER connection commits.
                # The `_UNLOCKED_META_KEYS` writers, `embed_repo` and the runtime ingests skip
                # `indexwrite`, so one can commit between our COMMIT and the
                # stat below; reading it on both sides of that stat says
                # whether the move we record is ours alone.
                dv_before = conn.execute("PRAGMA data_version").fetchone()[0]
                conn.execute("COMMIT")
                _after_write_back_commit(db_path)
                # Fold the WAL in now, so closing the connection does not move
                # the mtime again after the stat (busy readers leave it, and
                # the move then reads as a rewrite: slower, never wrong).
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                own_mtime_ns = _db_mtime_ns(db_path)
                alone = conn.execute("PRAGMA data_version").fetchone()[0] == dv_before
            finally:
                conn.close()
            _restamp_after_bm25_write(
                index, db_path, loaded_mtime_ns,
                own_mtime_ns=own_mtime_ns if alone else None,
            )
        return True
    except Exception:
        logger.debug("%s write-back skipped", what, exc_info=True)
        return False


# Meta keys written by methods that do NOT take `indexwrite` (L-230:
# `set_coverage`, `stamp_parser_generation`, `heal_pack_index_paths`; #1341
# added `set_file_cap_status`). One of them can commit inside a locked
# writer's window, so a path that re-keys a warm index after its own write
# reads these back first. A test fails when a writer outside the lock writes
# a key missing from this list.
_UNLOCKED_META_KEYS = ("coverage", "file_cap_status", "parser_generation", "source_root", "git_root")


def _read_unlocked_meta(db_path: Path) -> Optional[dict]:
    """The `_UNLOCKED_META_KEYS` rows as the .db stands, or None if it moved
    during the read."""
    from .generation import connect_readonly

    mtime_ns = _db_mtime_ns(db_path)
    ro = connect_readonly(db_path)
    try:
        placeholders = ",".join("?" * len(_UNLOCKED_META_KEYS))
        meta = {
            k: v
            for k, v in ro.execute(
                f"SELECT key, value FROM meta WHERE key IN ({placeholders})",
                _UNLOCKED_META_KEYS,
            ).fetchall()
        }
    finally:
        ro.close()
    if _db_mtime_ns(db_path) != mtime_ns:
        return None
    meta["_mtime_ns"] = mtime_ns
    return meta


# How each unlocked key is compared with the index attribute of the same name.
# `heal_pack_index_paths` clears the roots and cached values are remapped, so
# only the clearing can be compared for those.
_UNLOCKED_META_COMPARE = {
    "coverage": lambda stored, held: (json.loads(stored or "{}") or {}) == (held or {}),
    "file_cap_status": lambda stored, held: (json.loads(stored or "{}") or {}) == (held or {}),
    "parser_generation": lambda stored, held: _as_generation(stored) == _as_generation(held),
    "source_root": lambda stored, held: bool(stored) == bool(held),
    "git_root": lambda stored, held: bool(stored) == bool(held),
}


def _as_generation(value) -> int:
    """A stored or held parser generation as an int. Absent is 0, the value a
    legacy index carries; unreadable is -1, which matches no held value and
    so evicts."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return -1


def _unlocked_meta_matches(index, meta: dict) -> bool:
    """Whether ``index`` already carries every `_UNLOCKED_META_KEYS` value in
    ``meta``. A key with no comparison never matches, so a key added to the
    list without one evicts rather than being skipped."""
    for key in _UNLOCKED_META_KEYS:
        compare = _UNLOCKED_META_COMPARE.get(key)
        if compare is None or not compare(meta.get(key), getattr(index, key, None)):
            return False
    return True


def _meta_the_index_holds(index, meta: Optional[dict]) -> Optional[dict]:
    """``meta`` if ``index`` carries every `_UNLOCKED_META_KEYS` row in it, else None.

    A save's pre-warm records the meta it read so a later comparison
    (`_revalidate_cached`, the L-343 re-key) can tell what changed since. A
    save does not take every lock-free row from that read (the incremental
    patch keeps the old index's `parser_generation`, `source_root` and
    `git_root`), so a lock-free write by another process before the save's
    transaction can sit in ``meta`` and not in the index. Recording ``meta``
    then would make the comparison pass over a write the index never saw.
    None makes both comparisons refuse, so the next call reloads.

    The two roots are compared as written here, not by `_UNLOCKED_META_COMPARE`'s
    present-or-absent rule (which allows a load's pack-path remap): a root
    another process moved is a value the index does not hold. A remapped pack
    index therefore caches no meta and reloads, as before L-343.
    """
    if meta is None or not _unlocked_meta_matches(index, meta):
        return None
    for key in ("source_root", "git_root"):
        if (meta.get(key) or "") != (getattr(index, key, "") or ""):
            return None
    return meta


def _after_write_back_commit(db_path: Path) -> None:
    """Runs right after a write-back's COMMIT. A test seam: a test puts a
    foreign commit here to pin that interleaving."""


def _restamp_after_bm25_write(
    index, db_path: Path, loaded_mtime_ns: int, own_mtime_ns: Optional[int] = None
) -> None:
    """Move the warm index to the .db's new mtime, or evict it.

    Moving it is what keeps this process from reading its own write as a
    rebuild and reloading the index. It is safe only if nothing else changed:
    some meta writers do not take `indexwrite` (`_UNLOCKED_META_KEYS`), so one
    can commit between our COMMIT and this stat, and re-keying the old entry
    would hide that write (`coverage` gates absence claims, #566;
    `file_cap_status` marks a partial index, #1341). So those keys are read
    back from the .db as it stands and compared with the index, as
    `_patch_cached_summaries` does; a difference, a move during the read, or
    any failure evicts instead, which is never wrong, only slower.
    """
    with _cache_lock:
        keys = [
            k for k, e in _index_cache.items()
            if e.code_index is index and e.mtime_ns == loaded_mtime_ns
        ]
    mtime_ns = loaded_mtime_ns
    try:
        meta = _read_unlocked_meta(db_path)
        same = meta is not None and _unlocked_meta_matches(index, meta)
        if meta is not None:
            mtime_ns = meta["_mtime_ns"]
    except Exception:
        logger.debug("BM25 write-back: could not re-read meta; evicting", exc_info=True)
        same = False
    with _cache_lock:
        for key in keys:
            entry = _index_cache.get(key)
            if entry is None or entry.code_index is not index:
                continue
            if same:
                _index_cache[key] = entry._replace(mtime_ns=mtime_ns)
            else:
                _index_cache.pop(key, None)
    if same:
        index._loaded_mtime_ns = mtime_ns
    if same and own_mtime_ns is not None and own_mtime_ns == mtime_ns:
        # The write changed no symbol and no gated meta, no other connection
        # committed between our COMMIT and the stat, and nothing moved the .db
        # since, so an answer cached before it still describes this index
        # (retrieval/subject_state.changed). Any doubt leaves the move
        # unrecorded, which reads as a rewrite: never wrong, only slower.
        from .generation import note_benign_rewrite

        note_benign_rewrite(db_path, loaded_mtime_ns, mtime_ns)


def _db_mtime_ns(db_path: Path) -> int:
    """Return the most recent mtime_ns between .db and a .db-wal that holds a commit.

    SQLite WAL mode may not update the .db file's mtime on every commit,
    so we check both files and return the maximum to ensure cache
    invalidation works correctly across processes. An empty -wal is what a
    reader's connection creates and is not counted (`committed_wal_stat`).
    """
    db_mtime = db_path.stat().st_mtime_ns
    # An empty -wal is what a reader's connection creates, not a write
    # (generation.committed_wal_stat holds the rule and the reason).
    from .generation import committed_wal_stat

    wal = committed_wal_stat(db_path)
    return max(db_mtime, wal.st_mtime_ns) if wal is not None else db_mtime


def _cache_clear() -> None:
    """Clear entire index cache.

    Not called internally — provided for external callers (e.g. test teardown,
    future server-level invalidation). Per-repo eviction is handled by
    _cache_evict() which is wired into delete_index().
    """
    with _cache_lock:
        _index_cache.clear()
        _arm_idle_timer_locked(0.0, time.monotonic())  # an empty cache needs no idle timer


def _migrate_v4_to_v5(conn: sqlite3.Connection) -> None:
    """Migrate a v4 database to v5: promote data JSON fields to real columns."""
    # Add new columns (IF NOT EXISTS not supported by ALTER TABLE, so check first)
    existing = {row[1] for row in conn.execute("PRAGMA table_info(symbols)").fetchall()}
    new_cols = [
        ("qualified_name", "TEXT"),
        ("language", "TEXT"),
        ("decorators", "TEXT"),
        ("keywords", "TEXT"),
        ("content_hash", "TEXT"),
        ("ecosystem_context", "TEXT"),
    ]
    for col_name, col_type in new_cols:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE symbols ADD COLUMN {col_name} {col_type}")

    conn.execute("BEGIN")
    # Populate new columns from data JSON
    conn.execute("""\
        UPDATE symbols SET
            qualified_name    = COALESCE(json_extract(data, '$.qualified_name'), name),
            language          = COALESCE(json_extract(data, '$.language'), ''),
            decorators        = COALESCE(json_extract(data, '$.decorators'), '[]'),
            keywords          = COALESCE(json_extract(data, '$.keywords'), '[]'),
            content_hash      = COALESCE(json_extract(data, '$.content_hash'), ''),
            ecosystem_context = COALESCE(json_extract(data, '$.ecosystem_context'), ''),
            data              = NULL
        WHERE data IS NOT NULL
    """)

    # Update version in meta
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("index_version", "5"),
    )
    conn.execute("COMMIT")
    logger.info("Migrated symbols table from v4 to v5 (promoted data fields to columns)")


def _migrate_v5_to_v6(conn: sqlite3.Connection) -> None:
    """Migrate a v5 database to v6: add size_bytes column to files table."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
    if "size_bytes" not in existing:
        conn.execute("ALTER TABLE files ADD COLUMN size_bytes INTEGER")
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("index_version", "6"),
    )
    logger.info("Migrated files table from v5 to v6 (added size_bytes column)")


def _migrate_v6_to_v7(conn: sqlite3.Connection) -> None:
    """Migrate a v6 database to v7: add complexity columns to symbols table."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(symbols)").fetchall()}
    for col_name in ("cyclomatic", "max_nesting", "param_count"):
        if col_name not in existing:
            conn.execute(f"ALTER TABLE symbols ADD COLUMN {col_name} INTEGER")
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("index_version", "7"),
    )
    logger.info("Migrated symbols table from v6 to v7 (added complexity columns)")


def _migrate_v7_to_v8(conn: sqlite3.Connection) -> None:
    """Migrate a v7 database to v8: call_references stored in data column as JSON array."""
    # v7 stored no call_references data; v8 needs it for AST-based call graphs.
    # We cannot reconstruct call references from the v7 schema without re-parsing sources.
    # Mark the index as requiring re-index for call graph features.
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("index_version", "8"),
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("call_refs_missing", "1"),
    )
    logger.warning(
        "Migrated v7→v8: call_references were not stored in v7. "
        "Call graph features (get_call_hierarchy, get_impact_preview, etc.) "
        "will use text heuristics. Run 'jcodemunch-mcp index-folder' to fully "
        "re-index and enable AST-based call graphs."
    )


def _migrate_v8_to_v9(conn: sqlite3.Connection) -> None:
    """Migrate a v8 database to v9: add branch_deltas and branch_meta tables."""
    # Create branch tables if they don't exist (idempotent)
    conn.executescript("""\
        CREATE TABLE IF NOT EXISTS branch_deltas (
            branch    TEXT NOT NULL,
            file      TEXT NOT NULL,
            action    TEXT NOT NULL,
            symbol_data TEXT,
            file_hash TEXT,
            file_mtime_ns INTEGER,
            file_language TEXT,
            file_summary TEXT,
            file_imports TEXT,
            file_size_bytes INTEGER,
            PRIMARY KEY (branch, file)
        );
        CREATE TABLE IF NOT EXISTS branch_meta (
            branch     TEXT PRIMARY KEY,
            git_head   TEXT,
            indexed_at TEXT,
            base_head  TEXT
        );
    """)
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("index_version", "9"),
    )
    logger.info("Migrated v8→v9: added branch_deltas and branch_meta tables")


def _migrate_v13_to_v14(conn: sqlite3.Connection) -> None:
    """Migrate a v13 database to v14: add runtime_* tables for trace ingestion (Phase 0).

    Tables are created empty; no existing rows are touched. Until a runtime
    signal is ingested (Phase 1+), the tables stay empty and are zero-cost.
    """
    conn.executescript("""\
        CREATE TABLE IF NOT EXISTS runtime_calls (
            symbol_id   TEXT NOT NULL,
            source      TEXT NOT NULL,
            count       INTEGER NOT NULL DEFAULT 0,
            p50_ms      REAL,
            p95_ms      REAL,
            first_seen  TEXT,
            last_seen   TEXT,
            content_hash TEXT,
            git_head    TEXT,
            ingest_id   TEXT,
            PRIMARY KEY (symbol_id, source)
        );
        CREATE INDEX IF NOT EXISTS idx_runtime_calls_last_seen ON runtime_calls(last_seen);

        CREATE TABLE IF NOT EXISTS runtime_edges (
            caller_id   TEXT NOT NULL,
            callee_id   TEXT NOT NULL,
            source      TEXT NOT NULL,
            count       INTEGER NOT NULL DEFAULT 0,
            first_seen  TEXT,
            last_seen   TEXT,
            PRIMARY KEY (caller_id, callee_id, source)
        );
        CREATE INDEX IF NOT EXISTS idx_runtime_edges_callee ON runtime_edges(callee_id);

        CREATE TABLE IF NOT EXISTS runtime_imports (
            import_id   TEXT NOT NULL,
            source      TEXT NOT NULL,
            count       INTEGER NOT NULL DEFAULT 0,
            first_seen  TEXT,
            last_seen   TEXT,
            PRIMARY KEY (import_id, source)
        );

        CREATE TABLE IF NOT EXISTS runtime_unmapped (
            file_path     TEXT,
            line_no       INTEGER,
            function_name TEXT,
            source        TEXT NOT NULL,
            count         INTEGER NOT NULL DEFAULT 0,
            last_seen     TEXT,
            PRIMARY KEY (file_path, line_no, function_name, source)
        );

        CREATE TABLE IF NOT EXISTS runtime_redaction_log (
            source           TEXT NOT NULL,
            pattern          TEXT NOT NULL,
            redaction_count  INTEGER NOT NULL DEFAULT 0,
            last_redacted    TEXT,
            PRIMARY KEY (source, pattern)
        );
    """)
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("index_version", "14"),
    )
    logger.info("Migrated v13→v14: added runtime_* tables for trace ingestion")


def _migrate_v14_to_v15(conn: sqlite3.Connection) -> None:
    """Migrate a v14 database to v15: add runtime_columns for SQL-log ingest (Phase 4).

    Existing runtime_calls / runtime_edges / runtime_imports / runtime_unmapped /
    runtime_redaction_log rows are preserved verbatim — the new table is purely
    additive. Stays empty until ``import_runtime_signal({source: 'sql_log'})``
    runs against a dbt-style repo whose index already has dbt_columns metadata.
    """
    conn.executescript("""\
        CREATE TABLE IF NOT EXISTS runtime_columns (
            model_name   TEXT NOT NULL,
            column_name  TEXT NOT NULL,
            source       TEXT NOT NULL,
            count        INTEGER NOT NULL DEFAULT 0,
            first_seen   TEXT,
            last_seen    TEXT,
            PRIMARY KEY (model_name, column_name, source)
        );
        CREATE INDEX IF NOT EXISTS idx_runtime_columns_model ON runtime_columns(model_name);
        CREATE INDEX IF NOT EXISTS idx_runtime_columns_last_seen ON runtime_columns(last_seen);
    """)
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("index_version", "15"),
    )
    logger.info("Migrated v14→v15: added runtime_columns table for SQL-log ingest")


def _migrate_v15_to_v16(conn: sqlite3.Connection) -> None:
    """Migrate a v15 database to v16: add runtime_stack_events for Phase 5.

    Existing runtime_calls / runtime_columns / etc. rows are preserved
    verbatim. ``runtime_stack_events`` stays empty until
    ``import_runtime_signal({source: 'stack_log'})`` runs against an
    application log containing parseable Python / JVM / Node.js stacks.

    The (symbol_id, source, severity) PK lets a single symbol carry a
    distinct row per severity level; the symbol's runtime_calls row
    gets a separate (severity-agnostic) rollup so confidence-stamping
    on existing tools still works.
    """
    conn.executescript("""\
        CREATE TABLE IF NOT EXISTS runtime_stack_events (
            symbol_id   TEXT NOT NULL,
            source      TEXT NOT NULL,
            severity    TEXT NOT NULL,
            count       INTEGER NOT NULL DEFAULT 0,
            first_seen  TEXT,
            last_seen   TEXT,
            PRIMARY KEY (symbol_id, source, severity)
        );
        CREATE INDEX IF NOT EXISTS idx_runtime_stack_events_severity ON runtime_stack_events(severity, last_seen);
        CREATE INDEX IF NOT EXISTS idx_runtime_stack_events_symbol ON runtime_stack_events(symbol_id);
    """)
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("index_version", "16"),
    )
    logger.info("Migrated v15→v16: added runtime_stack_events table for stack-log ingest")


def _migrate_v16_to_v17(conn: sqlite3.Connection) -> None:
    """Migrate a v16 database to v17: add scip_* tables for compile-time evidence.

    Existing rows in every other table are preserved verbatim — the new
    tables are purely additive and stay empty (zero-cost) until
    ``jcodemunch-mcp import-scip <path.scip>`` ingests a SCIP index file.

    ``scip_edges`` is deliberately a separate family from ``runtime_edges``:
    compile-time evidence (what the compiler proved) must never pollute
    runtime coverage statistics (what production actually executed).
    """
    conn.executescript("""\
        CREATE TABLE IF NOT EXISTS scip_edges (
            from_symbol_id TEXT NOT NULL,
            to_symbol_id   TEXT NOT NULL,
            kind           TEXT NOT NULL,
            count          INTEGER NOT NULL DEFAULT 0,
            first_seen     TEXT,
            last_seen      TEXT,
            PRIMARY KEY (from_symbol_id, to_symbol_id, kind)
        );
        CREATE INDEX IF NOT EXISTS idx_scip_edges_to ON scip_edges(to_symbol_id);

        CREATE TABLE IF NOT EXISTS scip_unmapped (
            file_path    TEXT,
            line_no      INTEGER,
            scip_symbol  TEXT,
            reason       TEXT NOT NULL,
            count        INTEGER NOT NULL DEFAULT 0,
            last_seen    TEXT,
            PRIMARY KEY (file_path, line_no, scip_symbol, reason)
        );

        CREATE TABLE IF NOT EXISTS scip_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
    """)
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("index_version", "17"),
    )
    logger.info("Migrated v16→v17: added scip_* tables for compile-time evidence ingest")


def _unlink_retry(path: Path, retries: int = 3, delay: float = 0.1) -> bool:
    """Delete a file with retry logic for Windows file-locking (PermissionError).

    On Windows, WAL-mode SQLite files can remain briefly locked by another
    thread even after all connections are closed.  Retrying with a short
    sleep resolves this in practice without masking real permission errors
    (which would persist across all retries and re-raise on the final attempt).
    """
    for attempt in range(retries):
        try:
            path.unlink()
            return True
        except PermissionError:
            if platform.system() != "Windows" or attempt == retries - 1:
                raise
            time.sleep(delay)
    return False  # unreachable, but satisfies type checkers


# Meta row: a new value at every `index_repo` save (see `github_writes`).
_GITHUB_WRITES = "github_writes"


class IndexIdentityConflict(ValueError):
    """The index slot for a repository already holds a different repository.

    An index's file is named ``f"{owner}-{name}"`` after sanitising, and both
    halves may contain hyphens, so two repositories can share one slot
    (``foo-bar/baz`` and ``foo/bar-baz``). The store refuses to write, serve
    or delete across that boundary rather than letting one repository's index
    be used for another's.
    """

    def __init__(self, requested: str, stored: str, *, unreadable_path: str = ""):
        self.requested, self.stored = requested, stored
        self.unreadable = bool(unreadable_path)
        if unreadable_path:
            # Fail closed, and say so plainly: there may be no second
            # repository at all, only a file that could not be opened.
            super().__init__(
                f"could not read which repository the index file {unreadable_path} "
                f"belongs to, so {requested} is not written, served or deleted there. "
                "Close other programs holding the file, or remove it and re-index."
            )
            return
        super().__init__(
            f"the index slot for {requested} already holds {stored}; "
            f"refusing to write, serve or delete {requested} there. "
            "Two repositories whose owner/name pairs join to the same "
            "'<owner>-<name>' cannot both be indexed in one storage directory."
        )


def _identity_key(owner: str, name: str) -> tuple[str, str]:
    """How two spellings of one repository compare: each half sanitised the way
    the slot name is, then casefolded (GitHub owner and repository names are
    case-insensitive). The halves stay SEPARATE, which is what tells
    ``foo-bar/baz`` from ``foo/bar-baz`` when their slot names are equal."""
    import re

    def part(v: str) -> str:
        return re.sub(r"-+", "-", re.sub(r"[^A-Za-z0-9._-]", "-", v)).strip("-").casefold()

    return part(owner), part(name)


def _read_identity(conn) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key = 'repo'").fetchone()
    value = row[0] if row else None
    return value if isinstance(value, str) and "/" in value else None


def _stored_identity(db_path: Path) -> tuple[bool, Optional[str]]:
    """The ``repo`` an existing index file records.

    Returns ``(readable, identity)``. Three answers, and the difference is
    load-bearing:
      - ``(True, "<owner>/<name>")``: the repository this index belongs to;
      - ``(True, None)``: the file records no repository (an index from before the
        identity was recorded, a file with no ``meta`` table, or a corrupt
        file that a re-index must be able to repair) -- never a conflict;
      - ``(False, None)``: the file exists and could not be read at all. Callers
        FAIL CLOSED on it, because the next writer could be another
        repository's, and a cached "unknown" would leave the slot open until
        the file next changed.
    A refused read-only open is retried on a plain connection before giving up.
    """
    if not db_path.exists():
        return True, None
    from .generation import connect_readonly

    for opener in (connect_readonly, lambda p: sqlite3.connect(str(p))):
        try:
            conn = opener(db_path)
        except (sqlite3.Error, OSError):
            logger.debug("identity read: could not open %s", db_path, exc_info=True)
            continue
        try:
            return True, _read_identity(conn)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return True, None  # not an index with a meta table: nothing recorded
            logger.debug("identity read failed on %s", db_path, exc_info=True)
            continue
        except sqlite3.DatabaseError:
            return True, None  # corrupt: unreadable by every reader, repairable by a re-index
        finally:
            conn.close()
    return False, None


def _refuse_paths_that_leave(*names) -> None:
    """Raise before anything is written for a path that is no file of the project."""
    for name in itertools.chain(*names):
        if leaves_its_folder(name):
            raise ValueError(f"Unsafe file path in raw_files: {name}")


def _meta_names_other_repo(meta: dict, owner: str, name: str) -> bool:
    """True when an index's own meta records a DIFFERENT repository. A missing
    or malformed ``repo`` is UNKNOWN and returns False."""
    stored = meta.get("repo")
    if not (isinstance(stored, str) and "/" in stored):
        return False
    return _identity_key(*stored.split("/", 1)) != _identity_key(owner, name)


def _default_base_path() -> Path:
    """Storage root when a caller names none: `CODE_INDEX_PATH`, else `~/.code-index`.

    ⚠⚠ This env var was DOCUMENTED and only half implemented. `config.py`,
    `process_registry.py`, `install_pack.py`, `receipt.py` and two `server.py`
    sites honoured `CODE_INDEX_PATH`; the two storage classes hardcoded
    `Path.home() / ".code-index"` and ignored it. A user who set it therefore got
    their CONFIG from one directory and their INDEXES in another -- split state
    produced by a knob the env table calls "Index storage location".

    ⚠ That is the #428 shape: a declared capability with nothing behind it,
    which errors nowhere and so reads as working. The two `server.py` sites that
    pass `os.environ.get("CODE_INDEX_PATH")` by hand are the fingerprint --
    someone hit this and patched their own call site instead of the default.

    ⚠ Resolved exactly as an explicit `base_path` is, so the two entry points
    cannot disagree about what one spelling of a directory means (v1.108.280).
    """
    env = os.environ.get("CODE_INDEX_PATH")
    if env:
        return Path(env).expanduser().resolve()
    return Path.home() / ".code-index"


class SQLiteIndexStore:
    """Storage backend using SQLite WAL for code indexes.

    One .db file per repo at {base_path}/{slug}.db.
    Content cache remains as individual files at {base_path}/{slug}/.
    """

    # Per-process set of DB paths that have had their schema initialised.
    # Skips the ~0.1 ms executescript() overhead on every subsequent connect.
    _initialized_dbs: set[str] = set()

    def __init__(self, base_path: Optional[str] = None) -> None:
        """Initialize store.

        Args:
            base_path: Base directory for storage. Defaults to ~/.code-index/
        """
        if base_path:
            self.base_path = Path(base_path).expanduser().resolve()
        else:
            self.base_path = _default_base_path()
        _key = str(self.base_path)
        if _key not in _VERIFIED_PATHS:
            self.base_path.mkdir(parents=True, exist_ok=True)
            _VERIFIED_PATHS.add(_key)
        # Instance-scoped cache of resolved content_dir paths (was a class
        # attribute, which leaked entries across every instance for the life
        # of the process and shared state across tests).
        self._resolved_content_dirs: dict[str, str] = {}

    # ── Connection helpers ──────────────────────────────────────────

    def _db_path(self, owner: str, name: str) -> Path:
        """Path to the SQLite database file for a repo.

        Raises ``IndexIdentityConflict`` when that file belongs to another
        repository (``_guard_slot``). Every reader and writer of a slot reaches
        it through this accessor or ``_content_dir``, which is why the identity
        check lives HERE and not at the entry points: a guard at five methods
        was walked round by the sixth.
        """
        slug = self._repo_slug(owner, name)
        path = self.base_path / f"{slug}.db"
        self._guard_slot(path, owner, name)
        return path

    # (str(db path), mtime_ns, size) -> the identity that file records, or
    # None. Process-wide: keyed by the file's own stat, so a rewrite misses.
    _slot_identity_cache: dict[str, tuple[int, int, Optional[str]]] = {}

    def _guard_slot(self, db_path: Path, owner: str, name: str) -> None:
        """Refuse a slot whose index records a DIFFERENT repository.

        A missing file, or one recording no identity, passes: an index written
        before the identity was recorded must keep working. A file whose
        identity cannot be read at all is refused, and that answer is never
        cached. One ``stat`` per call on a cache hit.
        """
        key = str(db_path)
        try:
            st = os.stat(key)
        except OSError:
            return  # no file: nothing to belong to anyone
        hit = SQLiteIndexStore._slot_identity_cache.get(key)
        if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            stored = hit[2]
        else:
            readable, stored = _stored_identity(db_path)
            if not readable:
                # Never cached: a transient failure must not open the slot
                # until the file next changes. Fail closed for every caller.
                raise IndexIdentityConflict(
                    f"{owner}/{name}", "", unreadable_path=key)
            SQLiteIndexStore._slot_identity_cache[key] = (st.st_mtime_ns, st.st_size, stored)
        if stored is not None and _meta_names_other_repo({"repo": stored}, owner, name):
            raise IndexIdentityConflict(f"{owner}/{name}", stored)

    def _connect(self, db_path: Path) -> sqlite3.Connection:
        """Open a connection with WAL pragmas and schema ensured on first visit."""
        db_key = str(db_path)
        conn = sqlite3.connect(str(db_path), isolation_level=None)  # autocommit
        conn.row_factory = sqlite3.Row
        for pragma in _PRAGMAS:
            conn.execute(pragma)

        # Another process may have deleted the index this one had set up. The
        # file opened now then has no tables ("no such table: meta").
        if db_key not in SQLiteIndexStore._initialized_dbs or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
        ).fetchone():
            # One-time pragmas (persistent on the db file)
            for pragma in _INIT_PRAGMAS:
                conn.execute(pragma)

            # Lightweight check: table_info returns column list; empty = not initialised.
            if not conn.execute("PRAGMA table_info(meta)").fetchall():
                try:
                    _create_schema(conn)
                except sqlite3.Error:
                    conn.close()
                    raise
            else:
                # Existing DB — check if v4→v5 migration is needed
                _ensure_index_store_deps()
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'index_version'"
                ).fetchone()
                stored_version = int(row[0]) if row else 0
                if stored_version < 5:
                    _migrate_v4_to_v5(conn)
                if stored_version < 6:
                    _migrate_v5_to_v6(conn)
                if stored_version < 7:
                    _migrate_v6_to_v7(conn)
                if stored_version < 8:
                    _migrate_v7_to_v8(conn)
                if stored_version < 9:
                    _migrate_v8_to_v9(conn)
                if stored_version < 14:
                    _migrate_v13_to_v14(conn)
                if stored_version < 15:
                    _migrate_v14_to_v15(conn)
                if stored_version < 16:
                    _migrate_v15_to_v16(conn)
                if stored_version < 17:
                    _migrate_v16_to_v17(conn)

            SQLiteIndexStore._initialized_dbs.add(db_key)

        return conn

    def _open_read(self, db_path: Path) -> sqlite3.Connection:
        """A read-only connection that never initialises or migrates (L-144)."""
        from .generation import connect_readonly

        conn = connect_readonly(db_path)
        conn.row_factory = sqlite3.Row  # _read_meta indexes by name
        return conn

    def checkpoint_and_close(self, owner: str, name: str) -> None:
        """Compact WAL file on graceful shutdown. Call from server shutdown hook."""
        self.checkpoint_db(self._db_path(owner, name))

    def checkpoint_db(self, db_path: Path) -> None:
        """Checkpoint and close a WAL database by path.

        Unlike checkpoint_and_close(), this does not require owner/name
        parsing — useful when iterating *.db files directly.

        ⚠⚠ A PLAIN connection, never `_connect` (LEDGER L-143). `_connect` is
        the indexer's connection: on a first visit it creates the index schema
        or runs the version migrations. The shutdown hook globs every `*.db`
        in the storage directory, so through `_connect` it raised
        `no such table` on a database another thread or process was still
        creating (the `meta` table exists, the version row does not, so every
        migration ran against it), and it created the index tables inside any
        other SQLite file there (`telemetry.db`). A checkpoint needs neither.

        ⚠ Never raises. Two of its four callers are `finally` blocks at server
        shutdown, where an exception replaces the one being handled and nobody
        can act on it; the others are server start and the end of a one-shot
        sync.
        """
        if not db_path.exists():
            return
        try:
            conn = sqlite3.connect(str(db_path), isolation_level=None)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
        except sqlite3.Error:
            logger.debug("WAL checkpoint skipped for %s", db_path, exc_info=True)

    def get_file_languages(self, owner: str, name: str) -> dict[str, str]:
        """Query only the files table for path→language mapping.
        Avoids loading the full index when only file_languages is needed."""
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return {}
        conn = self._connect(db_path)
        try:
            rows = conn.execute(
                "SELECT path, language FROM files WHERE language != ''"
            ).fetchall()
            return {r["path"]: r["language"] for r in rows}
        finally:
            conn.close()

    def get_symbol_by_id(self, owner: str, name: str, symbol_id: str) -> Optional[dict]:
        """Query a single symbol by ID directly from SQLite.
        Avoids loading the full index for get_symbol_content."""
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return None
        conn = self._connect(db_path)
        try:
            row = conn.execute(
                "SELECT * FROM symbols WHERE id = ?", (symbol_id,)
            ).fetchone()
            if row is None:
                return None
            return self._row_to_symbol_dict(row)
        finally:
            conn.close()

    def has_file(self, owner: str, name: str, file_path: str) -> bool:
        """Check if a file exists in the index without loading the full index."""
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return False
        conn = self._connect(db_path)
        try:
            row = conn.execute(
                "SELECT 1 FROM files WHERE path = ?", (file_path,)
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    # ── Branch delta API ─────────────────────────────────────────────

    def save_branch_delta(
        self,
        owner: str,
        name: str,
        branch: str,
        changed_files: list[str],
        new_files: list[str],
        deleted_files: list[str],
        new_symbols: list["Symbol"],
        raw_files: dict[str, str],
        git_head: str = "",
        base_head: str = "",
        file_hashes: Optional[dict[str, str]] = None,
        file_mtimes: Optional[dict[str, int]] = None,
        file_languages: Optional[dict[str, str]] = None,
        file_summaries: Optional[dict[str, str]] = None,
        file_imports: Optional[dict[str, list[dict]]] = None,
    ) -> None:
        """Save a branch delta layer — records only what changed relative to the base index.

        For each changed/new file: stores its symbols, hash, and metadata.
        For each deleted file: stores a 'delete' marker.

        v1.108.105: serialised via the ``indexwrite`` lock (audit V9), so a
        branch-delta write can't interleave with a concurrent full/incremental
        reindex of the same .db from another process.
        """
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return

        from . import process_locks
        lock_target = f"{owner}/{name}"
        storage_root = str(self.base_path)
        with process_locks.held(
            "indexwrite", lock_target, storage_root, wait_seconds=60.0
        ) as got_lock:
            if not got_lock:
                detail = process_locks.current_holder_diagnostic(
                    "indexwrite", lock_target, storage_root,
                )
                raise RuntimeError(
                    f"Could not acquire index-write lock for {lock_target} "
                    f"after 60s{detail}"
                )
            self._save_branch_delta_locked(
                owner, name, branch, changed_files, new_files, deleted_files,
                new_symbols, raw_files, git_head, base_head, file_hashes,
                file_mtimes, file_languages, file_summaries, file_imports,
            )
        _evict_result_cache(owner, name)

    def _save_branch_delta_locked(
        self,
        owner: str,
        name: str,
        branch: str,
        changed_files: list[str],
        new_files: list[str],
        deleted_files: list[str],
        new_symbols: list["Symbol"],
        raw_files: dict[str, str],
        git_head: str = "",
        base_head: str = "",
        file_hashes: Optional[dict[str, str]] = None,
        file_mtimes: Optional[dict[str, int]] = None,
        file_languages: Optional[dict[str, str]] = None,
        file_summaries: Optional[dict[str, str]] = None,
        file_imports: Optional[dict[str, list[dict]]] = None,
    ) -> None:
        """Inner body of save_branch_delta; runs under the indexwrite lock."""
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return

        file_sizes = {fp: len(content.encode("utf-8")) for fp, content in raw_files.items()}
        file_sizes = sizes_from_content(
            file_sizes, [*changed_files, *new_files], self._content_dir_or_none(owner, name)
        )

        conn = self._connect(db_path)
        try:
            conn.execute("BEGIN")
            refuse_newer_format(conn)

            # Clear existing delta entries for files we're updating
            all_affected = set(changed_files) | set(new_files) | set(deleted_files)
            if all_affected:
                placeholders = ",".join("?" * len(all_affected))
                conn.execute(
                    f"DELETE FROM branch_deltas WHERE branch = ? AND file IN ({placeholders})",
                    (branch, *all_affected),
                )

            # Insert delta entries
            rows = []
            for fp in set(changed_files) | set(new_files):
                # Gather symbols for this file
                file_syms = [s for s in new_symbols if s.file == fp]
                sym_data = json.dumps([self._symbol_to_dict_for_delta(s) for s in file_syms]) if file_syms else "[]"
                rows.append((
                    branch, fp, "modify" if fp in changed_files else "add",
                    sym_data,
                    (file_hashes or {}).get(fp, ""),
                    (file_mtimes or {}).get(fp),
                    (file_languages or {}).get(fp, ""),
                    (file_summaries or {}).get(fp, ""),
                    json.dumps(written_imports((file_imports or {}).get(fp, []))),
                    file_sizes.get(fp),
                ))
            for fp in deleted_files:
                rows.append((branch, fp, "delete", None, None, None, None, None, None, None))

            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO branch_deltas "
                    "(branch, file, action, symbol_data, file_hash, file_mtime_ns, "
                    "file_language, file_summary, file_imports, file_size_bytes) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )

            # Update branch_meta
            conn.execute(
                "INSERT OR REPLACE INTO branch_meta (branch, git_head, indexed_at, base_head) "
                "VALUES (?, ?, ?, ?)",
                (branch, git_head, datetime.now().isoformat(), base_head),
            )

            held = self._hold_back(conn, raw_files, branch)
            conn.commit()
        finally:
            conn.close()

        self._write_content(self._content_dir(owner, name), raw_files)
        self._settle(db_path, held, branch)

        # Evict branch-specific cache entry
        safe_name = self._safe_repo_component(name, "name")
        _cache_evict(owner, safe_name)

    def load_branch_delta(
        self, owner: str, name: str, branch: str,
    ) -> Optional[dict]:
        """Load a branch delta from the database.

        Returns a dict with keys: branch, git_head, base_head, indexed_at,
        files (list of {file, action, symbols, hash, ...}).
        Returns None if no delta exists for this branch.
        """
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return None

        conn = self._connect(db_path)
        try:
            meta_row = conn.execute(
                "SELECT * FROM branch_meta WHERE branch = ?", (branch,)
            ).fetchone()
            if meta_row is None:
                return None

            delta_rows = conn.execute(
                "SELECT * FROM branch_deltas WHERE branch = ?", (branch,)
            ).fetchall()

            files = []
            for r in delta_rows:
                entry: dict = {
                    "file": r["file"],
                    "action": r["action"],
                }
                if r["symbol_data"]:
                    try:
                        entry["symbols"] = json.loads(r["symbol_data"])
                    except (json.JSONDecodeError, ValueError):
                        entry["symbols"] = []
                if r["file_hash"]:
                    entry["hash"] = r["file_hash"]
                if r["file_mtime_ns"] is not None:
                    entry["mtime_ns"] = r["file_mtime_ns"]
                if r["file_language"]:
                    entry["language"] = r["file_language"]
                if r["file_summary"]:
                    entry["summary"] = r["file_summary"]
                if r["file_imports"]:
                    try:
                        entry["imports"] = json.loads(r["file_imports"])
                    except (json.JSONDecodeError, ValueError):
                        entry["imports"] = []
                if r["file_size_bytes"] is not None:
                    entry["size_bytes"] = r["file_size_bytes"]
                files.append(entry)

            return {
                "branch": branch,
                "git_head": meta_row["git_head"] or "",
                "base_head": meta_row["base_head"] or "",
                "indexed_at": meta_row["indexed_at"] or "",
                "files": files,
            }
        finally:
            conn.close()

    def list_branches(self, owner: str, name: str) -> list[dict]:
        """List all indexed branches for a repo.

        Returns list of dicts with: branch, git_head, indexed_at, base_head, delta_file_count.
        """
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return []

        conn = self._connect(db_path)
        try:
            meta_rows = conn.execute("SELECT * FROM branch_meta").fetchall()
            result = []
            for r in meta_rows:
                count = conn.execute(
                    "SELECT COUNT(*) FROM branch_deltas WHERE branch = ?",
                    (r["branch"],),
                ).fetchone()[0]
                result.append({
                    "branch": r["branch"],
                    "git_head": r["git_head"] or "",
                    "indexed_at": r["indexed_at"] or "",
                    "base_head": r["base_head"] or "",
                    "delta_file_count": count,
                })
            return result
        finally:
            conn.close()

    def delete_branch_delta(self, owner: str, name: str, branch: str) -> bool:
        """Delete a branch delta. Returns True if anything was deleted."""
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return False

        conn = self._connect(db_path)
        try:
            conn.execute("BEGIN")
            refuse_newer_format(conn)
            r1 = conn.execute("DELETE FROM branch_deltas WHERE branch = ?", (branch,))
            r2 = conn.execute("DELETE FROM branch_meta WHERE branch = ?", (branch,))
            conn.commit()
            deleted = (r1.rowcount or 0) + (r2.rowcount or 0) > 0
        finally:
            conn.close()

        if deleted:
            safe_name = self._safe_repo_component(name, "name")
            _cache_evict(owner, safe_name)
        return deleted

    def compose_branch_index(
        self, base_index: "CodeIndex", branch: str, delta: dict,
    ) -> "CodeIndex":
        """Compose a branch-aware CodeIndex by overlaying a delta on the base index.

        Args:
            base_index: The full base index (typically main/master).
            branch: Branch name.
            delta: Result from load_branch_delta().

        Returns:
            A new CodeIndex representing the repo state on the given branch.
        """
        from .index_store import CodeIndex

        deleted_files: set[str] = set()
        modified_files: set[str] = set()
        added_files: set[str] = set()
        delta_symbols_by_file: dict[str, list[dict]] = {}
        delta_hashes: dict[str, str] = {}
        delta_mtimes: dict[str, int] = {}
        delta_languages: dict[str, str] = {}
        delta_summaries: dict[str, str] = {}
        delta_imports: dict[str, list[dict]] = {}
        delta_sizes: dict[str, int] = {}

        for entry in delta.get("files", []):
            fp = entry["file"]
            action = entry["action"]
            if action == "delete":
                deleted_files.add(fp)
            elif action == "modify":
                modified_files.add(fp)
            elif action == "add":
                added_files.add(fp)

            if action in ("add", "modify"):
                delta_symbols_by_file[fp] = entry.get("symbols", [])
                if "hash" in entry:
                    delta_hashes[fp] = entry["hash"]
                if "mtime_ns" in entry:
                    delta_mtimes[fp] = entry["mtime_ns"]
                if "language" in entry:
                    delta_languages[fp] = entry["language"]
                if "summary" in entry:
                    delta_summaries[fp] = entry["summary"]
                if "imports" in entry:
                    delta_imports[fp] = entry["imports"]
                if "size_bytes" in entry:
                    delta_sizes[fp] = entry["size_bytes"]

        files_to_remove = deleted_files | modified_files

        # Patch symbols: drop symbols from removed/modified files, add delta symbols
        retained_syms = [s for s in base_index.symbols if s.get("file") not in files_to_remove]
        new_syms = []
        for fp, syms in delta_symbols_by_file.items():
            new_syms.extend(syms)
        composed_symbols = retained_syms + new_syms

        # Patch source_files
        kept_files = [f for f in base_index.source_files if f not in files_to_remove]
        composed_source_files = sorted(set(kept_files) | modified_files | added_files)

        # Patch file-level dicts
        def _patch(base_d: dict, delta_d: dict, remove: set) -> dict:
            result = {k: v for k, v in base_d.items() if k not in remove}
            result.update(delta_d)
            return result

        composed_hashes = _patch(base_index.file_hashes, delta_hashes, files_to_remove)
        composed_mtimes = _patch(base_index.file_mtimes, delta_mtimes, files_to_remove)
        composed_languages = _patch(base_index.file_languages, delta_languages, files_to_remove)
        composed_summaries = _patch(base_index.file_summaries, delta_summaries, files_to_remove)
        composed_sizes = carry_fallback(
            base_index.file_sizes, _patch(base_index.file_sizes, delta_sizes, files_to_remove)
        )

        base_imports = base_index.imports if base_index.imports is not None else {}
        composed_imports = _patch(base_imports, delta_imports, files_to_remove)

        # Recompute language counts
        lang_counts: dict[str, int] = {}
        for lang in composed_languages.values():
            lang_counts[lang] = lang_counts.get(lang, 0) + 1

        return CodeIndex(
            repo=base_index.repo,
            owner=base_index.owner,
            name=base_index.name,
            indexed_at=delta.get("indexed_at", base_index.indexed_at),
            # The branch carries the base's summaries, so it carries the base's
            # summary generation too (L-228 review: "" here would make two
            # different generations compare equal).
            summaries_generation=getattr(base_index, "summaries_generation", ""),
            source_files=composed_source_files,
            languages=lang_counts,
            symbols=composed_symbols,
            index_version=base_index.index_version,
            parser_generation=getattr(base_index, "parser_generation", 0),
            racket_config_digest=getattr(base_index, "racket_config_digest", None),
            racket_reader_generation=getattr(base_index, "racket_reader_generation", None),
            file_hashes=composed_hashes,
            git_head=delta.get("git_head", base_index.git_head),
            file_summaries=composed_summaries,
            source_root=base_index.source_root,
            git_root=getattr(base_index, "git_root", "") or "",
            source_roots=list(getattr(base_index, "source_roots", []) or []),
            file_languages=composed_languages,
            display_name=base_index.display_name,
            imports=composed_imports,
            context_metadata=base_index.context_metadata,
            file_blob_shas=base_index.file_blob_shas,
            file_mtimes=composed_mtimes,
            file_sizes=composed_sizes,
            package_names=getattr(base_index, "package_names", []),
            branch=branch,
            file_cap_status=getattr(base_index, "file_cap_status", {}) or {},
            coverage=getattr(base_index, "coverage", {}) or {},
        )

    def _symbol_to_dict_for_delta(self, symbol: "Symbol") -> dict:
        """Convert a Symbol to a serializable dict for branch delta storage."""
        return {
            "id": symbol.id, "file": symbol.file, "name": symbol.name,
            "kind": symbol.kind or "", "signature": symbol.signature or "",
            "summary": symbol.summary or "", "docstring": symbol.docstring or "",
            "qualified_name": symbol.qualified_name or symbol.name,
            "language": symbol.language or "",
            "decorators": symbol.decorators or [], "keywords": symbol.keywords or [],
            "parent": symbol.parent, "line": symbol.line or 0,
            "end_line": symbol.end_line or 0,
            "byte_offset": symbol.byte_offset or 0,
            "byte_length": symbol.byte_length or 0,
            "content_hash": symbol.content_hash or "",
            "ecosystem_context": getattr(symbol, "ecosystem_context", "") or "",
            "cyclomatic": getattr(symbol, "cyclomatic", 0) or 0,
            "max_nesting": getattr(symbol, "max_nesting", 0) or 0,
            "param_count": getattr(symbol, "param_count", 0) or 0,
            "call_references": getattr(symbol, "call_references", []) or [],
        }

    # ── Public API (mirrors IndexStore) ─────────────────────────────

    def save_index(
        self,
        owner: str,
        name: str,
        source_files: list[str],
        symbols: list[Symbol],
        raw_files: dict[str, str],
        languages: Optional[dict[str, int]] = None,
        file_hashes: Optional[dict[str, str]] = None,
        git_head: str = "",
        file_summaries: Optional[dict[str, str]] = None,
        source_root: str = "",
        file_languages: Optional[dict[str, str]] = None,
        display_name: str = "",
        imports: Optional[dict[str, list[dict]]] = None,
        context_metadata: Optional[dict] = None,
        file_blob_shas: Optional[dict[str, str]] = None,
        file_mtimes: Optional[dict[str, int]] = None,
        package_names: Optional[list[str]] = None,
        git_root: str = "",
        source_roots: Optional[list[str]] = None,
        file_cap_status: Optional[dict] = None,
        parser_generation: Optional[int] = None,
        prune_embeddings: bool = False,
        publication_stats: Optional[dict[str, int]] = None,
        keep_folder: bool = False,
        github_writes: Optional[str] = None,
        coverage: Optional[dict] = None,
        replace_newer: bool = False,
    ) -> "CodeIndex":
        """Save a full index to SQLite. Replaces all existing data.

        ``keep_folder``: record the folder the index names when this save gets
        the lock, if it is still on disk, whatever ``source_root`` says.
        ``github_writes``: for a save of a folder's files, what
        :meth:`github_writes` said before the run read or stored any of them.
        ``coverage``: the record to store with the rows, for a caller that must
        not leave the index without one if it stops after the save.
        ``replace_newer``: for a full index somebody asked for. An index a
        newer version made is emptied and replaced; without it, refused.

        ``parser_generation``: the generation to record, when the save carries
        files from the old index that this run did not re-parse. Left out, the
        current generation is recorded.

        ``prune_embeddings`` is granted only by a caller that established
        complete full-root coverage. Other callers retain embedding rows.

        v1.106.0: serialises against concurrent save_index calls from other
        MCP processes via the ``indexwrite`` lock. SQLite WAL alone makes
        single-process writes safe, but two processes both rebuilding the
        same .db can interleave DELETE/INSERT batches and corrupt the index.
        Waits up to 60s for a parallel writer to finish; raises if longer.
        """
        if publication_stats is not None:
            publication_stats["embeddings_reclaimed"] = 0
        _ensure_index_store_deps()
        from .index_store import CodeIndex
        from . import process_locks

        normalized_source_files = sorted(dict.fromkeys(source_files or list(raw_files.keys())))
        _refuse_paths_that_leave(normalized_source_files, raw_files)

        if file_hashes is None:
            file_hashes = {fp: _file_hash(content) for fp, content in raw_files.items()}
        not_own = self._not_their_own(
            self._content_dir_or_none(owner, name), {fp: file_hashes.get(fp) for fp in normalized_source_files}, raw_files
        )
        if not_own:
            file_hashes = {**file_hashes, **dict.fromkeys(not_own, "")}
            file_mtimes = {fp: mt for fp, mt in (file_mtimes or {}).items() if fp not in not_own}

        # Serialize symbols with the helper whose shape matches a row read
        # back from disk: this list becomes the index the cache pre-warms
        # below, and a hand-written copy left out `ecosystem_context` (L-224).
        serialized_symbols = [self._symbol_to_dict(s) for s in symbols]

        # Compute languages from file_languages if not provided
        file_languages = file_languages or {}
        if not languages and file_languages:
            lang_counts: dict[str, int] = {}
            for lang in file_languages.values():
                lang_counts[lang] = lang_counts.get(lang, 0) + 1
            languages = lang_counts

        file_sizes = {fp: len(content.encode("utf-8")) for fp, content in raw_files.items()}
        # A full index writes contents to the content dir and passes none here,
        # so without this every file it wrote stored no size (see file_sizes.py).
        file_sizes = sizes_from_content(
            file_sizes, normalized_source_files, self._content_dir_or_none(owner, name)
        )

        index = CodeIndex(
            repo=f"{owner}/{name}", owner=owner, name=name,
            indexed_at=datetime.now().isoformat(),
            source_files=normalized_source_files,
            languages=languages or {},
            symbols=serialized_symbols,
            index_version=cast(int, _INDEX_VERSION),
            parser_generation=(
                int(parser_generation) if parser_generation is not None
                else cast(int, _PARSER_GENERATION)
            ),
            racket_config_digest=_racket_config_digest_for(source_root, languages),
            racket_reader_generation=_racket_reader_generation_for(source_root, languages),
            file_hashes=file_hashes,
            git_head=git_head,
            file_summaries=file_summaries or {},
            source_root=source_root,
            git_root=git_root,
            source_roots=source_roots or [],
            file_languages=file_languages,
            display_name=display_name or name,
            imports=imports if imports is not None else {},
            context_metadata=context_metadata or {},
            file_blob_shas=file_blob_shas or {},
            file_mtimes=file_mtimes or {},
            file_sizes=file_sizes,
            package_names=package_names or [],
            file_cap_status=file_cap_status or {},
            coverage=coverage or {},
        )

        db_path = self._db_path(owner, name)
        lock_target = f"{owner}/{name}"
        storage_root = str(self.base_path)
        with process_locks.held(
            "indexwrite", lock_target, storage_root, wait_seconds=60.0
        ) as got_lock:
            if not got_lock:
                detail = process_locks.current_holder_diagnostic(
                    "indexwrite", lock_target, storage_root,
                )
                raise RuntimeError(
                    f"Could not acquire index-write lock for {lock_target} "
                    f"after 60s{detail}"
                )
            saved = self._save_index_locked(
                owner, name, db_path, index, symbols,
                normalized_source_files, raw_files,
                file_hashes, file_languages, file_mtimes,
                file_blob_shas, file_summaries, file_sizes, imports,
                prune_embeddings, publication_stats, keep_folder, github_writes, replace_newer,
            )
        _evict_result_cache(owner, name)
        return saved

    def _save_index_locked(
        self,
        owner: str,
        name: str,
        db_path,
        index,
        symbols,
        normalized_source_files,
        raw_files,
        file_hashes,
        file_languages,
        file_mtimes,
        file_blob_shas,
        file_summaries,
        file_sizes,
        imports,
        prune_embeddings=False,
        publication_stats=None,
        keep_folder=False,
        github_writes=None,
        replace_newer=False,
    ):
        """Inner body of save_index; runs under the indexwrite lock."""
        conn = self._connect(db_path)
        try:
            # ⚠ The indexwrite lock is keyed by owner/name, so two COLLIDING
            # identities hold different locks and do not serialise there. The
            # write lock SQLite takes on BEGIN IMMEDIATE is per FILE, so reading
            # the stored identity inside this transaction is what closes the
            # race between the slot check in `_db_path` and this write. On a
            # conflict, close() without commit rolls the transaction back.
            conn.execute("BEGIN IMMEDIATE")
            newer = newer_format(conn) is not None
            if newer and not replace_newer:
                refuse_newer_format(conn)
            row = conn.execute("SELECT value FROM meta WHERE key = 'repo'").fetchone()
            if row is not None and _meta_names_other_repo({"repo": row[0]}, owner, name):
                raise IndexIdentityConflict(f"{owner}/{name}", row[0])
            written = conn.execute("SELECT value FROM meta WHERE key = ?", (_GITHUB_WRITES,)).fetchone()
            github = written[0] if written is not None else None
            if file_blob_shas and keep_folder:
                github = uuid.uuid4().hex
            elif index.source_root and github != github_writes:
                # ⚠⚠ `index_repo` saved during this run, and its text may be in
                # the stored copies this run wrote. Which ones is not known.
                file_blob_shas = index.file_blob_shas = dict.fromkeys(normalized_source_files, "unknown")
            if keep_folder:
                # ⚠⚠ Read here, not by the caller: `index_repo` downloads for
                # minutes, and an `index_folder` that recorded a clone meanwhile
                # lost it, so nothing compared the index with that clone.
                recorded = self._read_meta(conn)
                folder = recorded.get("source_root") or ""
                index.source_root = folder if folder and os.path.isdir(folder) else ""
                index.git_root = (recorded.get("git_root") or "") if index.source_root else ""
                # The folders indexed below it: the check names their runs too.
                nested = [r for r in _safe_json_load_list(recorded.get("source_roots") or "[]") if r]
                index.source_roots = ["", *nested] if nested and index.source_root else []
                index.racket_config_digest = _racket_config_digest_for(index.source_root, index.languages)
                index.racket_reader_generation = _racket_reader_generation_for(index.source_root, index.languages)
            if newer:
                empty_index(conn)
            conn.execute("DELETE FROM symbols")
            conn.execute("DELETE FROM files")
            # Keep embedding metadata beside retained live vectors (#522).
            # An eligible publication may prune unreferenced vector rows below;
            # its metadata and live values still survive that same transaction.
            conn.execute(
                "DELETE FROM meta WHERE substr(key, 1, ?) != ?",
                (len(_EMBED_META_PREFIX), _EMBED_META_PREFIX),
            )

            self._write_meta(conn, index)
            if github is not None:
                conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (_GITHUB_WRITES, github))
            _bump_content_generation(conn)

            # Insert symbols
            conn.executemany(
                "INSERT INTO symbols (id, file, name, kind, signature, summary, "
                "docstring, line, end_line, byte_offset, byte_length, parent, "
                "qualified_name, language, decorators, keywords, content_hash, "
                "ecosystem_context, data, cyclomatic, max_nesting, param_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [self._symbol_to_row(s) for s in symbols],
            )

            # Insert files (batch via executemany)
            conn.executemany(
                "INSERT OR REPLACE INTO files (path, hash, mtime_ns, language, "
                "summary, blob_sha, imports, size_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        fp,
                        file_hashes.get(fp, ""),
                        (file_mtimes or {}).get(fp),
                        (file_languages or {}).get(fp, ""),
                        (file_summaries or {}).get(fp, ""),
                        (file_blob_shas or {}).get(fp, ""),
                        json.dumps(written_imports((imports or {}).get(fp, []))),
                        file_sizes.get(fp),
                    )
                    for fp in normalized_source_files
                ],
            )

            from . import bm25_stats

            # The BM25 statistics are computed by the first search and written
            # back (bm25_stats.flush_pending), not here: computing them at every
            # full save made a full index slower (v1.108.423, #1343) for an index
            # that may never be searched. Clearing keeps a row from outliving the
            # symbols it was computed from.
            bm25_stats.clear_in_txn(conn)

            # Per-file token counts are taken when a call first credits a file
            # (storage/token_counts.py); a save only drops counts for content
            # no indexed file holds.
            from . import token_counts

            token_counts.prune(conn)

            from .embedding_store import EmbeddingStore

            embeddings = EmbeddingStore(db_path)
            pruned_embeddings = embeddings.prune_unreferenced(conn) if prune_embeddings else 0

            # The meta this save wrote, read in its own transaction, so the
            # pre-warmed entry records the content generation it holds (L-343).
            saved_meta = self._read_meta(conn)
            held = self._hold_back(conn, raw_files)
            conn.commit()
        finally:
            conn.close()

        if pruned_embeddings:
            embeddings._invalidate_matrix()

        content_dir = self._content_dir(owner, name)
        self._write_content(content_dir, raw_files)
        from . import text_filter as _text_filter

        _text_filter.record(content_dir, raw_files.items())
        self._settle(db_path, held)

        # Pre-warm cache so the next load_index() is instant
        # Use safe_name to match the key used by load_index's _cache_get
        safe_name = self._safe_repo_component(name, "name")
        # Touch .db mtime BEFORE caching so the cached mtime matches what
        # cross-process readers will see via _db_mtime_ns().
        try:
            os.utime(db_path)
        except OSError:
            pass  # best-effort cross-process hint
        _cache_put(owner, safe_name, _db_mtime_ns(db_path), index, meta=_meta_the_index_holds(index, saved_meta))
        if publication_stats is not None:
            publication_stats["embeddings_reclaimed"] = pruned_embeddings
        return index

    def load_index(self, owner: str, name: str, branch: str = "") -> Optional["CodeIndex"]:
        """Load index from SQLite, constructing a CodeIndex dataclass.

        When branch is non-empty and a branch delta exists, the base index
        is composed with the delta to produce a branch-specific view.
        When branch is empty, loads the base index as before.
        """
        _ensure_index_store_deps()
        # Sanitize name so "my project (v2)" maps to the same .db as save_index
        safe_name = self._safe_repo_component(name, "name")
        try:
            db_path = self._db_path(owner, safe_name)
        except IndexIdentityConflict as e:
            # Never serve another repository's index under this name.
            logger.warning("%s", e)
            return None
        if not db_path.exists():
            return None

        # Check in-memory cache (mirrors old @lru_cache on JSON load).
        # Stat only when the key is present — avoids a syscall on cold starts.
        key = (owner, safe_name, branch)
        with _cache_lock:
            _has_key = key in _index_cache
        if _has_key:
            try:
                mtime_ns = _db_mtime_ns(db_path)
            except OSError:
                return None  # file was deleted between exists() and stat()
            cached = _cache_get(owner, safe_name, mtime_ns, branch)
            if cached is not None:
                return _stamp_load_provenance(cached, db_path, mtime_ns)
            kept = _revalidate_cached(owner, safe_name, branch, db_path)
            if kept is not None:
                return _stamp_load_provenance(kept[0], db_path, kept[1])

        # Single-flight cold hydration (#370): concurrent cold callers against
        # the same repo serialize here — one reads the rows and builds the
        # CodeIndex, the rest wake up, re-check the cache, and take the
        # freshly cached object instead of duplicating the whole load.
        with _load_lock_for(key):
            try:
                mtime_ns = _db_mtime_ns(db_path)
            except OSError:
                return None  # file was deleted while waiting on the lock
            cached = _cache_get(owner, safe_name, mtime_ns, branch)
            if cached is not None:
                return _stamp_load_provenance(cached, db_path, mtime_ns)

            # The copy another process's write made stale: its symbols' token
            # bags are carried to the reload where nothing they are built from
            # changed, so the next search re-tokenizes only what did.
            with _cache_lock:
                _stale = _index_cache.get(key)
            stale_index = _stale.code_index if _stale is not None else None

            try:
                conn = self._connect(db_path)
                try:
                    # One read transaction: the meta rows recorded on the cache
                    # entry describe exactly the symbols and files read with
                    # them. Three autocommit reads could pair a newer
                    # content_generation with older rows, and that entry would
                    # then be kept across every later write (`_revalidate_cached`).
                    # An early return ends it by closing the connection.
                    conn.execute("BEGIN")
                    meta = self._read_meta(conn)
                    if not meta:
                        return None
                    if _meta_names_other_repo(meta, owner, name):
                        # Never serve another repository's index under this
                        # name. Not cached, so the refusal repeats each call.
                        logger.warning(
                            "Index slot for %s/%s holds %s; not serving it",
                            owner, name, meta.get("repo"),
                        )
                        return None

                    try:
                        stored_version = int(meta.get("index_version", "0"))
                    except (TypeError, ValueError):
                        logger.warning("Corrupt index version for %s/%s", owner, name)
                        return None
                    if stored_version > cast(int, _INDEX_VERSION):
                        logger.warning("Index version %d > current %d for %s/%s", stored_version, _INDEX_VERSION, owner, name)
                        return None
                    if any_row_leaves(conn):
                        logger.warning(
                            "The index of %s/%s holds a file path that leads out of the "
                            "project (a network path); not serving it. Index it again.",
                            owner, name,
                        )
                        return None

                    symbol_rows = conn.execute("SELECT * FROM symbols").fetchall()
                    file_rows = conn.execute("SELECT * FROM files").fetchall()
                    # The snapshot is complete; end it before the build, so a
                    # long hydration never pins the WAL against a checkpoint.
                    conn.execute("COMMIT")

                    index = self._build_index_from_rows(meta, symbol_rows, file_rows, owner, name)
                    if stale_index is not None:
                        try:
                            _carry_bm25_tokens(stale_index, index)
                        except Exception:  # never fail a load over an optimisation
                            logger.debug("Token carry on reload failed", exc_info=True)

                    # Warn if call references were not migrated (v7→v8 case)
                    if meta.get("call_refs_missing") == "1":
                        logger.warning(
                            "Index %s/%s was migrated from v7 which did not store call references. "
                            "get_call_hierarchy and get_impact_preview will use text heuristics. "
                            "Run 'jcodemunch-mcp index-folder' to re-index for AST-based call graphs.",
                            owner, name,
                        )
                finally:
                    conn.close()
            except sqlite3.DatabaseError:
                # A corrupt DB must not raise a raw traceback out of a retrieval
                # tool (audit V9b). Return None; callers routed through
                # load_repo_index_or_error then fall through to inspect_index, which
                # reports sqlite_corrupt + a re-index hint. Mirrors inspect_index's
                # own DatabaseError guard.
                logger.debug("Corrupt SQLite index at %s; treating as unloadable", db_path, exc_info=True)
                return None

            # If a branch is requested, compose the delta on top of the base
            if branch:
                delta = self.load_branch_delta(owner, name, branch)
                if delta is not None:
                    # Check if delta is stale (base has been re-indexed since delta was created)
                    if delta.get("base_head") and delta["base_head"] != index.git_head:
                        logger.warning(
                            "Branch delta for '%s' on %s/%s is stale "
                            "(base_head %s != current %s). Delta will be applied but may be inaccurate. "
                            "Re-run index_folder on the branch to refresh.",
                            branch, owner, name,
                            delta["base_head"][:8], (index.git_head or "")[:8],
                        )
                    index = self.compose_branch_index(index, branch, delta)

            # Key the entry at the stamp sampled BEFORE the read, never a
            # re-stat after it (L-342). A commit by another process while the
            # read transaction was open moves the stamp, and a re-stat cached
            # this older snapshot under the newer stamp, so the write stayed
            # hidden until the next one. Keyed at `mtime_ns`, a move during the
            # read makes the next call miss. One that changed nothing (a
            # checkpoint) is re-keyed by `_revalidate_cached` from a meta read
            # for a base index with a content generation; a branch view, or an
            # index without one, reloads once.
            _cache_put(
                owner, safe_name, mtime_ns, index, branch,
                meta=None if branch else meta,
            )
            return _stamp_load_provenance(index, db_path, mtime_ns)

    # ── Selective read path (#398 Arc 2) ─────────────────────────────

    #: Chunk size for `id IN (...)`. SQLITE_MAX_VARIABLE_NUMBER is 32766 on
    #: modern builds and 999 on older ones; 900 clears the floor with headroom.
    _SELECT_CHUNK = 900

    def open_selective(
        self,
        owner: str,
        name: str,
        *,
        symbol_ids: Optional[list] = None,
        files: Optional[list] = None,
        branch: str = "",
    ):
        """One read transaction: repo + file metadata, plus only named symbols.

        Returns a ``SelectiveIndexView`` or ``None``. ``None`` means *use
        ``load_index``* — it is never an absence claim about the repository, and
        every caller must treat it as "take the ordinary path".

        ⚠ **A non-empty branch always returns None.** A branch view is
        ``load_index`` composed with a delta, including the staleness warning
        when the base moved underneath it. Reproducing that against a partial row
        set would change branch behaviour, which the close condition forbids.
        Promotion is the honest answer, and it is one line rather than a second
        implementation of delta composition.

        ⚠ No read here uses ``immutable=1``; see ``storage/selective.py``.
        """
        _ensure_index_store_deps()
        if branch:
            return None
        safe_name = self._safe_repo_component(name, "name")
        try:
            db_path = self._db_path(owner, safe_name)
        except IndexIdentityConflict:
            return None  # load_index refuses it, and says why
        if not db_path.exists():
            return None

        # A cached full index already answers everything, exactly, for free.
        # Paying for a second (narrower) read would be strictly worse.
        try:
            mtime_ns = _db_mtime_ns(db_path)
        except OSError:
            return None
        cached = _cache_get(owner, safe_name, mtime_ns, branch)
        if cached is not None:
            return _stamp_load_provenance(cached, db_path, mtime_ns)

        from .generation import connect_readonly
        from .selective import SelectiveIndexView

        try:
            conn = connect_readonly(db_path)
        except Exception:
            logger.debug("Selective open failed for %s", db_path, exc_info=True)
            return None
        conn.row_factory = sqlite3.Row
        try:
            # One read transaction, so the meta, files and symbols rows all
            # describe the same generation (Arc 1's consistency guarantee).
            conn.execute("BEGIN")
            try:
                meta = self._read_meta(conn)
                if not meta:
                    return None
                if _meta_names_other_repo(meta, owner, name):
                    return None  # load_index refuses it, and says why
                try:
                    stored_version = int(meta.get("index_version", "0"))
                except (TypeError, ValueError):
                    return None
                if stored_version > cast(int, _INDEX_VERSION):
                    return None
                if any_row_leaves(conn):
                    return None  # load_index refuses it, and says why

                file_rows = conn.execute("SELECT * FROM files").fetchall()

                symbol_rows: list = []
                if symbol_ids:
                    ids = [s for s in dict.fromkeys(symbol_ids) if s]
                    for start in range(0, len(ids), self._SELECT_CHUNK):
                        chunk = ids[start:start + self._SELECT_CHUNK]
                        marks = ",".join("?" * len(chunk))
                        symbol_rows.extend(
                            conn.execute(
                                f"SELECT * FROM symbols WHERE id IN ({marks})", chunk
                            ).fetchall()
                        )
                if files:
                    paths = [f for f in dict.fromkeys(files) if f]
                    for start in range(0, len(paths), self._SELECT_CHUNK):
                        chunk = paths[start:start + self._SELECT_CHUNK]
                        marks = ",".join("?" * len(chunk))
                        symbol_rows.extend(
                            conn.execute(
                                f"SELECT * FROM symbols WHERE file IN ({marks})", chunk
                            ).fetchall()
                        )
                deferred_imports: list = []
                partial = self._build_index_from_rows(
                    meta, symbol_rows, file_rows, owner, name,
                    defer_imports_into=deferred_imports,
                )
            finally:
                conn.rollback()
        except sqlite3.DatabaseError:
            logger.debug("Corrupt SQLite index at %s during selective open",
                         db_path, exc_info=True)
            return None
        finally:
            conn.close()

        view = SelectiveIndexView(
            partial,
            promote=lambda: self.load_index(owner, name, branch),
            fetch_symbol=lambda sid: self._fetch_symbol_row(db_path, sid),
            generation=meta.get("indexed_at") or None,
            imports_loader=deferred_imports[0] if deferred_imports else None,
        )
        return _stamp_load_provenance(view, db_path, mtime_ns)

    def read_file_symbols(self, owner: str, name: str, files: list):
        """``(indexed_at, mtime_ns, symbol dicts)`` for the named files, or None.

        One read transaction over the meta and symbol rows only, so a caller
        that already holds the file list (a selective view) gets the matched
        files' symbols without decoding every file row again: ``open_selective``
        with ``files=`` reads and decodes the whole files table again. The mtime is sampled before the transaction, as
        ``open_selective`` samples it, so the two compare like for like.
        ``None`` means take another path, never an absence.
        """
        _ensure_index_store_deps()
        safe_name = self._safe_repo_component(name, "name")
        try:
            db_path = self._db_path(owner, safe_name)
        except IndexIdentityConflict:
            return None
        if not db_path.exists():
            return None
        try:
            mtime_ns = _db_mtime_ns(db_path)
        except OSError:
            return None
        from .generation import connect_readonly

        try:
            conn = connect_readonly(db_path)
        except Exception:
            logger.debug("File-symbols read failed for %s", db_path, exc_info=True)
            return None
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN")
            try:
                meta = self._read_meta(conn)
                if not meta or _meta_names_other_repo(meta, owner, name):
                    return None
                rows: list = []
                paths = [f for f in dict.fromkeys(files) if f]
                for start in range(0, len(paths), self._SELECT_CHUNK):
                    chunk = paths[start:start + self._SELECT_CHUNK]
                    marks = ",".join("?" * len(chunk))
                    rows.extend(
                        conn.execute(
                            f"SELECT * FROM symbols WHERE file IN ({marks})", chunk
                        ).fetchall()
                    )
                symbols = [self._row_to_symbol_dict(r) for r in rows]
            finally:
                conn.rollback()
        except sqlite3.DatabaseError:
            logger.debug("Corrupt SQLite index at %s during file-symbols read",
                         db_path, exc_info=True)
            return None
        finally:
            conn.close()
        return meta.get("indexed_at") or None, int(mtime_ns), symbols

    def _fetch_symbol_row(self, db_path: Path, symbol_id: str) -> Optional[dict]:
        """One symbol row, read-only. Raises so the caller can promote.

        Deliberately NOT ``get_symbol_by_id``: that opens through ``_connect``,
        which runs PRAGMA and CREATE-TABLE on every connection and therefore
        moves the database mtime on a pure read — the v1.108.185 defect.
        """
        from .generation import connect_readonly

        conn = connect_readonly(db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM symbols WHERE id = ?", (symbol_id,)
            ).fetchone()
            return self._row_to_symbol_dict(row) if row is not None else None
        finally:
            conn.close()

    def inspect_index(self, owner: str, name: str, branch: str = ""):
        """Check SQLite index presence and compatibility without loading rows."""
        _ensure_index_store_deps()
        from .index_store import IndexLoadStatus

        safe_name = self._safe_repo_component(name, "name")
        repo_id = f"{owner}/{safe_name}"
        try:
            db_path = self._db_path(owner, safe_name)
        except IndexIdentityConflict as e:
            # Present, but another repository's: not loadable under this name,
            # and the four runtime tools that gate on this status stop here.
            return IndexLoadStatus(
                repo=repo_id,
                owner=owner,
                name=safe_name,
                backend="sqlite",
                index_present=False,
                loadable=False,
                status="identity_conflict",
                load_error=str(e),
                hint="This repository cannot be indexed beside the one already in this slot.",
            )
        if not db_path.exists():
            return IndexLoadStatus(
                repo=repo_id,
                owner=owner,
                name=safe_name,
                backend="none",
                index_present=False,
                loadable=False,
                status="missing",
                load_error="missing",
                hint="Call index_folder to index this repository.",
            )

        try:
            # ⚠ Read-only (L-144): inspecting is a read, and `_connect` would
            # create the schema in whatever file sits at this name.
            conn = self._open_read(db_path)
            try:
                has_meta = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
                meta = self._read_meta(conn) if has_meta else {}
                if not meta:
                    return IndexLoadStatus(
                        repo=repo_id,
                        owner=owner,
                        name=safe_name,
                        backend="sqlite",
                        index_present=True,
                        loadable=False,
                        status="sqlite_missing_meta",
                        load_error="sqlite_missing_meta",
                        hint="Re-index this repository to rebuild missing SQLite metadata.",
                    )

                try:
                    stored_version = int(meta.get("index_version", "0"))
                except (TypeError, ValueError):
                    return IndexLoadStatus(
                        repo=meta.get("repo", repo_id),
                        owner=owner,
                        name=safe_name,
                        backend="sqlite",
                        index_present=True,
                        loadable=False,
                        status="sqlite_corrupt",
                        load_error="sqlite_corrupt",
                        hint="Re-index this repository to rebuild corrupt SQLite metadata.",
                        indexed_at=meta.get("indexed_at", ""),
                        display_name=meta.get("display_name", ""),
                        source_root=meta.get("source_root", ""),
                    )

                symbol_count = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
                file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                try:
                    languages = json.loads(meta.get("languages", "{}"))
                except (TypeError, json.JSONDecodeError):
                    logger.warning("Corrupted languages JSON in metadata, defaulting to empty")
                    languages = {}
                base_kwargs = {
                    "repo": meta.get("repo", repo_id),
                    "owner": owner,
                    "name": safe_name,
                    "backend": "sqlite",
                    "index_present": True,
                    "indexed_at": meta.get("indexed_at", ""),
                    "symbol_count": symbol_count,
                    "file_count": file_count,
                    "languages": languages,
                    "index_version": stored_version,
                    "git_head": meta.get("git_head", ""),
                    "display_name": meta.get("display_name", ""),
                    "source_root": meta.get("source_root", ""),
                }
                if stored_version > cast(int, _INDEX_VERSION):
                    return IndexLoadStatus(
                        **base_kwargs,
                        loadable=False,
                        status="sqlite_future_version",
                        load_error="sqlite_future_version",
                        hint=newer_format_message(stored_version, cast(int, _INDEX_VERSION)),
                    )
                return IndexLoadStatus(
                    **base_kwargs,
                    loadable=True,
                    status="loadable",
                )
            finally:
                conn.close()
        except sqlite3.DatabaseError:
            logger.debug("Failed to inspect SQLite index: %s", db_path, exc_info=True)
            return IndexLoadStatus(
                repo=repo_id,
                owner=owner,
                name=safe_name,
                backend="sqlite",
                index_present=True,
                loadable=False,
                status="sqlite_corrupt",
                load_error="sqlite_corrupt",
                hint="Re-index this repository to rebuild the corrupt SQLite index.",
            )

    def has_index(self, owner: str, name: str) -> bool:
        """Return True if a .db file exists for this repo. Another repository's
        index in this slot is not this repository's: False."""
        safe_name = self._safe_repo_component(name, "name")
        try:
            return self._db_path(owner, safe_name).exists()
        except IndexIdentityConflict:
            return False

    def incremental_save(
        self,
        owner: str,
        name: str,
        changed_files: list[str],
        new_files: list[str],
        deleted_files: list[str],
        new_symbols: list[Symbol],
        raw_files: dict[str, str],
        languages: Optional[dict[str, int]] = None,
        git_head: str = "",
        file_summaries: Optional[dict[str, str]] = None,
        file_languages: Optional[dict[str, str]] = None,
        imports: Optional[dict[str, list[dict]]] = None,
        context_metadata: Optional[dict] = None,
        file_blob_shas: Optional[dict[str, str]] = None,
        file_hashes: Optional[dict[str, str]] = None,
        file_mtimes: Optional[dict[str, int]] = None,
        package_names: Optional[list[str]] = None,
        file_cap_status: Optional[dict] = None,
        prune_embeddings: bool = False,
        publication_stats: Optional[dict[str, int]] = None,
        github_writes: Any = ...,
    ) -> Optional["CodeIndex"]:
        """Incrementally update an existing index (delta write).

        v1.108.105: serialised against concurrent writers via the ``indexwrite``
        lock, mirroring save_index (audit V9). A watcher delta and a manual full
        reindex from another process both touch the same .db; without the lock
        their DELETE/INSERT batches can interleave and corrupt the index.

        ``prune_embeddings`` grants snapshot cleanup only when the caller has
        established complete full-root coverage before this publication.
        ``github_writes``: as for :meth:`save_index`; left out, it is not compared.
        """
        if publication_stats is not None:
            publication_stats["embeddings_reclaimed"] = 0
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return None

        from . import process_locks
        lock_target = f"{owner}/{name}"
        storage_root = str(self.base_path)
        with process_locks.held(
            "indexwrite", lock_target, storage_root, wait_seconds=60.0
        ) as got_lock:
            if not got_lock:
                detail = process_locks.current_holder_diagnostic(
                    "indexwrite", lock_target, storage_root,
                )
                raise RuntimeError(
                    f"Could not acquire index-write lock for {lock_target} "
                    f"after 60s{detail}"
                )
            saved = self._incremental_save_locked(
                owner, name, changed_files, new_files, deleted_files,
                new_symbols, raw_files, languages, git_head, file_summaries,
                file_languages, imports, context_metadata, file_blob_shas,
                file_hashes, file_mtimes, package_names, file_cap_status,
                prune_embeddings, publication_stats, github_writes,
            )
        _evict_result_cache(owner, name)
        return saved

    def newer_format_error(self, owner: str, name: str) -> Optional[str]:
        """What to say when this version may not write the index, else None.

        For a caller about to do work whose save would be refused. Each save
        asks again in its own transaction, which is what protects the index.
        """
        db_path = self._db_path(owner, name)
        if not db_path.is_file():
            return None
        from .generation import connect_readonly

        try:
            conn = connect_readonly(db_path)
            try:
                newer = newer_format(conn)
            finally:
                conn.close()
        except sqlite3.Error:
            logger.debug("index format of %s not read", db_path, exc_info=True)
            return None
        return newer_format_message(*newer) if newer is not None else None

    def db_stamp(self, owner: str, name: str) -> Optional[int]:
        """Moves with every write to the index; None when there is no index."""
        db_path = self._db_path(owner, name)
        try:
            return _db_mtime_ns(db_path)
        except OSError:
            return None

    def github_writes(self, owner: str, name: str) -> Optional[str]:
        """Changes at every `index_repo` save; None for an index without one.

        A full `index_folder` run stores the files' text first and the rows at
        the end. ⚠⚠ Read under the write lock: `index_repo` too stores text
        after it commits this value, and a run that began in between would hold
        the new value over text that is still being replaced.
        """
        db_path = self._db_path(owner, name)
        if not db_path.is_file():
            return None
        from . import process_locks
        from .generation import connect_readonly

        def read() -> Optional[str]:
            conn = connect_readonly(db_path)
            try:
                row = conn.execute("SELECT value FROM meta WHERE key = ?", (_GITHUB_WRITES,)).fetchone()
            except sqlite3.OperationalError:  # no table yet: another process is making it
                logger.debug("github_writes: %s not readable yet", db_path, exc_info=True)
                return None
            finally:
                conn.close()
            return row[0] if row is not None else None

        if read() is None:
            return None
        lock_target, storage_root = f"{owner}/{name}", str(self.base_path)
        with process_locks.held("indexwrite", lock_target, storage_root, wait_seconds=60.0) as got_lock:
            if not got_lock:
                detail = process_locks.current_holder_diagnostic("indexwrite", lock_target, storage_root)
                raise RuntimeError(f"Could not acquire index-write lock for {lock_target} after 60s{detail}")
            return read()

    def record_folder(self, owner: str, name: str, folder: str, git_root: str) -> bool:
        """Say which folder an index without one is of. True when written.

        ⚠⚠ Never moves an index that names a folder already. Raises when the
        row cannot be written: the caller must not go on over an index that no
        check compares with the disk.
        """
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return False
        from . import process_locks

        lock_target, storage_root = f"{owner}/{name}", str(self.base_path)
        with process_locks.held("indexwrite", lock_target, storage_root, wait_seconds=60.0) as got_lock:
            if not got_lock:
                detail = process_locks.current_holder_diagnostic("indexwrite", lock_target, storage_root)
                raise RuntimeError(f"Could not acquire index-write lock for {lock_target} after 60s{detail}")
            conn = self._connect(db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                refuse_newer_format(conn)
                if self._read_meta(conn).get("source_root"):
                    return False
                conn.executemany(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    [("source_root", folder), ("git_root", git_root)],
                )
                conn.commit()
            finally:
                conn.close()
            _cache_evict(owner, name)
        _evict_result_cache(owner, name)
        return True

    def update_symbol_summaries(
        self, owner: str, name: str, summaries: dict[str, tuple[str, str]]
    ) -> int:
        """Write new summaries for existing symbols and touch nothing else.

        #1161: a summary refresh went through `incremental_save`, which
        rewrites whole symbol rows from Symbol objects, and every field the
        caller had not rebuilt (`cyclomatic`, `max_nesting`, `param_count`,
        and `call_references` in `data`) was stored as NULL. An UPDATE of the
        one column cannot clobber the others.

        `summaries` maps a symbol id to `(summary, content_hash)`, the hash
        of the body the summary was written from. A row whose hash no longer
        matches (a re-index changed the body while the summaries were being
        made) or whose id is gone is skipped. Returns the rows written.
        """
        db_path = self._db_path(owner, name)
        if not db_path.exists() or not summaries:
            return 0

        from . import process_locks
        lock_target = f"{owner}/{name}"
        storage_root = str(self.base_path)
        with process_locks.held(
            "indexwrite", lock_target, storage_root, wait_seconds=60.0
        ) as got_lock:
            if not got_lock:
                detail = process_locks.current_holder_diagnostic(
                    "indexwrite", lock_target, storage_root,
                )
                raise RuntimeError(
                    f"Could not acquire index-write lock for {lock_target} "
                    f"after 60s{detail}"
                )
            # The .db as it stood before this write, sampled under `indexwrite`
            # (the symbol writers take it; `set_coverage`,
            # `stamp_parser_generation` and `heal_pack_index_paths` do not,
            # LEDGER L-230) and BEFORE connecting, because
            # opening a connection creates the -wal sidecar and moved the very
            # mtime compared: the cache may be patched only if it was loaded at
            # exactly this state (review of L-227, round 2). An empty -wal no
            # longer counts (`generation.committed_wal_stat`), and sampling
            # first still costs nothing.
            pre_mtime_ns = _db_mtime_ns(db_path)
            conn = self._connect(db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                refuse_newer_format(conn)
                row = conn.execute("SELECT value FROM meta WHERE key = 'repo'").fetchone()
                if row is not None and _meta_names_other_repo({"repo": row[0]}, owner, name):
                    raise IndexIdentityConflict(f"{owner}/{name}", row[0])
                changed = 0
                written: dict[str, str] = {}
                # Advance the summary generation in the same transaction, so
                # every process's next load carries a new value and a cache
                # key holding it misses (L-228). A counter, not a timestamp:
                # two writes in one clock tick must still differ.
                gen_row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'summaries_generation'"
                ).fetchone()
                try:
                    generation = int(gen_row[0]) + 1 if gen_row is not None else 1
                except (TypeError, ValueError):
                    generation = 1
                for sid, (summary, content_hash) in summaries.items():
                    cur = conn.execute(
                        "UPDATE symbols SET summary = ? WHERE id = ? "
                        "AND COALESCE(content_hash, '') = COALESCE(?, '')",
                        (summary, sid, content_hash),
                    )
                    if cur.rowcount:
                        changed += cur.rowcount
                        written[sid] = summary
                if changed:
                    _bump_content_generation(conn)
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('summaries_generation', ?)",
                        (str(generation),),
                    )
                    # A summary is tokenized, so the stored BM25 statistics
                    # describe the old text (#1343).
                    from . import bm25_stats

                    bm25_stats.clear_in_txn(conn)
                conn.commit()
            finally:
                conn.close()
            # The in-process index cache holds the old summaries. Patch the
            # warm entry with the rows written instead of evicting it: the
            # deferred summary thread calls this after every watched edit, and
            # an eviction handed the next query a full reload that the
            # whole-row save it replaced had avoided (review of L-227; the #370
            # cold-hydration cost). Still under `indexwrite`, so no symbol
            # writer in any process can move the .db between the write and the
            # re-key. The three meta writers named above can, so the patch
            # reads their keys back from the .db (L-230).
            self._patch_cached_summaries(
                owner, name, db_path, written, generation if changed else None, pre_mtime_ns
            )
        # The index's identity (`indexed_at`) did not move, so a result cache
        # keyed on it would keep serving the old summaries (L-226).
        if changed:
            from . import write_listeners

            write_listeners.notify(owner, name)
        return changed

    def _patch_cached_summaries(
        self,
        owner: str,
        name: str,
        db_path: Path,
        written: dict[str, str],
        generation: Optional[int],
        pre_mtime_ns: int,
    ) -> None:
        """Re-put the warm base index with `written` summaries; evict when it cannot.

        Called under `indexwrite`. Nothing written: the entry stays, because
        the .db did not change. The cached entry is patched only if it was
        loaded at `pre_mtime_ns`, the .db's state just before this write;
        otherwise another writer moved the .db since this process loaded it,
        and re-keying the old entry at the new mtime would hide that write, so
        it is evicted (the gate `incremental_save` applies to its own patch).
        A patch builds a NEW CodeIndex (readers holding the old object keep a
        consistent snapshot) with the written symbols copied with their summary
        and without their BM25 bags, keyed at the .db's new mtime. Branch
        entries and any failure evict, which is never wrong, only slower.
        """
        import dataclasses

        safe_name = self._safe_repo_component(name, "name")
        if not written:
            return
        try:
            with _cache_lock:
                entry = _index_cache.get((owner, safe_name, ""))
            if entry is None or entry.mtime_ns != pre_mtime_ns:
                _cache_evict(owner, safe_name)
                return
            # Three meta writers do not take `indexwrite` (L-230), so one in
            # another process can commit after `pre_mtime_ns` and its change
            # would be re-keyed under the old value: `coverage` gates absence
            # claims (#566). Read their keys from the .db as it stands now and
            # carry them, the way `incremental_save`'s own patch refreshes
            # `coverage`; if the .db moves during the read, evict instead.
            meta = _read_unlocked_meta(db_path)
            if meta is None:
                _cache_evict(owner, safe_name)
                return
            mtime_ns = meta["_mtime_ns"]
            old = entry.code_index
            # `heal_pack_index_paths` clears the two roots; the cached values
            # are remapped, so only the clearing can be compared.
            for key in ("source_root", "git_root"):
                if not (meta.get(key) or "") and (getattr(old, key, "") or ""):
                    _cache_evict(owner, safe_name)
                    return
            bm25 = {"_tokens", "_tf", "_dl"}
            symbols = [
                {**{k: v for k, v in s.items() if k not in bm25}, "summary": written[s["id"]]}
                if s.get("id") in written
                else s
                for s in old.symbols
            ]
            patched = dataclasses.replace(old, symbols=symbols)
            if generation is not None:
                patched.summaries_generation = str(generation)
            if "coverage" in meta:
                patched.coverage = json.loads(meta["coverage"] or "{}") or {}
            if "file_cap_status" in meta:
                patched.file_cap_status = json.loads(meta["file_cap_status"] or "{}") or {}
            if meta.get("parser_generation"):
                patched.parser_generation = int(meta["parser_generation"])
            _stamp_load_provenance(patched, db_path, mtime_ns)
            _cache_evict(owner, safe_name)
            _cache_put(owner, safe_name, mtime_ns, patched)
        except Exception:  # noqa: BLE001
            logger.debug("Could not patch the cached index after a summary write", exc_info=True)
            _cache_evict(owner, safe_name)

    def _incremental_save_locked(
        self,
        owner: str,
        name: str,
        changed_files: list[str],
        new_files: list[str],
        deleted_files: list[str],
        new_symbols: list[Symbol],
        raw_files: dict[str, str],
        languages: Optional[dict[str, int]] = None,
        git_head: str = "",
        file_summaries: Optional[dict[str, str]] = None,
        file_languages: Optional[dict[str, str]] = None,
        imports: Optional[dict[str, list[dict]]] = None,
        context_metadata: Optional[dict] = None,
        file_blob_shas: Optional[dict[str, str]] = None,
        file_hashes: Optional[dict[str, str]] = None,
        file_mtimes: Optional[dict[str, int]] = None,
        package_names: Optional[list[str]] = None,
        file_cap_status: Optional[dict] = None,
        prune_embeddings: bool = False,
        publication_stats: Optional[dict[str, int]] = None,
        github_writes: Any = ...,
    ) -> Optional["CodeIndex"]:
        """Inner body of incremental_save; runs under the indexwrite lock."""
        _refuse_paths_that_leave(changed_files, new_files, raw_files)
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return None

        # Grab old CodeIndex from cache BEFORE DB write changes mtime.
        # Used below to carry forward cached _tokens for unchanged symbols.
        safe_name = self._safe_repo_component(name, "name")
        old_index = None
        try:
            old_mtime = _db_mtime_ns(db_path)
            old_index = _cache_get(owner, safe_name, old_mtime)
        except OSError:
            pass
        # A miss above means another process wrote since this one loaded. The
        # copy it made stale is still in the cache, and its token bags are good
        # for every symbol whose inputs did not change.
        stale_index = None
        if old_index is None:
            with _cache_lock:
                _stale = _index_cache.get((owner, safe_name, ""))
            stale_index = _stale.code_index if _stale is not None else None

        conn = self._connect(db_path)
        try:
            # Per-file write lock, then the stored identity: see save_index.
            conn.execute("BEGIN IMMEDIATE")
            refuse_newer_format(conn)
            row = conn.execute("SELECT value FROM meta WHERE key = 'repo'").fetchone()
            if row is not None and _meta_names_other_repo({"repo": row[0]}, owner, name):
                raise IndexIdentityConflict(f"{owner}/{name}", row[0])

            # A delta re-reads some files, so it cannot end what only a full
            # pass computes: a provider cut (L-190), the framework profile and
            # its entry points, the LSP call-graph edges (L-442). The caller's
            # dict REPLACES the stored one, and every delta writer (`index_file`,
            # the watcher, `index_folder`'s incremental passes) builds its dict
            # from the providers that ran on the delta. So each full-pass key
            # the caller does not send is carried from the stored dict, here,
            # for every writer. Provider keys are still replaced: a provider
            # that ran and found nothing must clear its stale output.
            if context_metadata is not None and any(k not in context_metadata for k in FULL_PASS_METADATA_KEYS):
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'context_metadata'"
                ).fetchone()
                try:
                    stored = json.loads(row["value"]) if row else {}
                except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
                    logger.debug("incremental_save: unreadable stored context_metadata", exc_info=True)
                    stored = {}
                if not isinstance(stored, dict):
                    stored = {}
                carried = {
                    k: stored[k] for k in FULL_PASS_METADATA_KEYS
                    if k not in context_metadata and stored.get(k)
                }
                if carried:
                    context_metadata = {**context_metadata, **carried}

            _bump_content_generation(conn)

            from_github = file_blob_shas is not None
            if not from_github and github_writes is not ...:
                written = conn.execute("SELECT value FROM meta WHERE key = ?", (_GITHUB_WRITES,)).fetchone()
                if (written[0] if written is not None else None) != github_writes:
                    # ⚠⚠ `index_repo` saved during this run, and may have put
                    # symbols of its own beside those this save writes.
                    file_blob_shas = dict.fromkeys([*changed_files, *new_files], "unknown")

            # The stored BM25 statistics describe the symbols as they were;
            # cleared in this transaction, refilled by the next search (#1343).
            from . import bm25_stats

            bm25_stats.clear_in_txn(conn)

            # Delete symbols for changed + deleted files
            files_to_remove: set[str] = set(deleted_files) | set(changed_files)
            if files_to_remove:
                placeholders = ",".join("?" * len(files_to_remove))
                conn.execute(f"DELETE FROM symbols WHERE file IN ({placeholders})", tuple(files_to_remove))

            # Preserve the existing hash of changed files before replacing them
            preserved: dict[str, dict] = {}
            if changed_files:
                placeholders = ",".join("?" * len(changed_files))
                rows = conn.execute(
                    f"SELECT path, hash FROM files WHERE path IN ({placeholders})",
                    changed_files,
                ).fetchall()
                for r in rows:
                    preserved[r["path"]] = {"hash": r["hash"] or ""}

            # Delete file records for deleted files
            if deleted_files:
                placeholders = ",".join("?" * len(deleted_files))
                conn.execute(f"DELETE FROM files WHERE path IN ({placeholders})", deleted_files)

            # Insert new symbols
            if new_symbols:
                conn.executemany(
                    "INSERT OR REPLACE INTO symbols (id, file, name, kind, signature, summary, "
                    "docstring, line, end_line, byte_offset, byte_length, parent, "
                    "qualified_name, language, decorators, keywords, content_hash, "
                    "ecosystem_context, data, cyclomatic, max_nesting, param_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [self._symbol_to_row(s) for s in new_symbols],
                )

            # Update file records for changed + new files
            changed_or_new = sorted(set(changed_files) | set(new_files))
            incr_file_sizes = {fp: len(c.encode("utf-8")) for fp, c in raw_files.items()}
            for fp in changed_or_new:
                # Prefer caller-supplied values; fall back to preserved (for changed files)
                # or empty (for truly new files)
                inp_hashes = file_hashes or {}
                inp_mtimes = file_mtimes or {}
                existing = preserved.get(fp, {})
                conn.execute(
                    "INSERT OR REPLACE INTO files (path, hash, mtime_ns, language, "
                    "summary, blob_sha, imports, size_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        fp,
                        inp_hashes.get(fp, existing.get("hash", "")),
                        # ⚠⚠ Never the old row's time: it is that of the text this
                        # one replaces. `index_repo` has no time to give, and a
                        # clone's kept time hid every same-size difference.
                        inp_mtimes.get(fp),
                        (file_languages or {}).get(fp, ""),
                        (file_summaries or {}).get(fp, ""),
                        (file_blob_shas or {}).get(fp, ""),
                        json.dumps(written_imports((imports or {}).get(fp, []))),
                        incr_file_sizes.get(fp),
                    ),
                )

            # Update meta
            if from_github:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (_GITHUB_WRITES, uuid.uuid4().hex)
                )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("indexed_at", datetime.now().isoformat()),
            )
            if git_head:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("git_head", git_head),
                )
            if context_metadata is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("context_metadata", json.dumps(context_metadata)),
                )
            # Refresh the published-package registry entry when the caller
            # recomputed it (e.g. a manifest was added/renamed). Without this a
            # delta write left the old package_names in meta, so cross-repo
            # features saw a stale registry until the next full reindex (audit
            # W7). None = caller didn't recompute → preserve the existing value.
            if package_names is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("package_names", json.dumps(package_names)),
                )
            # Refresh the file-cap truncation status so a re-index that newly
            # hits (or newly clears) the max_folder_files cap is reflected in
            # queries. None = caller didn't recompute → preserve existing (#366).
            if file_cap_status is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("file_cap_status", json.dumps(file_cap_status)),
                )

            # Recompute languages from files table
            lang_rows = conn.execute(
                "SELECT language, COUNT(*) as cnt FROM files WHERE language != '' GROUP BY language"
            ).fetchall()
            computed_langs = {r["language"]: r["cnt"] for r in lang_rows}
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("languages", json.dumps(computed_langs)),
            )

            # Update mtime for files whose mtime changed but content didn't
            # (not in changed_or_new, not deleted — mtime-only drift e.g. `touch file.py`)
            # Without this, the mtime fast-path would never apply for these files on
            # subsequent cycles: old mtime stays in DB → perpetual re-hash.
            mtime_only: list = []
            if file_mtimes:
                changed_or_new_set = set(changed_or_new)
                deleted_set = set(deleted_files)
                mtime_only = [
                    (mt, fp) for fp, mt in file_mtimes.items()
                    if fp not in changed_or_new_set and fp not in deleted_set
                ]
                if mtime_only:
                    conn.executemany("UPDATE files SET mtime_ns = ? WHERE path = ?", mtime_only)

            # Per-file token counts: see storage/token_counts.py (counted on first credit).
            from . import token_counts

            token_counts.prune(conn)

            from .embedding_store import EmbeddingStore

            embeddings = EmbeddingStore(db_path)
            pruned_embeddings = embeddings.prune_unreferenced(conn) if prune_embeddings else 0

            content_dir = self._content_dir(owner, name)
            not_own = self._not_their_own(
                content_dir, dict(conn.execute("SELECT path, hash FROM files").fetchall()), raw_files, deleted_files
            )
            if not_own:
                conn.executemany(
                    "UPDATE files SET hash = '', mtime_ns = NULL WHERE path = ?", [(fp,) for fp in not_own]
                )
                old_index = None  # its copy of those rows is not blank

            # Always read meta (small). Only read all rows when no cached index to patch.
            meta = self._read_meta(conn)
            if old_index is None:
                all_symbol_rows = conn.execute("SELECT * FROM symbols").fetchall()
                all_file_rows = conn.execute("SELECT * FROM files").fetchall()
            else:
                all_symbol_rows = all_file_rows = None  # unused in patch path

            respelled = self._other_spellings(conn, deleted_files, raw_files)
            held = self._hold_back(conn, raw_files)
            conn.commit()
        finally:
            conn.close()

        if pruned_embeddings:
            embeddings._invalidate_matrix()

        # Update content cache
        for fp in deleted_files:
            dead = self._safe_content_path(content_dir, fp)
            if dead and dead.is_file() and not self._still_used(dead, content_dir, respelled.get(fp, ())):
                dead.unlink()
        self._write_content(content_dir, raw_files)
        from . import text_filter as _text_filter

        _text_filter.forget(content_dir, deleted_files)
        _text_filter.record(content_dir, raw_files.items())
        self._settle(db_path, held)

        if old_index is not None:
            # Fast path: patch in-memory — O(delta), no full table read.
            # Retained symbols already carry their BM25 token bags (_tokens/_tf/_dl).
            index = self._patch_index_from_delta(
                old=old_index,
                meta=meta,
                files_to_remove=files_to_remove,
                new_files=new_files,
                changed_files=changed_files,
                new_symbols=new_symbols,
                file_hashes=file_hashes,
                file_mtimes=file_mtimes,
                mtime_only=mtime_only,
                file_languages=file_languages,
                file_summaries=file_summaries,
                file_blob_shas=file_blob_shas,
                imports=imports,
                context_metadata=context_metadata,
                computed_langs=computed_langs,
                file_sizes=incr_file_sizes,
            )
        else:
            # Cold path: build from DB rows (no cached index available)
            index = self._build_index_from_rows(meta, all_symbol_rows, all_file_rows, owner, name)

            # Carry forward BM25 token bags from the stale copy, if one is
            # cached. (The patch path above retains them automatically.)
            if stale_index is not None:
                try:
                    _carry_bm25_tokens(stale_index, index)
                except Exception:  # never fail a save over an optimisation
                    logger.debug("Token carry on incremental save failed", exc_info=True)

        # Keep the returned/cached index consistent with the meta write above.
        # The fast (patch) path carries package_names from the old cached index,
        # so an in-place refresh here is needed; the cold path already rebuilt it
        # from the freshly-written meta, so this is a harmless no-op there.
        if package_names is not None:
            index.package_names = list(package_names)

        # Pre-warm cache so the next load_index() is instant
        # Touch .db mtime BEFORE caching so the cached mtime matches what
        # cross-process readers will see via _db_mtime_ns().
        try:
            os.utime(db_path)
        except OSError:
            pass  # best-effort cross-process hint
        # `meta` was read in this save's transaction after its last write, so
        # the entry records the content generation it holds (L-343).
        _cache_put(owner, safe_name, _db_mtime_ns(db_path), index, meta=_meta_the_index_holds(index, dict(meta)))
        if publication_stats is not None:
            publication_stats["embeddings_reclaimed"] = pruned_embeddings
        return index

    def detect_changes_with_mtimes(
        self,
        owner: str,
        name: str,
        current_mtimes: dict[str, int],
        hash_fn: Callable[[str], str],
    ) -> tuple[list[str], list[str], list[str], dict[str, str], dict[str, int]]:
        """Fast-path change detection using mtimes, falling back to hash.

        Note: Files stored with an empty/NULL hash in the DB are excluded from
        change detection. Since a missing hash means the file was not fully
        indexed (e.g., content was never cached), it is treated as if it does
        not exist in the DB and will be re-indexed as a "new file" on the next
        run. This is safe by design — an unindexed file is indistinguishable
        from a deleted file for the purposes of incremental updates."""
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            # No existing index — all files are new, hash them all.
            hashes: dict[str, str] = {}
            for fp in current_mtimes:
                hashes[fp] = hash_fn(fp)
            return [], list(current_mtimes.keys()), [], hashes, dict(current_mtimes)

        conn = self._connect(db_path)
        try:
            rows = conn.execute("SELECT path, hash, mtime_ns, size_bytes, blob_sha FROM files").fetchall()
        finally:
            conn.close()

        # A file `index_repo` marked is a row to compare or drop, hash or not.
        old_hashes = {r["path"]: r["hash"] for r in rows if r["hash"] or r["blob_sha"]}
        old_mtimes = {r["path"]: r["mtime_ns"] for r in rows if r["mtime_ns"] is not None}
        # ⚠⚠ `index_repo` wrote these: neither their time nor their symbols are
        # shown to be the folder's, and the safety checks refuse while one is
        # left. Read from the folder again, whatever the time or the hash says.
        github = {r["path"] for r in rows if r["blob_sha"]}

        old_set = set(old_hashes.keys())
        new_set = set(current_mtimes.keys())

        new_files = sorted(new_set - old_set)
        deleted_files = sorted(old_set - new_set)

        changed_files: list[str] = []
        computed_hashes: dict[str, str] = {}
        updated_mtimes: dict[str, int] = {}

        # Check files present in both old and new indexes.
        for fp in sorted(old_set & new_set):
            cur_mtime = current_mtimes[fp]
            old_mtime = old_mtimes.get(fp)

            if fp not in github and old_mtime is not None and cur_mtime == old_mtime:
                # mtime unchanged — skip hash, file is unchanged.
                updated_mtimes[fp] = cur_mtime
                continue

            # mtime differs (or no stored mtime) — compute hash to verify.
            h = hash_fn(fp)
            if h != old_hashes[fp] or fp in github:
                changed_files.append(fp)
                computed_hashes[fp] = h
            # Update mtime regardless.
            updated_mtimes[fp] = cur_mtime

        # A file moved over another of the same size and time leaves its mtime
        # as it was. The file that is gone or changed is the evidence, and this
        # run drops it, so what was stored with its size and time is hashed.
        stamps = {r["path"]: (r["mtime_ns"], r["size_bytes"]) for r in rows if r["mtime_ns"] and r["hash"]}
        moved = {stamps[fp] for fp in (*deleted_files, *changed_files) if fp in stamps}
        for fp in sorted(old_set & new_set) if moved else ():
            if stamps.get(fp) in moved and fp not in github and current_mtimes[fp] == old_mtimes.get(fp):
                h = hash_fn(fp)
                if h != old_hashes[fp]:
                    changed_files.append(fp)
                    computed_hashes[fp] = h

        # Hash all new files.
        for fp in new_files:
            computed_hashes[fp] = hash_fn(fp)
            updated_mtimes[fp] = current_mtimes[fp]

        return changed_files, new_files, deleted_files, computed_hashes, updated_mtimes

    def detect_changes(
        self,
        owner: str,
        name: str,
        current_files: dict[str, str],
    ) -> tuple[list[str], list[str], list[str]]:
        """Detect changed, new, and deleted files by comparing hashes."""
        _ensure_index_store_deps()
        current_hashes = {fp: _file_hash(content) for fp, content in current_files.items()}
        return self.detect_changes_from_hashes(owner, name, current_hashes)

    def detect_changes_from_hashes(
        self,
        owner: str,
        name: str,
        current_hashes: dict[str, str],
    ) -> tuple[list[str], list[str], list[str]]:
        """Detect changes from precomputed hashes."""
        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return [], list(current_hashes.keys()), []

        conn = self._connect(db_path)
        try:
            rows = conn.execute("SELECT path, hash FROM files").fetchall()
        finally:
            conn.close()

        old_hashes = {r["path"]: r["hash"] for r in rows if r["hash"]}

        old_set = set(old_hashes.keys())
        new_set = set(current_hashes.keys())

        new_files = list(new_set - old_set)
        deleted_files = list(old_set - new_set)
        changed_files = [
            fp for fp in (old_set & new_set)
            if old_hashes[fp] != current_hashes[fp]
        ]

        return changed_files, new_files, deleted_files

    def get_source_root(self, owner: str, name: str) -> Optional[str]:
        """Fast metadata-only query for source_root.

        Returns None if the repo is not indexed.
        """
        safe_owner = self._safe_repo_component(owner, "owner")
        safe_name = self._safe_repo_component(name, "name")
        db_path = self._db_path(safe_owner, safe_name)
        if not db_path.exists():
            return None
        _pairs = parse_path_map()
        try:
            conn = self._connect(db_path)
            try:
                meta = self._read_meta(conn)
            finally:
                conn.close()
            if not meta:
                return None
            return remap(meta.get("source_root", ""), _pairs)
        except Exception:
            logger.debug("Failed to get source_root for %s/%s", owner, name, exc_info=True)
            return None

    def get_file_cap_status(self, owner: str, name: str) -> dict:
        """Fast metadata-only read of the max_folder_files truncation status (#366).

        Returns ``{}`` when unknown (repo not indexed, or indexed before
        v1.108.126 which didn't record it). A recorded status is
        ``{"truncated": False}`` or the full ``{truncated, files_discovered,
        files_indexed, files_skipped_cap, max_folder_files}`` block.
        """
        safe_owner = self._safe_repo_component(owner, "owner")
        safe_name = self._safe_repo_component(name, "name")
        db_path = self._db_path(safe_owner, safe_name)
        if not db_path.exists():
            return {}
        try:
            conn = self._connect(db_path)
            try:
                meta = self._read_meta(conn)
            finally:
                conn.close()
            return json.loads(meta.get("file_cap_status", "{}")) or {}
        except Exception:
            logger.debug("Failed to get file_cap_status for %s/%s", owner, name, exc_info=True)
            return {}

    def get_coverage(self, owner: str, name: str) -> dict:
        """Fast metadata-only read of the persisted coverage contract.

        Returns ``{}`` when unknown (repo not indexed, or indexed before the
        coverage contract was recorded).
        """
        safe_owner = self._safe_repo_component(owner, "owner")
        safe_name = self._safe_repo_component(name, "name")
        db_path = self._db_path(safe_owner, safe_name)
        if not db_path.exists():
            return {}
        try:
            conn = self._connect(db_path)
            try:
                meta = self._read_meta(conn)
            finally:
                conn.close()
            return json.loads(meta.get("coverage", "{}")) or {}
        except Exception:
            logger.debug("Failed to get coverage for %s/%s", owner, name, exc_info=True)
            return {}

    def set_coverage(
        self, owner: str, name: str, coverage: dict, only_if: Optional[Callable[[sqlite3.Connection], bool]] = None
    ) -> Optional[bool]:
        """Persist the coverage contract into the meta table (post-save).

        Written after every save that ran a full discovery walk, so the
        recorded skip counts always describe the corpus the index was built
        from. Best-effort: a failure never breaks the save that preceded it.

        ``only_if`` is asked in the transaction that writes, so no other
        process can save between its answer and the record. Returns True when
        written, False when ``only_if`` said no, None when nothing was written.
        """
        safe_owner = self._safe_repo_component(owner, "owner")
        safe_name = self._safe_repo_component(name, "name")
        db_path = self._db_path(safe_owner, safe_name)
        if not db_path.exists():
            return
        try:
            value = json.dumps(coverage or {})
            conn = self._connect(db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                refuse_newer_format(conn)
                if only_if is not None and not only_if(conn):
                    conn.rollback()
                    return False
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("coverage", value),
                )
                conn.commit()
                _after_write_back_commit(db_path)
            finally:
                conn.close()
            with _cache_lock:
                for key, entry in _index_cache.items():
                    if key[0] == owner and key[1] == safe_name:
                        entry.code_index.coverage = coverage or {}
            self._rekey_after_unlocked_meta_write(owner, name, safe_name, db_path, "coverage", value)
            return True
        except Exception:
            logger.debug("Failed to set coverage for %s/%s", owner, name, exc_info=True)
        return None

    def _rekey_after_unlocked_meta_write(
        self, owner: str, name: str, safe_name: str, db_path: Path, meta_key: str, meta_value: str
    ) -> None:
        """Move the warm base index to the .db's stamp after a lock-free meta write (L-343).

        `set_coverage`, `set_file_cap_status` and `stamp_parser_generation`
        skip `indexwrite` (L-230) and each moves the .db stamp, so without this the warm entry stayed at the
        old stamp and the next `incremental_save` rebuilt the index from every
        row. The rule is `_revalidate_cached`'s, with this write's own row
        allowed: under `indexwrite` (no symbol writer can commit meanwhile), the
        meta table, read after a stamp sampled first, equals the meta the entry
        was cached with in every row but `meta_key`, and `meta_key` holds the
        value this write stored (the cached index was patched to it). Every
        symbol or file writer bumps `content_generation` and every lock-free
        meta writer changes its own row, and a save records its meta only when
        the index holds every lock-free row in it (`_meta_the_index_holds`), so
        another write since the entry was cached to anything the index holds is
        seen, whatever the clock says. A write to a table the index does not
        hold (embeddings, runtime traces) is not compared and needs not be. An
        entry cached with no meta compares as empty and is not moved. Anything else leaves the entry where it was, which only costs a
        reload; the moved entry carries the meta it was checked against.
        """
        from . import process_locks
        from .generation import connect_readonly

        with process_locks.held("indexwrite", f"{owner}/{name}", str(self.base_path)) as got:
            if not got:
                return
            # Sampled BEFORE the read (L-342): a commit after this point leaves
            # the entry under an older stamp, so the next call misses.
            stamp = _db_mtime_ns(db_path)
            ro = connect_readonly(db_path)
            try:
                meta = {k: v for k, v in ro.execute("SELECT key, value FROM meta").fetchall()}
            finally:
                ro.close()
            if meta.get(meta_key) != meta_value:
                return
            key = (owner, safe_name, "")
            with _cache_lock:
                entry = _index_cache.get(key)
                if entry is None:
                    return
                others_now = {k: v for k, v in meta.items() if k != meta_key}
                others_cached = {k: v for k, v in (entry.meta or {}).items() if k != meta_key}
                if others_now != others_cached:
                    return
                _index_cache[key] = entry._replace(mtime_ns=stamp, meta=meta)
            _stamp_load_provenance(entry.code_index, db_path, stamp)

    def set_file_cap_status(
        self, owner: str, name: str, status: dict, only_if: Optional[Callable[[sqlite3.Connection], bool]] = None
    ) -> Optional[bool]:
        """Persist the file-cap status alone, for a run that saved nothing else.

        A re-index that found no changed file still walked the tree, and its cap
        can see files the index lacks (new files past the cap). Best-effort,
        and with the same ``only_if`` and answer, like ``set_coverage``.
        """
        safe_owner = self._safe_repo_component(owner, "owner")
        safe_name = self._safe_repo_component(name, "name")
        db_path = self._db_path(safe_owner, safe_name)
        if not db_path.exists():
            return
        try:
            value = json.dumps(status or {})
            conn = self._connect(db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                refuse_newer_format(conn)
                if only_if is not None and not only_if(conn):
                    conn.rollback()
                    return False
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("file_cap_status", value),
                )
                conn.commit()
                _after_write_back_commit(db_path)
            finally:
                conn.close()
            with _cache_lock:
                for key, entry in _index_cache.items():
                    if key[0] == owner and key[1] == safe_name:
                        entry.code_index.file_cap_status = status or {}
            self._rekey_after_unlocked_meta_write(owner, name, safe_name, db_path, "file_cap_status", value)
            return True
        except Exception:
            logger.debug("Failed to set file_cap_status for %s/%s", owner, name, exc_info=True)
        return None

    def stamp_parser_generation(self, owner: str, name: str, generation: int) -> bool:
        """Record that this index's symbols were produced by `generation`.

        v1.108.259 (#395). Written ONLY by a bounded refresh campaign that has
        re-parsed every file in the corpus, which is the same thing a full save
        earns the stamp for, arrived at in slices instead of in one event.

        ⚠⚠ The stamp is a CLAIM about every symbol in the index, so the caller
        must have verified full coverage before calling. `index_store` states the
        rule this upholds: an incremental save deliberately leaves the stamp
        alone, because a partially re-parsed index must keep claiming the older
        generation. A campaign that stamps early is that bug with a scheduler in
        front of it.

        Refuses to move the stamp BACKWARDS. A lower generation is either a
        caller bug or a downgrade, and neither is a reason to un-claim work that
        was really done.

        Returns True when the stamp was written.
        """
        safe_owner = self._safe_repo_component(owner, "owner")
        safe_name = self._safe_repo_component(name, "name")
        db_path = self._db_path(safe_owner, safe_name)
        if not db_path.exists():
            return False
        try:
            conn = self._connect(db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                refuse_newer_format(conn)
                current = int(self._read_meta(conn).get("parser_generation", "0") or 0)
                if generation <= current:
                    return False
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("parser_generation", str(int(generation))),
                )
                conn.commit()
                _after_write_back_commit(db_path)
            finally:
                conn.close()
            with _cache_lock:
                for key, entry in _index_cache.items():
                    if key[0] == owner and key[1] == safe_name:
                        entry.code_index.parser_generation = int(generation)
            self._rekey_after_unlocked_meta_write(
                owner, name, safe_name, db_path, "parser_generation", str(int(generation))
            )
            return True
        except Exception:
            logger.debug(
                "Failed to stamp parser_generation for %s/%s", owner, name, exc_info=True
            )
            return False

    def list_repos(self) -> list[dict]:
        """List all indexed repositories (scans .db files only)."""
        _pairs = parse_path_map()
        repos = []
        for db_file in self.base_path.glob("*.db"):
            try:
                entry = self._list_repo_from_db(db_file, _pairs)
                if entry:
                    repos.append(entry)
            except Exception:
                logger.debug("Skipping corrupted DB: %s", db_file, exc_info=True)
                slug = db_file.stem
                parts = slug.split("-", 1)
                owner, name = parts if len(parts) == 2 else ("local", slug)
                status = self.inspect_index(owner, name)
                repos.append({
                    "repo": status.repo,
                    **status.as_fields(include_empty=True),
                })
        repos.sort(key=lambda repo: repo["repo"])
        return repos

    def list_source_roots(self) -> list[str]:
        """Source roots of every indexed repo — one meta read per .db.

        For callers that need ONLY the roots (the hook steering gate, per
        tool call): `list_repos()` pays `SELECT COUNT(*)` over symbols and
        files per repo, a full b-tree scan the roots never needed.
        """
        _pairs = parse_path_map()
        roots: list[str] = []
        for db_file in self.base_path.glob("*.db"):
            try:
                conn = self._open_read(db_file)
                try:
                    if _classify_index_conn(conn) != INDEX_DB_INDEX:
                        continue
                    meta = self._read_meta(conn)
                finally:
                    conn.close()
                sr = remap(meta.get("source_root", "") or "", _pairs)
                if sr:
                    roots.append(sr)
            except Exception:
                logger.debug("skipping %s for source roots", db_file, exc_info=True)
        return roots

    def _list_repo_from_db(self, db_path: Path, _pairs: Optional[list] = None) -> Optional[dict]:
        """Read repo metadata from a .db file for list_repos.

        Returns None for a file that is not an index (``classify_index_db``).
        ⚠⚠ Read-only, never `_connect` (LEDGER L-144): `_connect` creates the
        index schema in a file with no `meta` and runs every migration on one
        with no version row, so listing wrote 16 tables into a foreign
        `parse_cache.db` and stamped `index_version` into a half-built index,
        on every server start (`cleanup_orphan_indexes`,
        `heal_pack_index_paths`).
        """
        # ⚠ `_INDEX_VERSION` is bound lazily here, and `_connect` used to do
        # it as a side effect; a fresh process listing first saw None.
        _ensure_index_store_deps()
        if _pairs is None:
            _pairs = parse_path_map()
        slug = db_path.stem
        parts = slug.split("-", 1)
        owner, name = parts if len(parts) == 2 else ("local", slug)
        conn = self._open_read(db_path)
        try:
            kind = _classify_index_conn(conn)
            if kind == INDEX_DB_NOT_INDEX:
                return None
            if kind == INDEX_DB_DAMAGED:
                # Before `_read_meta`: a damaged index may have no `meta` table.
                status = self.inspect_index(owner, name)
                return {
                    "repo": status.repo,
                    **status.as_fields(include_empty=True),
                }
            meta = self._read_meta(conn)
            symbol_count = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
            file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            # Read branch info if branch tables exist
            branches = []
            try:
                branch_rows = conn.execute(
                    "SELECT branch, git_head, indexed_at, base_head FROM branch_meta"
                ).fetchall()
                for r in branch_rows:
                    delta_count = conn.execute(
                        "SELECT COUNT(*) FROM branch_deltas WHERE branch = ?",
                        (r["branch"],),
                    ).fetchone()[0]
                    branches.append({
                        "branch": r["branch"],
                        "git_head": r["git_head"] or "",
                        "indexed_at": r["indexed_at"] or "",
                        "delta_file_count": delta_count,
                    })
            except Exception:
                pass  # branch tables may not exist on pre-v9 DBs
        finally:
            conn.close()

        entry = {
            "repo": meta.get("repo", ""),
            "indexed_at": meta.get("indexed_at", ""),
            "symbol_count": symbol_count,
            "file_count": file_count,
            "git_head": meta.get("git_head", ""),
            "git_root": meta.get("git_root", ""),
            "display_name": meta.get("display_name", ""),
            "source_root": remap(meta.get("source_root", ""), _pairs),
            "index_present": True,
            "backend": "sqlite",
        }

        try:
            index_version = int(meta.get("index_version", "0"))
        except (TypeError, ValueError):
            entry.update({
                "loadable": False,
                "status": "sqlite_corrupt",
                "load_error": "sqlite_corrupt",
                "hint": "Re-index this repository to rebuild corrupt SQLite metadata.",
            })
            if branches:
                entry["branches"] = branches
            return entry

        try:
            languages = json.loads(meta.get("languages", "{}"))
        except (TypeError, json.JSONDecodeError):
            logger.warning("Corrupted languages JSON in metadata, defaulting to empty")
            languages = {}

        loadable = index_version <= cast(int, _INDEX_VERSION)
        status = "loadable" if loadable else "sqlite_future_version"
        entry.update({
            "languages": languages,
            "index_version": index_version,
            "loadable": loadable,
            "status": status,
        })
        if not loadable:
            entry["load_error"] = status
            entry["hint"] = newer_format_message(index_version, cast(int, _INDEX_VERSION))
        if branches:
            entry["branches"] = branches
        return entry

    def delete_index(self, owner: str, name: str) -> bool:
        """Delete a repo's .db, .db-wal, .db-shm, and content dir."""
        safe_name = self._safe_repo_component(name, "name")
        db_path = self._db_path(owner, name)  # raises before anything is touched
        _cache_evict(owner, safe_name)
        deleted = False

        if db_path.exists():
            _unlink_retry(db_path)
            deleted = True
            SQLiteIndexStore._initialized_dbs.discard(str(db_path))

        wal_path = Path(str(db_path) + "-wal")
        if wal_path.exists():
            _unlink_retry(wal_path)
            deleted = True

        shm_path = Path(str(db_path) + "-shm")
        if shm_path.exists():
            _unlink_retry(shm_path)
            deleted = True

        content_dir = self._content_dir(owner, name)
        if content_dir.exists():
            shutil.rmtree(content_dir)
            deleted = True
        from . import text_filter as _text_filter

        _text_filter.remove(content_dir)

        return deleted

    def cleanup_orphan_indexes(self) -> int:
        """Delete indexes whose source_root no longer exists on disk.

        Remote repos (GitHub, empty source_root) are skipped.
        Returns the number of orphan indexes deleted.
        """
        deleted = 0
        for entry in self.list_repos():
            source_root = entry.get("source_root", "")
            if not source_root:
                continue  # Remote repo — no filesystem path to validate
            if is_pack_clone_path(source_root):
                # ⚠ A starter-pack index, NOT a vanished local clone. Its
                # source_root is the pack builder's CI path and is absent on
                # every user machine by construction, so the is_dir() test
                # below would delete it every single server start (#419).
                # `heal_pack_index_paths()` normally blanks these first; this
                # guard is the backstop for a store that has not been healed
                # yet — the order of those two must never become load-bearing.
                continue
            try:
                if is_network_path(source_root) is not False:
                    # ⚠ This runs synchronously at server start, and isdir()
                    # on a share whose host is unreachable blocks until the
                    # SMB connect times out (measured 2026-11-24; the figure is in the L-347 CHANGELOG entry).
                    # Network folders are not checked here at all, and
                    # unknown is treated the same (L-347).
                    continue
                if not Path(source_root).is_dir():
                    # ⚠ A missing folder is an orphan only when its VOLUME is
                    # here. An unplugged drive, a disconnected share or an
                    # unmounted volume reads the same to is_dir(), and deleting
                    # then costs a full re-index when it comes back (L-347).
                    # Unknown (None) keeps: it never licenses a delete.
                    if volume_present(source_root) is not True:
                        logger.info(
                            "Kept index %s: the drive or share of %s is not there now",
                            entry.get("repo", ""),
                            source_root,
                        )
                        continue
                    repo_id = entry["repo"]
                    # repo_id is "local/name-hash" or "github/owner/repo"
                    parts = repo_id.split("/", 1)
                    if len(parts) == 2:
                        owner, name = parts
                    else:
                        continue  # Malformed — skip
                    if self.delete_index(owner, name):
                        deleted += 1
                        logger.info(
                            "Deleted orphan index: %s (source_root: %s)",
                            repo_id,
                            source_root,
                        )
            except Exception:
                logger.debug("Orphan check failed for %s", source_root, exc_info=True)
        return deleted

    def heal_pack_index_paths(self) -> int:
        """Blank the builder's clone paths on already-installed pack indexes.

        Fixing `install-pack` only helps the NEXT install. Every pack already
        on disk still carries `/tmp/jcm-pack-clones/...` in its meta, and
        re-installing is not a remedy a user knows to apply — the marker
        survives deletion, so the pack still reports itself installed while
        nothing is queryable (#419, @MotoMato85). This repairs them in place.

        Blanking is the correct repair rather than a special case elsewhere:
        an empty `source_root` is exactly what the store already means by "no
        local clone to validate", which is the truth for a downloaded pack. It
        also takes packs out of `watch-all`, which was picking every one of
        them up and logging a failed index per pack.

        Returns the number of indexes repaired.
        """
        healed = 0
        for entry in self.list_repos():
            source_root = entry.get("source_root", "")
            if not is_pack_clone_path(source_root):
                continue
            repo_id = entry.get("repo", "")
            parts = repo_id.split("/", 1)
            if len(parts) != 2:
                continue
            owner, name = parts
            db_path = self._db_path(owner, name)
            if not db_path.exists():
                continue
            try:
                conn = self._connect(db_path)
                try:
                    refuse_newer_format(conn)
                    conn.execute(
                        "UPDATE meta SET value = '' WHERE key IN ('source_root', 'git_root')"
                    )
                finally:
                    conn.close()
                healed += 1
                logger.info(
                    "Repaired starter-pack index %s (cleared builder path: %s)",
                    repo_id,
                    source_root,
                )
            except Exception:
                logger.debug("Pack path repair failed for %s", repo_id, exc_info=True)
        return healed

    def get_symbol_content(
        self, owner: str, name: str, symbol_id: str,
        _index: Optional["CodeIndex"] = None,
    ) -> Optional[str]:
        """Read symbol source using stored byte offsets from content cache."""
        if _index is not None:
            sym_dict = _index.get_symbol(symbol_id)
            if sym_dict is None:
                return None
        else:
            sym_dict = self.get_symbol_by_id(owner, name, symbol_id)
            if sym_dict is None:
                return None

        file_path = self._safe_content_path(self._content_dir(owner, name), sym_dict["file"])
        if not file_path or not file_path.exists():
            return None

        with open(file_path, "rb") as f:
            f.seek(sym_dict["byte_offset"])
            source_bytes = f.read(sym_dict["byte_length"])

        return source_bytes.decode("utf-8", errors="replace")

    def get_file_content(
        self, owner: str, name: str, file_path: str,
        _index: Optional["CodeIndex"] = None,
    ) -> Optional[str]:
        """Read a cached file's full content."""
        if _index is not None:
            if not _index.has_source_file(file_path):
                return None
        else:
            if not self.has_file(owner, name, file_path):
                return None

        content_path = self._safe_content_path(self._content_dir(owner, name), file_path)
        if not content_path or not content_path.exists():
            return None

        return self._read_cached_text(content_path)

    def content_mark(self, owner: str, name: str) -> Optional[str]:
        """The content generation on disk now, whichever process wrote it."""
        from .generation import connect_readonly

        db_path = self._db_path(owner, name)
        if not db_path.exists():
            return None
        conn = connect_readonly(db_path)
        try:
            return _content_generation(conn)
        finally:
            conn.close()

    def read_cached_source(self, owner: str, name: str, file_path: str) -> Optional[str]:
        """A file's text from the content cache, without requiring a saved index row
        (a full index writes the cache before it saves). None when the path leaves the
        cache or nothing is cached."""
        content_path = self._safe_content_path(self._content_dir(owner, name), file_path)
        if not content_path or not content_path.exists():
            return None
        return self._read_cached_text(content_path)

    def missing_cached_copies(self, owner: str, name: str, file_paths) -> list[str]:
        """The listed files whose cached text is absent.

        The "unchanged" checks compare a file's hash with its index row and
        never asked whether the cached copy exists, so a targeted re-index of
        a file whose copy was pruned or never copied said "unchanged" and
        repaired nothing. A long list is answered from one walk of the stored
        text, so asking for every file of a repository is cheap. Empty under ``cache_mode: metadata_only``, which keeps no
        copy by design, and when the content folder cannot be named (UNKNOWN
        forces nothing).
        """
        from .text_filter import _bodies_written

        if not _bodies_written():
            return []
        content_dir = self._content_dir_or_none(owner, name)
        if content_dir is None:
            return []
        missing = []
        file_paths = list(file_paths)
        stored = self._stored_names(content_dir) if len(file_paths) > self._ONE_BY_ONE else ()
        for fp in file_paths:
            if fp in stored:
                continue
            # Not under that exact name: another letter case, or really gone.
            path = self._safe_content_path(content_dir, fp)
            if path is None:
                continue
            try:
                present = path.exists() and not path.is_dir()
            except OSError:
                # Python 3.10/3.11 raise here on some errnos (a permission error):
                # a check that could not be made forces nothing.
                logger.debug("could not check the cached copy of %s", fp, exc_info=True)
                continue
            if not present:
                missing.append(fp)
        return missing

    #: Up to this many files are asked for one at a time, without a walk.
    _ONE_BY_ONE = 20

    @staticmethod
    def _stored_names(content_dir: Path) -> set:
        """Every file of the stored text, named as an index names it. A folder
        that cannot be listed leaves its files out, and they are asked for."""
        found: set = set()
        folders = [("", str(content_dir))]
        while folders:
            prefix, path = folders.pop()
            try:
                with os.scandir(path) as entries:
                    for e in entries:
                        if e.is_dir(follow_symlinks=False):
                            folders.append((f"{prefix}{e.name}/", e.path))
                        elif e.is_file(follow_symlinks=False):
                            found.add(prefix + e.name)
            except OSError:
                logger.debug("could not list stored text in %s", path, exc_info=True)
        return found

    # ── Content cache helpers (reused from IndexStore) ──────────────

    def _content_dir_or_none(self, owner: str, name: str) -> Optional[Path]:
        """The content dir, or None when the slot's guard refuses it (sizes then stay unknown)."""
        try:
            return self._content_dir(owner, name)
        except Exception:
            logger.debug("content dir unavailable for %s/%s", owner, name, exc_info=True)
            return None

    def _content_dir(self, owner: str, name: str) -> Path:
        """Path to raw content directory. Guarded like ``_db_path``: the
        directory belongs to whichever repository the slot's index records."""
        slug = self._repo_slug(owner, name)
        self._guard_slot(self.base_path / f"{slug}.db", owner, name)
        return self.base_path / slug

    def _safe_content_path(self, content_dir: Path, relative_path: str) -> Optional[Path]:
        """Resolve a content path and ensure it stays within content_dir."""
        from ..security import resolve_within

        dir_key = str(content_dir)
        base_str = self._resolved_content_dirs.get(dir_key)
        if base_str is None:
            try:
                base_str = str(content_dir.resolve())
            except (OSError, ValueError):
                return None
            self._resolved_content_dirs[dir_key] = base_str
        return resolve_within(content_dir, relative_path, base_resolved=base_str)

    #: Where a file's hash and mtime are kept: in the index, and in a branch's delta.
    _STAMPS = {
        False: ("files", "hash", "mtime_ns", "path = ?"),
        True: ("branch_deltas", "file_hash", "file_mtime_ns", "file = ? AND branch = ?"),
    }

    def _hold_back(self, conn: sqlite3.Connection, paths, branch: Optional[str] = None) -> tuple:
        """Commit these files' rows without the hash and mtime that call them read.

        ⚠⚠ The rows and the stored text cannot change in one step, and either
        order alone leaves a hash over text that is not its own when the save
        stops between them: nothing then reads the file again. A row without a
        hash is read by the next run, whatever the disk holds by then.
        :meth:`_settle` puts the values back once every text is stored.

        The blank rows get a content generation of their own: a process that
        loads them meanwhile must not find its copy still good afterwards.
        """
        table, digest, mtime, where = self._STAMPS[branch is not None]
        keys = [(fp,) if branch is None else (fp, branch) for fp in paths]
        held = []
        for key in keys:
            row = conn.execute(f"SELECT {digest}, {mtime} FROM {table} WHERE {where}", key).fetchone()
            if row is not None:
                held.append((row[0], row[1], *key))
        conn.executemany(f"UPDATE {table} SET {digest} = '', {mtime} = NULL WHERE {where}", keys)
        if not held:
            return ()
        saved = _content_generation(conn)
        _bump_content_generation(conn)
        return held, saved, _content_generation(conn)

    def _settle(self, db_path: Path, held_back: tuple, branch: Optional[str] = None) -> None:
        """Every text is stored: the rows :meth:`_hold_back` held are true now."""
        if not held_back:
            return
        held, saved, blank = held_back
        table, digest, mtime, where = self._STAMPS[branch is not None]
        conn = self._connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if newer_format(conn) is not None:
                return  # a newer version rebuilt the index after our commit
            conn.executemany(f"UPDATE {table} SET {digest} = ?, {mtime} = ? WHERE {where}", held)
            # The save's own generation again, so the copy it caches stays good;
            # a new one if another writer has bumped it since.
            if saved is not None and _content_generation(conn) == blank:
                conn.execute("UPDATE meta SET value = ? WHERE key = ?", (saved, _CONTENT_GENERATION_KEY))
            else:
                _bump_content_generation(conn)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _shares_copies(content_dir: Path) -> bool:
        """Does the stored text sit on a disk where `app` and `APP` are one name?

        Asked of the nearest folder that is there and has a letter to change:
        a name without one (`123-456`) is the same name on every disk.
        """
        for folder in (content_dir, *content_dir.parents):
            other = "".join(c.swapcase() if c.isascii() else c for c in folder.name)
            if other == folder.name or not folder.exists():
                continue
            try:
                return os.path.samefile(folder, folder.with_name(other))
            except OSError:
                return False
        return False

    @staticmethod
    def _respelled(paths) -> list[list[str]]:
        """The groups of ``paths`` that are one name but for letters."""
        from ..path_prefix import letters

        groups: dict[str, list[str]] = {}
        for path in paths:
            groups.setdefault(letters(path), []).append(path)
        return [group for group in groups.values() if len(group) > 1]

    def _not_their_own(self, content_dir: Optional[Path], hashes: dict, raw_files: dict, gone=()) -> list[str]:
        """The files whose stored copy will hold the text of another spelling.

        ⚠⚠ Where two spellings share ONE copy, the last text written is the
        text of both rows. A row that keeps the hash of a text no longer there
        reads as current as soon as the disk returns to that text (a checkout
        does), and its uses are not in the copy. Without a hash it is read
        again. ``gone`` are the rows this save has dropped: their text may be
        what is there.
        """
        from .text_filter import _bodies_written

        groups = self._respelled(dict.fromkeys([*hashes, *gone]))
        if not groups or content_dir is None or not _bodies_written() or not self._shares_copies(content_dir):
            return []
        out = []
        order = {fp: i for i, fp in enumerate(raw_files)}
        for group in groups:
            written = [fp for fp in group if fp in order]
            if written:
                text = raw_files[max(written, key=order.__getitem__)]
            else:
                copy = self._safe_content_path(content_dir, group[0])
                text = self._read_cached_text(copy) if copy else None
            held = None if text is None else _file_hash(text)
            out += [fp for fp in group if hashes.get(fp) and hashes[fp] != held]
        return out

    def files_without_their_text(self, owner: str, name: str, index) -> list[str]:
        """The files with no stored text, or whose copy holds another spelling's."""
        paths = sorted(getattr(index, "source_files", None) or ())
        out = self.missing_cached_copies(owner, name, paths)
        groups = self._respelled(paths)
        content_dir = self._content_dir_or_none(owner, name) if groups else None
        if content_dir is not None:
            hashes = getattr(index, "file_hashes", None) or {}
            out += self._not_their_own(content_dir, {fp: hashes.get(fp) for fp in paths}, {})
            if self._shares_copies(content_dir):
                out += [fp for group in groups for fp in group if not hashes.get(fp)]
        return sorted(set(out))

    @staticmethod
    def _other_spellings(conn: sqlite3.Connection, gone, written=()) -> dict[str, list[str]]:
        """The files still indexed whose name is a ``gone`` one's but for letters,
        and whose own text a shared copy holds or is about to: a file this save
        writes, or one that kept its hash (:meth:`_not_their_own` has run).

        ⚠⚠ Any other may be left with the dropped file's text, and no second
        spelling remains to show it. Its copy goes, so it reads as missing.
        """
        from ..path_prefix import letters

        if not gone:
            return {}
        named: dict[str, list[str]] = {letters(fp): [] for fp in gone}
        for path, digest in conn.execute("SELECT path, hash FROM files"):
            same = named.get(letters(path))
            if same is not None and (digest or path in written):
                same.append(path)
        return {fp: named[letters(fp)] for fp in gone}

    def _still_used(self, dead: Path, content_dir: Path, respelled) -> bool:
        """Is this stored text also that of a file still indexed?

        ⚠⚠ After `app` becomes `APP` one file can have two rows. On a disk that
        ignores letter case both name ONE stored copy, and dropping the old row
        deleted the text of the new one, whose hash still called it read.
        """
        for fp in respelled:
            other = self._safe_content_path(content_dir, fp)
            try:
                if other and os.path.samefile(dead, other):
                    return True
            except OSError:
                continue  # no copy under that name: another file system rule
        return False

    def _write_content(self, content_dir: Path, raw_files: dict[str, str]) -> None:
        """Store each file's text. Raises when one cannot be stored."""
        content_dir.mkdir(parents=True, exist_ok=True)
        for fp, content in raw_files.items():
            dest = self._safe_content_path(content_dir, fp)
            if not dest:
                raise ValueError(f"Unsafe file path in raw_files: {fp}")
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                self._write_cached_text(dest, content)
            except OSError:
                if not self._clear_other_kind(content_dir, dest):
                    raise
                dest.parent.mkdir(parents=True, exist_ok=True)
                self._write_cached_text(dest, content)

    @staticmethod
    def _clear_other_kind(content_dir: Path, dest: Path) -> bool:
        """Remove stored text that is in the way because a directory became a
        file (or the reverse): copies of paths that cannot exist any more."""
        if dest.is_dir():
            shutil.rmtree(dest)
            return True
        base = content_dir.resolve()
        for parent in dest.parents:
            if parent == base or base not in parent.parents:
                return False
            if parent.is_file():
                parent.unlink()
                return True
        return False

    def _write_cached_text(self, path: Path, content: str) -> None:
        """Write cached text atomically, without newline translation.

        Honors ``cache_mode`` config: when set to ``"metadata_only"``, source
        bodies are not persisted to disk. The symbol table still gets
        populated normally; only the ``bodies/`` directory stays empty. P1.4.

        The write goes to a sibling temp file that is swapped in with
        ``os.replace`` (audit WS-5). A crash or disk-full mid-write then leaves
        the temp file, not a truncated body at ``path`` — readers never serve a
        half-written file as real source. The swap is same-directory so the
        rename is atomic on every platform; the indexwrite lock (V9) already
        serialises concurrent writers to a repo, so the pid-suffixed temp name
        cannot collide.
        """
        try:
            from .. import config as _cfg
            if _cfg.get("cache_mode", "full") == "metadata_only":
                return  # skip body persistence; symbol table still written
        except Exception:
            pass  # config unavailable, fall through to default full-cache behavior
        tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            os.replace(tmp, path)
        except OSError:
            try:
                if tmp.exists():
                    os.unlink(tmp)
            except OSError:
                pass
            raise

    def _read_cached_text(self, path: Path) -> Optional[str]:
        """Read cached text without newline normalization."""
        try:
            with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
                return f.read()
        except OSError:
            return None

    # ── Internal helpers ────────────────────────────────────────────

    def _symbol_to_row(self, symbol: Symbol) -> tuple:
        """Convert a Symbol to a row tuple for INSERT (v8 schema)."""
        call_refs = getattr(symbol, "call_references", []) or []
        return (
            symbol.id, symbol.file, symbol.name, symbol.kind,
            symbol.signature, symbol.summary, symbol.docstring,
            symbol.line, symbol.end_line,
            symbol.byte_offset, symbol.byte_length,
            symbol.parent,
            symbol.qualified_name,
            symbol.language,
            json.dumps(symbol.decorators) if symbol.decorators else "[]",
            json.dumps(symbol.keywords) if symbol.keywords else "[]",
            symbol.content_hash,
            getattr(symbol, "ecosystem_context", ""),
            json.dumps(call_refs) if call_refs else None,  # data column — v8: call_references as JSON array
            getattr(symbol, "cyclomatic", 0) or None,
            getattr(symbol, "max_nesting", 0) or None,
            getattr(symbol, "param_count", 0) or None,
        )

    def _symbol_dict_to_row(self, d: dict) -> tuple:
        """Convert a serialized symbol dict to a row tuple for INSERT (v8 schema)."""
        decorators = d.get("decorators", [])
        keywords = d.get("keywords", [])
        call_refs = d.get("call_references", [])
        return (
            d["id"], d["file"], d["name"], d.get("kind", ""),
            d.get("signature", ""), d.get("summary", ""), d.get("docstring", ""),
            d.get("line", 0), d.get("end_line", 0),
            d.get("byte_offset", 0), d.get("byte_length", 0),
            d.get("parent"),
            d.get("qualified_name", d.get("name", "")),
            d.get("language", ""),
            json.dumps(decorators) if decorators else "[]",
            json.dumps(keywords) if keywords else "[]",
            d.get("content_hash", ""),
            d.get("ecosystem_context", ""),
            json.dumps(call_refs) if call_refs else None,  # data column — v8: call_references as JSON array
            d.get("cyclomatic") or None,
            d.get("max_nesting") or None,
            d.get("param_count") or None,
        )

    def _row_to_symbol_dict(self, row: sqlite3.Row) -> dict:
        """Convert a database row to a symbol dict (matches CodeIndex.symbols format)."""
        call_references: list[str] = []
        if row["data"]:
            try:
                data = json.loads(row["data"])
            except (json.JSONDecodeError, ValueError):
                logger.warning("Corrupted JSON in symbol data column for row %s, skipping legacy fields", row["name"])
                # Keep corrupt v8 rows on the array path so row-backed metadata still loads.
                data = []
            if isinstance(data, list):
                # v8: data column contains call_references as JSON array
                # Read metadata from row columns (not from data, which is an array)
                call_references = data
                qualified_name = row["qualified_name"] or row["name"]
                language = row["language"] or ""
                deco_raw = row["decorators"]
                try:
                    decorators = json.loads(deco_raw) if deco_raw and deco_raw != "[]" else []
                except (json.JSONDecodeError, ValueError):
                    logger.warning("Corrupted decorators JSON for symbol %s", row["name"])
                    decorators = []
                kw_raw = row["keywords"]
                try:
                    keywords = json.loads(kw_raw) if kw_raw and kw_raw != "[]" else []
                except (json.JSONDecodeError, ValueError):
                    logger.warning("Corrupted keywords JSON for symbol %s", row["name"])
                    keywords = []
                content_hash = row["content_hash"] or ""
                ecosystem_context = row["ecosystem_context"] or ""
            else:
                # legacy v4 row (data is a JSON object)
                qualified_name = data.get("qualified_name", row["name"])
                language = data.get("language", "")
                decorators = data.get("decorators", [])
                keywords = data.get("keywords", [])
                content_hash = data.get("content_hash", "")
                ecosystem_context = data.get("ecosystem_context", "")
        else:
            # v5/v6/v7 row — direct column reads, no JSON parsing
            qualified_name = row["qualified_name"] or row["name"]
            language = row["language"] or ""
            deco_raw = row["decorators"]
            try:
                decorators = json.loads(deco_raw) if deco_raw and deco_raw != "[]" else []
            except (json.JSONDecodeError, ValueError):
                logger.warning("Corrupted decorators JSON for symbol %s", row["name"])
                decorators = []
            kw_raw = row["keywords"]
            try:
                keywords = json.loads(kw_raw) if kw_raw and kw_raw != "[]" else []
            except (json.JSONDecodeError, ValueError):
                logger.warning("Corrupted keywords JSON for symbol %s", row["name"])
                keywords = []
            content_hash = row["content_hash"] or ""
            ecosystem_context = row["ecosystem_context"] or ""
        return {
            "id": row["id"],
            "file": row["file"],
            "name": row["name"],
            "kind": row["kind"] or "",
            "signature": row["signature"] or "",
            "summary": row["summary"] or "",
            "docstring": row["docstring"] or "",
            "qualified_name": qualified_name,
            "language": language,
            "decorators": decorators,
            "keywords": keywords,
            "parent": row["parent"],
            "line": row["line"] or 0,
            "end_line": row["end_line"] or 0,
            "byte_offset": row["byte_offset"] or 0,
            "byte_length": row["byte_length"] or 0,
            "content_hash": content_hash,
            "ecosystem_context": ecosystem_context,
            "cyclomatic": row["cyclomatic"] or 0,
            "max_nesting": row["max_nesting"] or 0,
            "param_count": row["param_count"] or 0,
            "call_references": call_references,
        }

    def _symbol_to_dict(self, symbol: "Symbol") -> dict:
        """Convert a Symbol object directly to a CodeIndex.symbols-format dict.

        Used by the in-memory patch path in incremental_save to avoid a DB
        round-trip when the cached old_index is available.
        """
        return {
            "id": symbol.id,
            "file": symbol.file,
            "name": symbol.name,
            "kind": symbol.kind or "",
            "signature": symbol.signature or "",
            "summary": symbol.summary or "",
            "docstring": symbol.docstring or "",
            "qualified_name": symbol.qualified_name or symbol.name,
            "language": symbol.language or "",
            "decorators": symbol.decorators or [],
            "keywords": symbol.keywords or [],
            "parent": symbol.parent,
            "line": symbol.line or 0,
            "end_line": symbol.end_line or 0,
            "byte_offset": symbol.byte_offset or 0,
            "byte_length": symbol.byte_length or 0,
            "content_hash": symbol.content_hash or "",
            "ecosystem_context": getattr(symbol, "ecosystem_context", "") or "",
            "cyclomatic": getattr(symbol, "cyclomatic", 0) or 0,
            "max_nesting": getattr(symbol, "max_nesting", 0) or 0,
            "param_count": getattr(symbol, "param_count", 0) or 0,
            "call_references": getattr(symbol, "call_references", []) or [],
        }

    def _patch_index_from_delta(
        self,
        old: "CodeIndex",
        meta: dict,
        files_to_remove: set,
        new_files: list,
        changed_files: list,
        new_symbols: list,
        file_hashes: Optional[dict],
        file_mtimes: Optional[dict],
        mtime_only: list,
        file_languages: Optional[dict],
        file_summaries: Optional[dict],
        file_blob_shas: Optional[dict],
        imports: Optional[dict],
        context_metadata: Optional[dict],
        computed_langs: dict,
        file_sizes: Optional[dict] = None,
    ) -> "CodeIndex":
        """Patch an existing CodeIndex in memory — O(delta) instead of O(total rows).

        Retained symbols already carry their BM25 token bags (_tokens/_tf/_dl)
        from old_index, so no separate carry-forward step is needed.
        """
        from .index_store import CodeIndex

        # New symbol dicts — no DB round-trip required
        new_sym_dicts = [self._symbol_to_dict(s) for s in new_symbols]

        # Patch symbol list: drop changed/deleted, append new.
        # Also drop any retained symbol whose id is being replaced by a new_sym_dict
        # (e.g. deferred summarization updates existing symbols in-place without
        # touching files_to_remove — without this check they would be duplicated).
        # Strip BM25 internal keys from any retained symbol that lacks a content_hash —
        # matches the carry-forward contract of the cold path (no hash = can't verify).
        _bm25_keys = {"_tokens", "_tf", "_dl"}
        new_sym_ids = {s.get("id") for s in new_sym_dicts}
        retained_syms = []
        for s in old.symbols:
            if s.get("file") in files_to_remove:
                continue
            if s.get("id") in new_sym_ids:
                continue
            if s.keys() & _bm25_keys and not s.get("content_hash"):
                s = {k: v for k, v in s.items() if k not in _bm25_keys}
            retained_syms.append(s)
        patched_symbols = retained_syms + new_sym_dicts

        # Patch source_files
        kept_files = [f for f in old.source_files if f not in files_to_remove]
        added_files = set(changed_files) | set(new_files)
        patched_source_files = sorted(set(kept_files) | added_files)

        def _patch_dict(old_d: dict, delta: Optional[dict], remove_keys: set) -> dict:
            result = {k: v for k, v in old_d.items() if k not in remove_keys}
            if delta:
                result.update(delta)
            return result

        mtime_only_dict = {fp: mt for mt, fp in mtime_only}

        new_file_mtimes = _patch_dict(old.file_mtimes, file_mtimes, files_to_remove | set(new_files))
        new_file_mtimes.update(mtime_only_dict)  # mtime-only drift updates
        new_file_hashes = _patch_dict(old.file_hashes, file_hashes, files_to_remove)
        new_file_languages = _patch_dict(old.file_languages, file_languages, files_to_remove)
        new_file_summaries = _patch_dict(old.file_summaries, file_summaries, files_to_remove)
        new_file_blob_shas = _patch_dict(old.file_blob_shas, file_blob_shas, files_to_remove)
        new_file_sizes = carry_fallback(
            old.file_sizes, _patch_dict(old.file_sizes, file_sizes, files_to_remove)
        )

        if old.imports is not None:
            new_imports: Optional[dict] = _patch_dict(old.imports, imports, files_to_remove)
        else:
            new_imports = imports or {}

        new_ctx = context_metadata if context_metadata is not None else old.context_metadata

        if "file_cap_status" in meta:
            try:
                new_file_cap_status = json.loads(meta.get("file_cap_status", "{}")) or {}
            except (json.JSONDecodeError, ValueError):
                new_file_cap_status = getattr(old, "file_cap_status", {})
        else:
            new_file_cap_status = getattr(old, "file_cap_status", {})

        if "coverage" in meta:
            try:
                new_coverage = json.loads(meta.get("coverage", "{}")) or {}
            except (json.JSONDecodeError, ValueError):
                new_coverage = getattr(old, "coverage", {})
        else:
            new_coverage = getattr(old, "coverage", {})

        return CodeIndex(
            repo=old.repo,
            owner=old.owner,
            name=old.name,
            indexed_at=meta.get("indexed_at", old.indexed_at),
            summaries_generation=meta.get("summaries_generation", getattr(old, "summaries_generation", "")),
            source_files=patched_source_files,
            languages=computed_langs,
            symbols=patched_symbols,
            index_version=old.index_version,
            parser_generation=getattr(old, "parser_generation", 0),
            racket_config_digest=getattr(old, "racket_config_digest", None),
            racket_reader_generation=getattr(old, "racket_reader_generation", None),
            file_hashes=new_file_hashes,
            git_head=meta.get("git_head", old.git_head),
            file_summaries=new_file_summaries,
            source_root=old.source_root,
            git_root=getattr(old, "git_root", "") or "",
            source_roots=list(getattr(old, "source_roots", []) or []),
            file_languages=new_file_languages,
            display_name=old.display_name,
            imports=new_imports,
            context_metadata=new_ctx,
            file_blob_shas=new_file_blob_shas,
            file_mtimes=new_file_mtimes,
            file_sizes=new_file_sizes,
            package_names=getattr(old, "package_names", []),
            file_cap_status=new_file_cap_status,
            coverage=new_coverage,
        )

    def _build_index_from_rows(
        self, meta: dict, symbol_rows: list, file_rows: list, owner: str, name: str,
        defer_imports_into: Optional[list] = None,
    ) -> "CodeIndex":
        """Build a CodeIndex from pre-fetched meta dict, symbol rows, and file rows.
        Used by both load_index and incremental_save to avoid redundant queries.

        ``defer_imports_into``: a list to receive the raw imports JSON by path
        instead of decoding it, for a caller that decodes it on first use
        (``open_selective``). The index then carries ``imports=None`` and the
        caller must not expose that placeholder. Decoding every row cost about
        0.67 s on a 23,186-file index, for readers that never touch imports.
        ⚠ Not deferred when the index has Racket: ``CodeIndex.__post_init__``
        adds collection edges to the decoded imports there.
        """
        from .index_store import CodeIndex

        symbols = [self._row_to_symbol_dict(r) for r in symbol_rows]
        defer = defer_imports_into is not None and "racket" not in _languages_of(meta)
        raw_imports: dict[str, str] = {}

        # Single pass over file_rows to build all file-level dicts
        source_files_unsorted: list[str] = []
        file_hashes: dict[str, str] = {}
        file_mtimes: dict[str, int] = {}
        file_languages: dict[str, str] = {}
        file_summaries: dict[str, str] = {}
        file_blob_shas: dict[str, str] = {}
        file_sizes: dict[str, int] = {}
        imports: Optional[dict[str, list[dict]]]
        for r in file_rows:
            p = r["path"]
            source_files_unsorted.append(p)
            if r["hash"]:
                file_hashes[p] = r["hash"]
            if r["mtime_ns"] is not None:
                file_mtimes[p] = r["mtime_ns"]
            if r["language"]:
                file_languages[p] = r["language"]
            if r["summary"]:
                file_summaries[p] = r["summary"]
            if r["blob_sha"]:
                file_blob_shas[p] = r["blob_sha"]
            size = r["size_bytes"] if "size_bytes" in r.keys() else None
            if size is not None:
                file_sizes[p] = size
            if r["imports"]:
                raw_imports[p] = r["imports"]
        source_files = sorted(source_files_unsorted)
        index_version = int(meta.get("index_version", "0"))
        if defer and defer_imports_into is not None:
            imports = None
            defer_imports_into.append(
                lambda: decode_imports(raw_imports, index_version)
            )
        else:
            imports = decode_imports(raw_imports, index_version)

        try:
            languages = json.loads(meta.get("languages", "{}"))
        except (json.JSONDecodeError, ValueError):
            logger.warning("Corrupted languages JSON in metadata, defaulting to empty")
            languages = {}
        try:
            context_metadata = json.loads(meta.get("context_metadata", "{}"))
        except (json.JSONDecodeError, ValueError):
            logger.warning("Corrupted context_metadata JSON in metadata, defaulting to empty")
            context_metadata = {}
        package_names_raw = meta.get("package_names", "[]")
        try:
            package_names = json.loads(package_names_raw) if package_names_raw else []
        except Exception:
            package_names = []
        try:
            file_cap_status = json.loads(meta.get("file_cap_status", "{}")) or {}
        except (json.JSONDecodeError, ValueError):
            file_cap_status = {}
        try:
            coverage = json.loads(meta.get("coverage", "{}")) or {}
        except (json.JSONDecodeError, ValueError):
            coverage = {}

        return CodeIndex(
            repo=meta.get("repo", f"{owner}/{name}"),
            owner=meta.get("owner", owner),
            name=meta.get("name", name),
            indexed_at=meta.get("indexed_at", ""),
            summaries_generation=meta.get("summaries_generation", ""),
            source_files=source_files,
            languages=languages,
            symbols=symbols,
            index_version=int(meta.get("index_version", "0")),
            parser_generation=int(meta.get("parser_generation", "0") or 0),
            racket_config_digest=meta.get("racket_config_digest"),  # None = never stamped
            racket_reader_generation=(int(meta["racket_reader_generation"])
                                      if meta.get("racket_reader_generation") not in (None, "") else None),
            file_hashes=file_hashes,
            git_head=meta.get("git_head", ""),
            file_summaries=file_summaries,
            source_root=meta.get("source_root", ""),
            git_root=meta.get("git_root", ""),
            source_roots=_safe_json_load_list(meta.get("source_roots", "[]")),
            file_languages=file_languages,
            display_name=meta.get("display_name", name),
            imports=imports,
            context_metadata=context_metadata,
            file_blob_shas=file_blob_shas,
            file_mtimes=file_mtimes,
            file_sizes=ContentSizes(file_sizes, self._content_dir_or_none(owner, name)),
            package_names=package_names,
            file_cap_status=file_cap_status,
            coverage=coverage,
        )

    def _write_meta(self, conn: sqlite3.Connection, index: "CodeIndex") -> None:
        """Write all meta keys for an index."""
        _ensure_index_store_deps()
        meta = {
            "repo": index.repo,
            "owner": index.owner,
            "name": index.name,
            "indexed_at": index.indexed_at,
            "index_version": str(index.index_version),
            "parser_generation": str(getattr(index, "parser_generation", 0)),
            # Written ONLY when stamped: an absent key is what marks an index
            # that predates the stamp, and writing "" for it would certify a
            # re-parse that never happened.
            **({"racket_config_digest": index.racket_config_digest}
               if getattr(index, "racket_config_digest", None) is not None else {}),
            **({"racket_reader_generation": str(index.racket_reader_generation)}
               if getattr(index, "racket_reader_generation", None) is not None else {}),
            "git_head": index.git_head,
            "source_root": index.source_root,
            "git_root": getattr(index, "git_root", "") or "",
            "source_roots": json.dumps(getattr(index, "source_roots", []) or []),
            "display_name": index.display_name,
            "languages": json.dumps(index.languages),
            "context_metadata": json.dumps(index.context_metadata or {}),
            "package_names": json.dumps(getattr(index, "package_names", []) or []),
            "base_branch": getattr(index, "branch", "") or "",
            "file_cap_status": json.dumps(getattr(index, "file_cap_status", {}) or {}),
            "coverage": json.dumps(getattr(index, "coverage", {}) or {}),
        }
        conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            list(meta.items()),
        )

    def _read_meta(self, conn: sqlite3.Connection) -> dict:
        """Read all meta keys into a dict."""
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def _file_languages_for_paths(
        self,
        paths: list[str],
        symbols: list[dict],
        existing: Optional[dict[str, str]] = None,
    ) -> dict[str, str]:
        """Fill file -> language for the given paths using symbols then extension fallback."""
        result = dict(existing) if existing else {}
        sym_by_file: dict[str, list[dict]] = {}
        for sym in symbols:
            sym_by_file.setdefault(sym.get("file", ""), []).append(sym)
        for path in paths:
            if path in result:
                continue
            file_syms = sym_by_file.get(path, [])
            if file_syms:
                lang = file_syms[0].get("language", "")
                if lang:
                    result[path] = lang
        if len(result) < len(paths):
            ext_map = {
                ".py": "python", ".js": "javascript", ".ts": "typescript",
                ".mjs": "javascript", ".cjs": "javascript",
                ".mts": "typescript", ".cts": "typescript",
                ".jsx": "javascript", ".tsx": "typescript", ".go": "go",
                ".rs": "rust", ".java": "java", ".c": "c", ".cpp": "cpp",
                ".h": "cpp", ".ino": "arduino", ".pde": "arduino",
                ".vhd": "vhdl", ".vhdl": "vhdl",
                ".v": "verilog", ".sv": "verilog",
                ".cs": "csharp", ".swift": "swift",
                ".rb": "ruby", ".php": "php", ".dart": "dart",
                ".kt": "kotlin", ".scala": "scala", ".lua": "lua",
                ".r": "r", ".m": "objective-c", ".mm": "objective-cpp",
                ".sh": "bash", ".bash": "bash", ".zsh": "zsh",
                ".sql": "sql", ".xml": "xml", ".html": "html",
                ".css": "css", ".scss": "scss", ".less": "less",
                ".json": "json", ".yaml": "yaml", ".yml": "yaml",
                ".toml": "toml", ".md": "markdown", ".rst": "rst",
                ".ps1": "powershell",
            }
            for path in paths:
                if path in result:
                    continue
                ext = os.path.splitext(path)[1].lower()
                lang = ext_map.get(ext, "")
                if lang:
                    result[path] = lang
        return result

    def _languages_from_file_languages(self, file_languages: dict[str, str]) -> dict[str, int]:
        """Compute language -> file count from stored file language metadata."""
        counts: dict[str, int] = {}
        for lang in file_languages.values():
            counts[lang] = counts.get(lang, 0) + 1
        return counts

    def _repo_slug(self, owner: str, name: str) -> str:
        """Stable slug for file paths (same as IndexStore._repo_slug)."""
        safe_owner = self._safe_repo_component(owner, "owner")
        safe_name = self._safe_repo_component(name, "name")
        return f"{safe_owner}-{safe_name}"

    def _safe_repo_component(self, value: str, field_name: str) -> str:
        """Validate/sanitize owner/name for filesystem paths (matches IndexStore._safe_repo_component)."""
        import re

        if not value or value in {".", ".."}:
            raise ValueError(f"Invalid {field_name}: {value!r}")
        if "/" in value or "\\" in value:
            raise ValueError(f"Path separator in {field_name}: {value!r}")
        sanitized = re.sub(r"[^A-Za-z0-9._-]", "-", value)
        sanitized = re.sub(r"-+", "-", sanitized).strip("-")
        if not sanitized:
            raise ValueError(f"Invalid {field_name}: sanitized to empty string")
        return sanitized

    # ── Migration ───────────────────────────────────────────────────

    def migrate_from_json(self, json_path: Path, owner: str, name: str) -> Optional["CodeIndex"]:
        """Read a JSON index file and populate the SQLite database.

        v1.106.0: serialises against concurrent save_index / migrate_from_json
        for the same repo via the ``indexwrite`` lock.
        """
        _ensure_index_store_deps()
        from . import process_locks

        if not json_path.exists():
            return None

        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            logger.warning("Failed to read JSON index for migration: %s", json_path)
            return None

        # Schema validation: require essential fields (matches original load_index)
        if not isinstance(data, dict) or "indexed_at" not in data:
            warn_key = (owner, name)
            if warn_key not in _MIGRATION_SCHEMA_WARNED:
                _MIGRATION_SCHEMA_WARNED.add(warn_key)
                logger.warning(
                    "Migration schema validation failed for %s/%s — missing required "
                    "fields (stale or corrupt JSON index; remove it with "
                    "`jcodemunch-mcp delete-index %s/%s`)",
                    owner, name, owner, name,
                )
            return None

        source_files = data.get("source_files", [])
        symbols = data.get("symbols", [])
        raw_file_languages = data.get("file_languages", {})

        # Backfill file_languages from symbols (same as original load_index)
        if not raw_file_languages:
            merged_fl = self._file_languages_for_paths(
                source_files, symbols, existing=None,
            )
        else:
            merged_fl = dict(raw_file_languages)

        # Compute languages from file_languages (same as original load_index)
        computed_languages = self._languages_from_file_languages(merged_fl)
        if not computed_languages:
            computed_languages = data.get("languages", {})

        # Preserve imports=None for pre-v1.3.0 indexes (v3 format had no imports field)
        has_imports_key = "imports" in data
        stored_imports = data.get("imports") if has_imports_key else None

        # Populate SQLite from JSON data — serialised via indexwrite lock so
        # we don't race a concurrent save_index from another process.
        lock_target = f"{owner}/{name}"
        storage_root = str(self.base_path)
        with process_locks.held(
            "indexwrite", lock_target, storage_root, wait_seconds=60.0,
        ) as got_lock:
            if not got_lock:
                detail = process_locks.current_holder_diagnostic(
                    "indexwrite", lock_target, storage_root,
                )
                raise RuntimeError(
                    f"Could not acquire index-write lock to migrate {lock_target} "
                    f"after 60s{detail}"
                )
            return self._migrate_from_json_locked(
                json_path, owner, name, data, source_files, symbols,
                merged_fl, computed_languages, has_imports_key, stored_imports,
            )

    def _migrate_from_json_locked(
        self,
        json_path: "Path",
        owner: str,
        name: str,
        data: dict,
        source_files: list,
        symbols: list,
        merged_fl: dict,
        computed_languages: dict,
        has_imports_key: bool,
        stored_imports,
    ) -> Optional["CodeIndex"]:
        """Inner body of migrate_from_json; runs under the indexwrite lock."""
        db_path = self._db_path(owner, name)
        conn = self._connect(db_path)
        try:
            conn.execute("BEGIN")
            if newer_format(conn) is not None:
                return None  # a read got here, over an index a newer version made
            _bump_content_generation(conn)
            # Write meta
            meta_keys = {
                "repo": data.get("repo", f"{owner}/{name}"),
                "owner": data.get("owner", owner),
                "name": data.get("name", name),
                "indexed_at": data["indexed_at"],
                "index_version": str(data.get("index_version", _INDEX_VERSION)),
                # A JSON index predates the generation stamp; 0 makes the
                # migrated copy re-parse once rather than inherit a claim.
                "parser_generation": str(data.get("parser_generation", 0) or 0),
                "git_head": data.get("git_head", ""),
                "source_root": data.get("source_root", ""),
                "git_root": data.get("git_root", ""),
                "source_roots": json.dumps(data.get("source_roots", []) or []),
                "display_name": data.get("display_name", name),
                "languages": json.dumps(computed_languages),
                "context_metadata": json.dumps(data.get("context_metadata", {})),
            }
            conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                list(meta_keys.items()),
            )

            # Write symbols
            if symbols:
                conn.executemany(
                    "INSERT OR REPLACE INTO symbols (id, file, name, kind, signature, summary, "
                    "docstring, line, end_line, byte_offset, byte_length, parent, "
                    "qualified_name, language, decorators, keywords, content_hash, "
                    "ecosystem_context, data, cyclomatic, max_nesting, param_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [self._symbol_dict_to_row(s) for s in symbols],
                )

            # Write files
            file_hashes = data.get("file_hashes", {})
            file_mtimes = data.get("file_mtimes", {})
            file_summaries = data.get("file_summaries", {})
            file_blob_shas = data.get("file_blob_shas", {})
            imports_map = data.get("imports", {})

            for fp in source_files:
                conn.execute(
                    "INSERT OR REPLACE INTO files (path, hash, mtime_ns, language, "
                    "summary, blob_sha, imports) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        fp,
                        file_hashes.get(fp, ""),
                        file_mtimes.get(fp),
                        merged_fl.get(fp, ""),
                        file_summaries.get(fp, ""),
                        file_blob_shas.get(fp, ""),
                        json.dumps(written_imports(imports_map.get(fp, []))),
                    ),
                )

            conn.commit()
        finally:
            conn.close()

        # Rename original JSON to .migrated
        migrated_path = json_path.with_suffix(".json.migrated")
        json_path.rename(migrated_path)

        # Clean up sidecars (naming: {slug}.meta.json, {slug}.json.sha256, {slug}.json.lock)
        slug = json_path.stem  # e.g. "local-test-abc123"
        for sidecar_name in (f"{slug}.meta.json", f"{slug}.json.sha256", f"{slug}.json.lock"):
            sidecar = json_path.parent / sidecar_name
            sidecar.unlink(missing_ok=True)

        return self.load_index(owner, name)


def _evict_result_cache(owner: str, name: str) -> None:
    """Drop this process's cached tool results for a repository after its index is written.

    The shared result LRU keys on ``owner/name`` and holds no index
    generation, so before this only the dispatcher's own index tools cleared
    it, and a write by any other caller in the process (refresh on read, the
    in-process watcher) left `find_references` and `get_blast_radius` serving
    answers from before the write. Process-local: another process's cache
    does not hear this.
    """
    try:
        from .token_tracker import result_cache_invalidate

        result_cache_invalidate(f"{owner}/{name}")
    except Exception:
        logger.debug("result cache eviction failed for %s/%s", owner, name, exc_info=True)
