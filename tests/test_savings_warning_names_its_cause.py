"""A savings write that fails logs the exception that failed it.

`_merge_batch` returns its failure for the caller to log AFTER the caller has
released its own lock, i.e. outside the `except` block that caught it. A bare
`exc_info=True` there finds no active exception, and logging prints
`NoneType: None` where the cause belongs. A benchmark replay hit exactly that:
"Savings file ... could not be written; counts kept for the next write"
followed by `NoneType: None`, with no WinError to say why.
"""
import json
import logging

from jcodemunch_mcp.storage import token_tracker as tt


def _fail_replace(*a, **k):
    raise PermissionError(5, "Access is denied", "_savings.json")


def test_a_failed_write_logs_the_exception_that_failed_it(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(tt, "_share_savings", lambda *a, **k: None)
    (tmp_path / "_savings.json").write_text(json.dumps({"total_tokens_saved": 500}), encoding="utf-8")
    st = tt._State()
    st._ensure_loaded(str(tmp_path))
    monkeypatch.setattr(tt.os, "replace", _fail_replace)
    with caplog.at_level(logging.WARNING, logger=tt.logger.name):
        for _ in range(3):
            st.add(10, str(tmp_path), "search_symbols")
    monkeypatch.undo()
    records = [r for r in caplog.records if "could not be written" in r.getMessage()]
    assert records, "the failed write must warn"
    rec = records[0]
    assert rec.exc_info and rec.exc_info[0] is PermissionError, (
        "the warning must carry the exception that failed the write, not an empty exc_info"
    )
    text = caplog.text
    assert "NoneType: None" not in text
    assert "Access is denied" in text


def test_every_deferred_failure_captures_its_exception():
    """The other `exc_info=True` failures in `_merge_batch` share the helper, so
    the rule is asserted on the helper: called inside an `except`, it keeps the
    exception; called with no exception active, it keeps nothing."""
    out = None
    try:
        raise OSError(13, "denied")
    except OSError:
        out = tt._deferred_exc_info(True)
    assert isinstance(out, OSError)
    assert tt._deferred_exc_info(True) is False
    assert tt._deferred_exc_info(False) is False
