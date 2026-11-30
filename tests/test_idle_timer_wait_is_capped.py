"""The idle index-cache timer never waits longer than one day at a time (L-376).

#1626's timer waited for the whole TTL in one `threading.Timer`. On Windows a
wait past about 49.7 days raises OverflowError inside the timer thread, so a
large `JCODEMUNCH_INDEX_CACHE_TTL` (or `inf`) killed the timer and the idle
index was never released. Each wait is now capped at one day; a timer that
fires before the expiry finds nothing stale and arms again.
"""

from __future__ import annotations

import threading
import time

import pytest

from jcodemunch_mcp.storage import sqlite_store as store

TIMER_NAME = "jcodemunch-index-cache-ttl"
ONE_DAY = 86400.0


class _Index:
    pass


@pytest.fixture(autouse=True)
def _clean_cache():
    store._cache_clear()
    yield
    store._cache_clear()
    for t in _timers():
        t.join(3.0)


def _timers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == TIMER_NAME and t.is_alive()]


def test_no_single_wait_is_longer_than_a_day(monkeypatch):
    # 4294968 s is just past the Windows wait limit; 1e9 and inf are far past it.
    for ttl in ("4294968", "1e9", "inf"):
        monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", ttl)
        store._cache_put("cap", ttl, 1, _Index())
        timer = store._idle_timer
        assert timer is not None, ttl
        assert timer.interval <= ONE_DAY + 0.02, (ttl, timer.interval)
        store._cache_clear()


def test_a_large_ttl_does_not_kill_the_timer_thread(monkeypatch):
    # On Windows the uncapped wait raised OverflowError in the thread and it died.
    errors: list[BaseException] = []
    monkeypatch.setattr(threading, "excepthook", lambda a: errors.append(a.exc_value))
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "1e9")
    store._cache_put("cap", "alive", 1, _Index())
    time.sleep(0.3)
    assert not errors, errors
    assert _timers(), "the idle timer thread died"


def test_a_capped_wait_that_ends_early_rearms_and_keeps_the_index(monkeypatch):
    # The cap shortened to 0.05 s stands in for a day passing: the timer fires
    # well before the TTL, evicts nothing, and arms again.
    monkeypatch.setattr(store, "_IDLE_TIMER_MAX_WAIT", 0.05, raising=False)
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "1e9")
    keep = _Index()
    store._cache_put("cap", "early", 1, keep)
    with store._cache_lock:
        first = store._idle_timer

    # `_idle_timer_fired` clears the timer and arms its replacement inside one
    # hold of `_cache_lock`, so the timer is read under that lock: an unlocked
    # read can land between the two steps and see None (ubuntu CI did).
    def armed_timer():
        with store._cache_lock:
            return store._idle_timer

    deadline = time.monotonic() + 3.0
    current = armed_timer()
    while current is first and time.monotonic() < deadline:
        time.sleep(0.02)
        current = armed_timer()
    assert current is not first, "the timer did not fire and re-arm"
    assert current is not None, "the fire left no timer armed"
    assert current.interval <= 0.07
    assert store._cache_get("cap", "early", 1) is keep
