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
    monkeypatch.setenv("JCODEMUNCH_INDEX_CACHE_TTL", "0.4")
    released = _put_released("repro", "busy")
    time.sleep(0.25)
    assert store._cache_get("repro", "busy", 1) is not None
    time.sleep(0.25)  # 0.5 s after the put, 0.25 s after the hit
    assert not released.is_set(), "a hit inside the TTL did not refresh it"
    assert released.wait(3.0)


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
