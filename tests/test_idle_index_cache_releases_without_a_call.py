"""An idle cached index is released after its TTL with no further call (#1626, @mmashwani).

`JCODEMUNCH_INDEX_CACHE_TTL` swept the cache only inside `_cache_get` and
`_cache_put`, so a process that served a session and then went quiet (the
leaked-stdio-server case the TTL exists for, #375) kept its hydrated index for
its whole life: nothing ever called the cache again. With a positive TTL one
daemon timer now fires at the earliest expiry. With the TTL unset, zero,
negative or garbage no timer is ever created, the default install's behavior.
"""

from __future__ import annotations

import threading
import time
import weakref

import pytest

from jcodemunch_mcp.storage import sqlite_store as store

TIMER_NAME = "jcodemunch-index-cache-ttl"


class _Index:
    pass


@pytest.fixture(autouse=True)
def _clean_cache():
    store._cache_clear()
    yield
    store._cache_clear()
    # A timer that just fired can still be finishing; the next test counts threads.
    for t in _timers():
        t.join(3.0)


def _timers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == TIMER_NAME and t.is_alive()]


def _put_released(owner: str, name: str) -> threading.Event:
    released = threading.Event()
    index = _Index()
    weakref.finalize(index, released.set)
    store._cache_put(owner, name, 1, index)
    del index
    return released


def test_an_idle_index_is_released_with_no_later_call(monkeypatch):
    # The reporter's reproduction: nothing touches the cache after the put.
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "0.05")
    released = _put_released("repro", "idle")
    assert released.wait(3.0), "the expired index was still held with no further cache call"


def test_a_hit_before_expiry_keeps_it(monkeypatch):
    # A second of margin on each side, so a loaded CI box cannot flip it.
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "2")
    released = _put_released("repro", "busy")
    time.sleep(1.0)
    assert store._cache_get("repro", "busy", 1) is not None
    time.sleep(1.0)  # 2 s after the put, 1 s after the hit
    assert not released.is_set(), "a hit inside the TTL did not refresh it"
    assert released.wait(5.0)


@pytest.mark.parametrize("value", [None, "", "0", "-5", "soon"], ids=["unset", "empty", "zero", "negative", "garbage"])
def test_no_timer_exists_when_the_ttl_is_off(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("JCODEMUNCH_INDEX_CACHE_TTL", raising=False)
    else:
        monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", value)
    keep = _Index()
    store._cache_put("repro", "off", 1, keep)
    store._cache_get("repro", "off", 1)
    assert _timers() == []
    assert store._cache_get("repro", "off", 1) is keep


def test_one_timer_however_many_entries(monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "5")
    held = [_Index() for _ in range(10)]
    for i, idx in enumerate(held):
        store._cache_put("repro", f"many{i}", 1, idx)
        store._cache_get("repro", f"many{i}", 1)
    assert len(_timers()) == 1


def test_the_timer_ends_once_the_cache_is_empty(monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "0.05")
    released = _put_released("repro", "last")
    assert released.wait(3.0)
    deadline = time.monotonic() + 3.0
    while _timers() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _timers() == [], "the timer kept running over an empty cache"


def test_clearing_the_cache_stops_the_timer(monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "30")
    keep = _Index()
    store._cache_put("repro", "clear", 1, keep)
    assert len(_timers()) == 1
    store._cache_clear()
    deadline = time.monotonic() + 3.0
    while _timers() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _timers() == []


def _wait_no_timer():
    deadline = time.monotonic() + 3.0
    while _timers() and time.monotonic() < deadline:
        time.sleep(0.02)
    return _timers()


def test_removing_the_last_index_stops_the_timer(monkeypatch):
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "30")
    keep = _Index()
    store._cache_put("repro", "evict", 1, keep)
    assert len(_timers()) == 1
    store._cache_evict("repro", "evict")
    assert _wait_no_timer() == []


def test_a_ttl_turned_on_later_arms_on_the_next_hit(monkeypatch):
    monkeypatch.delenv("JCODEMUNCH_INDEX_CACHE_TTL", raising=False)
    released = _put_released("repro", "later")
    assert _timers() == []
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "0.05")
    assert store._cache_get("repro", "later", 1) is not None
    assert released.wait(3.0)


def test_a_timer_that_cannot_start_does_not_fail_the_put(monkeypatch, caplog):
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "30")

    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Timer, "start", refuse)
    keep = _Index()
    store._cache_put("repro", "nothread", 1, keep)
    assert store._cache_get("repro", "nothread", 1) is keep
    assert store._idle_timer is None
    assert "could not start the idle index-cache timer" in caplog.text


def test_a_timer_that_keeps_failing_logs_its_traceback_once(monkeypatch, caplog):
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "30")
    monkeypatch.setattr(store, "_idle_timer_start_failed", False, raising=False)

    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Timer, "start", refuse)
    keep = [_Index() for _ in range(3)]
    for i, idx in enumerate(keep):
        store._cache_put("repro", f"flood{i}", 1, idx)
    records = [r for r in caplog.records if "idle index-cache timer" in r.getMessage()]
    assert len(records) == 3
    assert [bool(r.exc_info) for r in records] == [True, False, False]
