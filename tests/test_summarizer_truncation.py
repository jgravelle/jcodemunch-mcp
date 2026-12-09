"""A summarizer answer cut off at the output limit is detected, not kept.

Reported by @BaGRoS on #1721 (and on jdocmunch #240): with a thinking model
the output budget ran out mid-answer on about 40% of batches. Nothing read
``stop_reason`` or ``finish_reason``, so the cut-off line was kept as a
summary, the missing lines fell back to the signature, and the run logged
nothing because the degradation warning waits for 50% fallbacks.

Now a truncated answer is retried once with room to finish (thinking off where
the endpoint is Anthropic's, twice the budget everywhere). The model is
remembered when the retry finishes. A batch still cut off after the retry
drops its partial last line, and the run warns with a count however few
batches were cut. The native Anthropic path reads text blocks by type, so a
leading thinking block is not read as the answer.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from jcodemunch_mcp.parser import Symbol
from jcodemunch_mcp.summarizer import batch_summarize as bs
from jcodemunch_mcp.summarizer.batch_summarize import (
    BatchSummarizer,
    OpenAIBatchSummarizer,
)

_GET = "jcodemunch_mcp.summarizer.batch_summarize._config.get"


def _remembered() -> set:
    return getattr(bs, "_TRUNCATION_RETRY_FIRST", set())


@pytest.fixture(autouse=True)
def _forget():
    _remembered().clear()
    getattr(bs, "_TRUNCATION_RETRY_FUTILE", set()).clear()
    bs._TEMPERATURE_REFUSED.clear()
    yield
    _remembered().clear()
    getattr(bs, "_TRUNCATION_RETRY_FUTILE", set()).clear()
    bs._TEMPERATURE_REFUSED.clear()


def _syms(n: int = 2) -> list[Symbol]:
    return [
        Symbol(
            id=f"t::f{i}",
            file="t.py",
            name=f"f{i}",
            qualified_name=f"f{i}",
            kind="function",
            language="python",
            signature=f"def f{i}(a, b):",
        )
        for i in range(1, n + 1)
    ]


def _config_with(**values):
    def fake_get(key, default=None, **kwargs):
        return values.get(key, default)

    return fake_get


def _message(text: str, stop_reason: str = "end_turn", thinking_first: bool = False):
    blocks = [SimpleNamespace(type="text", text=text)]
    if thinking_first:
        blocks.insert(0, SimpleNamespace(type="thinking", thinking="Let me think."))
    return SimpleNamespace(content=blocks, stop_reason=stop_reason)


_CUT = "1. Adds two numbers.\n2. Multiplies two num"
_WHOLE = "1. Adds two numbers.\n2. Multiplies two numbers."


def _anthropic(replies):
    """A summarizer whose client answers each ``messages.create`` from *replies*."""
    with patch.object(BatchSummarizer, "_init_client"):
        s = BatchSummarizer()
    s.model = "claude-haiku-5-5"
    s.base_url = None
    s.client = MagicMock()
    queue = list(replies)

    def create(**kw):
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    s.client.messages.create.side_effect = create
    return s


def _run(s, syms, **config):
    with patch(_GET, side_effect=_config_with(**config)):
        s._summarize_one_batch(syms)


def _calls(s):
    return [c.kwargs for c in s.client.messages.create.call_args_list]


def test_an_answer_that_finished_is_one_unchanged_request():
    s = _anthropic([_message(_WHOLE)])
    syms = _syms()
    _run(s, syms)
    calls = _calls(s)
    assert len(calls) == 1
    assert "thinking" not in calls[0] and "extra_body" not in calls[0]
    assert calls[0]["max_tokens"] == 500
    assert [x.summary for x in syms] == ["Adds two numbers.", "Multiplies two numbers."]


def test_a_cut_off_answer_is_retried_with_thinking_off_and_twice_the_budget():
    s = _anthropic([_message(_CUT, "max_tokens"), _message(_WHOLE)])
    syms = _syms()
    _run(s, syms)
    first, retry = _calls(s)
    assert "extra_body" not in first
    assert retry["extra_body"] == {"thinking": {"type": "disabled"}}
    assert retry["max_tokens"] == 1000
    assert [x.summary for x in syms] == ["Adds two numbers.", "Multiplies two numbers."]


def test_a_retry_that_finished_is_remembered_for_that_model():
    s = _anthropic([_message(_CUT, "max_tokens"), _message(_WHOLE)])
    _run(s, _syms())
    s.client.messages.create.reset_mock()
    s.client.messages.create.side_effect = lambda **kw: _message(_WHOLE)
    _run(s, _syms())
    (only,) = _calls(s)
    assert only["extra_body"] == {"thinking": {"type": "disabled"}}
    assert only["max_tokens"] == 1000


def test_a_batch_still_cut_off_drops_its_partial_last_line(caplog):
    s = _anthropic([_message(_CUT, "max_tokens")])
    syms = _syms()
    _run(s, syms)
    assert syms[0].summary == "Adds two numbers."
    assert syms[1].summary == bs.signature_fallback(syms[1])
    assert syms[1].summary != "Multiplies two num"
    assert not _remembered()


def test_a_retry_that_raises_keeps_the_complete_lines_and_is_not_a_failure():
    s = _anthropic([_message(_CUT, "max_tokens"), RuntimeError("boom")])
    syms = _syms()
    _run(s, syms)
    assert syms[0].summary == "Adds two numbers."
    assert syms[1].summary == bs.signature_fallback(syms[1])
    assert s._consecutive_failures == 0
    assert not _remembered()


@pytest.mark.parametrize(
    "retry", [RuntimeError("thinking is not a valid argument"), "cut"]
)
def test_a_retry_that_did_not_help_is_not_repeated_on_later_batches(retry):
    retry_reply = _message(_CUT, "max_tokens") if retry == "cut" else retry
    s = _anthropic([_message(_CUT, "max_tokens"), retry_reply])
    _run(s, _syms())
    assert len(_calls(s)) == 2
    s.client.messages.create.reset_mock()
    s.client.messages.create.side_effect = lambda **kw: _message(_CUT, "max_tokens")
    _run(s, _syms())
    (only,) = _calls(s)
    assert "extra_body" not in only


def test_one_cut_off_batch_in_many_is_warned_with_a_count(caplog):
    # Ten batches answered in order: nine finish, the tenth is cut twice.
    s = _anthropic([_message(_WHOLE)])
    s.client.messages.create.side_effect = [_message(_WHOLE)] * 9 + [
        _message(_CUT, "max_tokens")
    ] * 2
    caplog.set_level(logging.WARNING, logger=bs.logger.name)
    with patch(_GET, side_effect=_config_with(summarizer_concurrency=1)):
        s.summarize_batch(_syms(20), batch_size=2)
    warnings = [
        r.getMessage() for r in caplog.records if "output limit" in r.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    assert "1 of 10 batches (1 of them after a retry" in warnings[0]


def test_a_thinking_block_ahead_of_the_text_is_not_read_as_the_answer():
    s = _anthropic([_message(_WHOLE, thinking_first=True)])
    syms = _syms()
    _run(s, syms)
    assert [x.summary for x in syms] == ["Adds two numbers.", "Multiplies two numbers."]
    assert s._consecutive_failures == 0


def test_a_temperature_refusal_and_a_cut_off_both_resolve():
    refusal = TypeError(
        "Messages.create() got an unexpected keyword argument 'temperature'"
    )

    def create(**kw):
        if "temperature" in kw:
            raise refusal
        if "extra_body" not in kw:
            return _message(_CUT, "max_tokens")
        return _message(_WHOLE)

    s = _anthropic([_message(_WHOLE)])
    s.client.messages.create.side_effect = create
    syms = _syms()
    _run(s, syms)
    assert [x.summary for x in syms] == ["Adds two numbers.", "Multiplies two numbers."]


# --- OpenAI-compatible ------------------------------------------------------


def _chat_body(text: str, finish: str = "stop") -> dict:
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}]}


def _openai(api_base, bodies, wire="chat", **config):
    config.setdefault("allow_remote_summarizer", True)
    with (
        patch.dict(
            "os.environ",
            {"OPENAI_API_BASE": api_base, "OPENAI_WIRE_API": wire},
            clear=True,
        ),
        patch(_GET, side_effect=_config_with(**config)),
        patch.object(OpenAIBatchSummarizer, "_init_client"),
    ):
        s = OpenAIBatchSummarizer()
    queue = list(bodies)

    def post(url, json):
        body = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    s.client = MagicMock()
    s.client.post.side_effect = post
    return s


def _openai_run(s, syms, **config):
    config.setdefault("allow_remote_summarizer", True)
    with patch(_GET, side_effect=_config_with(**config)):
        s._summarize_one_batch(syms)
    return [c.kwargs["json"] for c in s.client.post.call_args_list]


def test_a_chat_answer_cut_at_length_is_retried_at_twice_the_budget():
    s = _openai(
        "https://gateway.example.com/v1",
        [_chat_body(_CUT, "length"), _chat_body(_WHOLE)],
    )
    syms = _syms()
    first, retry = _openai_run(s, syms)
    assert first["max_tokens"] == 500 and retry["max_tokens"] == 1000
    assert "thinking" not in retry
    assert [x.summary for x in syms] == ["Adds two numbers.", "Multiplies two numbers."]


def test_the_anthropic_compatibility_endpoint_also_turns_thinking_off():
    s = _openai(
        "https://api.anthropic.com/v1", [_chat_body(_CUT, "length"), _chat_body(_WHOLE)]
    )
    _, retry = _openai_run(s, _syms())
    assert retry["thinking"] == {"type": "disabled"}


def test_the_user_extra_body_wins_over_the_retry():
    extra = {"thinking": {"type": "enabled", "budget_tokens": 1024}, "max_tokens": 4000}
    s = _openai(
        "https://api.anthropic.com/v1",
        [_chat_body(_CUT, "length"), _chat_body(_WHOLE)],
        openai_extra_body=extra,
    )
    _, retry = _openai_run(s, _syms(), openai_extra_body=extra)
    assert retry["thinking"] == extra["thinking"]
    assert retry["max_tokens"] == 4000


def test_a_chat_batch_still_cut_off_drops_its_partial_last_line():
    s = _openai("https://gateway.example.com/v1", [_chat_body(_CUT, "length")])
    syms = _syms()
    _openai_run(s, syms)
    assert syms[0].summary == "Adds two numbers."
    assert syms[1].summary == bs.signature_fallback(syms[1])


def test_a_responses_answer_cut_at_max_output_tokens_is_retried():
    cut = {
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "output": [{"content": [{"type": "output_text", "text": _CUT}]}],
    }
    whole = {"output": [{"content": [{"type": "output_text", "text": _WHOLE}]}]}
    s = _openai("https://api.openai.com/v1", [cut, whole], wire="responses")
    syms = _syms()
    first, retry = _openai_run(s, syms)
    assert first["max_output_tokens"] == 500 and retry["max_output_tokens"] == 1000
    assert [x.summary for x in syms] == ["Adds two numbers.", "Multiplies two numbers."]


def test_a_chat_answer_that_finished_is_one_request():
    s = _openai("https://gateway.example.com/v1", [_chat_body(_WHOLE)])
    assert len(_openai_run(s, _syms())) == 1


# --- Gemini -----------------------------------------------------------------


def _gemini(text: str, finish):
    with patch.object(bs.GeminiBatchSummarizer, "_init_client"):
        s = bs.GeminiBatchSummarizer()
    reply = SimpleNamespace(
        text=text, candidates=[SimpleNamespace(finish_reason=finish)]
    )
    s.client = MagicMock()
    s.client.generate_content.return_value = reply
    return s


@pytest.mark.parametrize(
    "finish", ["MAX_TOKENS", SimpleNamespace(name="MAX_TOKENS"), 2]
)
def test_a_gemini_answer_cut_at_max_tokens_drops_its_partial_last_line(finish):
    s = _gemini(_CUT, finish)
    syms = _syms()
    _run(s, syms)
    assert syms[0].summary == "Adds two numbers."
    assert syms[1].summary == bs.signature_fallback(syms[1])
    assert s._truncated_batches == 1


def test_a_gemini_answer_that_finished_keeps_every_line():
    s = _gemini(_WHOLE, SimpleNamespace(name="STOP"))
    syms = _syms()
    _run(s, syms)
    assert [x.summary for x in syms] == ["Adds two numbers.", "Multiplies two numbers."]


class _Overloaded(Exception):
    status_code = 529


@pytest.mark.parametrize(
    "error", [_Overloaded("overloaded"), TimeoutError("read timed out")]
)
def test_a_transient_retry_failure_does_not_stop_later_retries(error):
    s = _anthropic([_message(_CUT, "max_tokens"), error])
    _run(s, _syms())
    assert not getattr(bs, "_TRUNCATION_RETRY_FUTILE", set())
    s.client.messages.create.reset_mock()
    s.client.messages.create.side_effect = [
        _message(_CUT, "max_tokens"),
        _message(_WHOLE),
    ]
    syms = _syms()
    _run(s, syms)
    assert len(_calls(s)) == 2
    assert syms[1].summary == "Multiplies two numbers."


def test_an_openai_retry_that_was_cut_off_too_is_not_repeated():
    s = _openai("https://gateway.example.com/v1", [_chat_body(_CUT, "length")])
    assert len(_openai_run(s, _syms())) == 2
    s.client.post.reset_mock()
    assert len(_openai_run(s, _syms())) == 1


def test_a_batch_sent_with_room_from_the_start_counts_as_retried(caplog):
    s = _anthropic([_message(_CUT, "max_tokens"), _message(_WHOLE)])
    _run(s, _syms())
    s.client.messages.create.side_effect = lambda **kw: _message(_CUT, "max_tokens")
    caplog.set_level(logging.WARNING, logger=bs.logger.name)
    with patch(_GET, side_effect=_config_with(summarizer_concurrency=1)):
        s.summarize_batch(_syms(2), batch_size=2)
    warnings = [
        r.getMessage() for r in caplog.records if "output limit" in r.getMessage()
    ]
    assert "(1 of them after a retry" in warnings[-1]


def test_the_native_retry_works_on_an_sdk_without_the_thinking_keyword():
    """anthropic>=0.40 is the floor, and the ``thinking`` keyword came later."""

    def create(**kw):
        if "thinking" in kw:
            raise TypeError(
                "Messages.create() got an unexpected keyword argument 'thinking'"
            )
        return _message(_WHOLE) if "extra_body" in kw else _message(_CUT, "max_tokens")

    s = _anthropic([_message(_WHOLE)])
    s.client.messages.create.side_effect = create
    syms = _syms()
    _run(s, syms)
    assert [x.summary for x in syms] == ["Adds two numbers.", "Multiplies two numbers."]
