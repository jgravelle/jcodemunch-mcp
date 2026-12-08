"""Summarizer requests survive a model that refuses ``temperature`` (#1722, #1723).

Reported by @BaGRoS in #1721. With ``summarizer_model`` set to Claude Haiku
5.5, the Anthropic summarizer's ``temperature=0.0`` was refused (a client-side
``TypeError`` on SDK 2.x, a 400 from the API on older SDKs) and every batch
fell back to the signature. The OpenAI-compatible summarizer had the same
hardcoded value, and sent ``max_tokens`` on ``/chat/completions``, which
OpenAI's reasoning models reject in favor of ``max_completion_tokens``.

The default is unchanged: 0.0 is sent. A refusal retries that batch once
without it and records the model for the process. ``summarizer_temperature``
sets the value; ``null`` never sends one. The chat token-limit key is chosen
by endpoint.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from jcodemunch_mcp import config as config_module
from jcodemunch_mcp.parser import Symbol
from jcodemunch_mcp.summarizer import batch_summarize as bs
from jcodemunch_mcp.summarizer.batch_summarize import BatchSummarizer, OpenAIBatchSummarizer

_GET = "jcodemunch_mcp.summarizer.batch_summarize._config.get"
_HAIKU_TYPEERROR = TypeError("Messages.create() got an unexpected keyword argument 'temperature'")


class _BadRequest(Exception):
    """The shape of the Anthropic SDK's 400: ``status_code`` on the exception."""

    status_code = 400


def _refused() -> set:
    return getattr(bs, "_TEMPERATURE_REFUSED", set())


@pytest.fixture(autouse=True)
def _forget_refusals():
    _refused().clear()
    yield
    _refused().clear()


def _sym(name: str = "multiply") -> Symbol:
    return Symbol(
        id=f"t::{name}", file="t.py", name=name, qualified_name=name,
        kind="function", language="python", signature=f"def {name}(a, b):",
    )


def _config_with(**values):
    def fake_get(key, default=None, **kwargs):
        return values.get(key, default)
    return fake_get


def _ok_message():
    ok = MagicMock()
    ok.content = [MagicMock(text="1. Multiplies two numbers.")]
    return ok


def _anthropic(model="claude-haiku-4-5-20251001", side_effect=None):
    """A summarizer whose client records every ``messages.create`` call."""
    with patch.object(BatchSummarizer, "_init_client"):
        s = BatchSummarizer()
    s.model = model
    s.base_url = None
    ok = _ok_message()
    s.client = MagicMock()
    s.client.messages.create.side_effect = side_effect or (lambda **kw: ok)
    return s


def _batch(s, **config):
    sym = _sym()
    with patch(_GET, side_effect=_config_with(**config)):
        s._summarize_one_batch([sym])
    return sym


def _calls(s):
    return [c.kwargs for c in s.client.messages.create.call_args_list]


def _refuses_temperature(error):
    ok = _ok_message()

    def create(**kw):
        if "temperature" in kw:
            raise error
        return ok
    return create


def test_the_default_anthropic_request_is_unchanged():
    s = _anthropic()
    _batch(s)
    calls = _calls(s)
    assert calls == [{
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 500,
        "messages": calls[0]["messages"],
        "temperature": 0.0,
    }]


def test_a_configured_temperature_is_sent():
    s = _anthropic()
    _batch(s, summarizer_temperature=0.3)
    assert _calls(s)[0]["temperature"] == 0.3


def test_null_never_sends_one():
    s = _anthropic()
    _batch(s, summarizer_temperature=None)
    assert len(_calls(s)) == 1 and "temperature" not in _calls(s)[0]


@pytest.mark.parametrize(
    "error",
    [_HAIKU_TYPEERROR, _BadRequest("invalid_request_error: temperature is deprecated for this model")],
    ids=["sdk-typeerror", "api-400"],
)
def test_a_refused_temperature_is_retried_once_without_it(error):
    s = _anthropic(model="claude-haiku-5-5", side_effect=_refuses_temperature(error))
    sym = _batch(s)
    calls = _calls(s)
    assert len(calls) == 2, calls
    assert calls[0]["temperature"] == 0.0 and "temperature" not in calls[1]
    assert sym.summary == "Multiplies two numbers."


def test_the_refusal_is_remembered_for_that_model_only():
    s = _anthropic(model="claude-haiku-5-5", side_effect=_refuses_temperature(_HAIKU_TYPEERROR))
    _batch(s)
    _batch(s)
    assert len(_calls(s)) == 3  # two for the first batch, one for the second
    assert "temperature" not in _calls(s)[2]
    other = _anthropic(model="claude-haiku-4-5-20251001")
    _batch(other)
    assert _calls(other)[0]["temperature"] == 0.0


@pytest.mark.parametrize(
    "error",
    [_BadRequest("invalid_request_error: max_tokens too large"), RuntimeError("503 overloaded"),
     TypeError("unexpected keyword argument 'messages'")],
    ids=["other-400", "server-error", "other-typeerror"],
)
def test_any_other_failure_is_not_retried(error):
    def create(**kw):
        raise error
    s = _anthropic(side_effect=create)
    sym = _batch(s)
    assert len(_calls(s)) == 1
    assert not _refused()
    assert sym.summary  # fell back to the signature


def _openai(api_base: str, wire: str = "chat", post=None, **config):
    config.setdefault("allow_remote_summarizer", True)
    with patch.dict("os.environ", {"OPENAI_API_BASE": api_base, "OPENAI_WIRE_API": wire}, clear=True), \
            patch(_GET, side_effect=_config_with(**config)), \
            patch.object(OpenAIBatchSummarizer, "_init_client"):
        s = OpenAIBatchSummarizer()
    if wire == "chat":
        body = {"choices": [{"message": {"content": "1. Multiplies."}}]}
    else:
        body = {"output": [{"content": [{"type": "output_text", "text": "1. Multiplies."}]}]}
    s.client = MagicMock()
    s.client.post.side_effect = post or (
        lambda url, json: httpx.Response(200, json=body, request=httpx.Request("POST", url))
    )
    return s


def _openai_batch(s, **config):
    config.setdefault("allow_remote_summarizer", True)
    with patch(_GET, side_effect=_config_with(**config)):
        s.summarize_batch([_sym()])
    return [c.kwargs["json"] for c in s.client.post.call_args_list]


@pytest.mark.parametrize("wire", ["chat", "responses"])
def test_the_default_openai_request_is_unchanged(wire):
    payload = _openai_batch(_openai("http://localhost:11434/v1", wire=wire))[0]
    assert payload["temperature"] == 0.0


@pytest.mark.parametrize("wire", ["chat", "responses"])
def test_openai_null_never_sends_one(wire):
    payload = _openai_batch(_openai("http://localhost:11434/v1", wire=wire), summarizer_temperature=None)[0]
    assert "temperature" not in payload


def test_an_openai_400_naming_temperature_is_retried_once_and_remembered():
    body = {"choices": [{"message": {"content": "1. Multiplies."}}]}

    def post(url, json):
        req = httpx.Request("POST", url)
        if "temperature" in json:
            return httpx.Response(400, json={"error": {"message": "Unsupported parameter: 'temperature'"}}, request=req)
        return httpx.Response(200, json=body, request=req)

    s = _openai("https://api.openai.com/v1", post=post)
    first = _openai_batch(s)
    assert len(first) == 2 and "temperature" in first[0] and "temperature" not in first[1]
    s.client.post.reset_mock()
    assert "temperature" not in _openai_batch(s)[0]


def test_an_openai_400_about_something_else_is_not_retried():
    def post(url, json):
        return httpx.Response(
            400, json={"error": {"message": "context length exceeded"}}, request=httpx.Request("POST", url)
        )

    s = _openai("https://api.openai.com/v1", post=post)
    assert len(_openai_batch(s)) == 1
    assert not _refused()


@pytest.mark.parametrize(
    ("api_base", "key"),
    [
        ("https://api.openai.com/v1", "max_completion_tokens"),
        ("https://my-resource.openai.azure.com/openai/v1", "max_completion_tokens"),
        ("http://localhost:11434/v1", "max_tokens"),
        ("https://api.anthropic.com/v1", "max_tokens"),
        ("https://openrouter.ai/api/v1", "max_tokens"),
    ],
)
def test_the_chat_token_limit_key_is_the_one_the_endpoint_accepts(api_base, key):
    payload = _openai_batch(_openai(api_base))[0]
    other = {"max_tokens", "max_completion_tokens"} - {key}
    assert payload[key] == 500, payload
    assert not other & set(payload), payload


def test_the_responses_api_keeps_max_output_tokens():
    payload = _openai_batch(_openai("https://api.openai.com/v1", wire="responses"))[0]
    assert payload["max_output_tokens"] == 500
    assert not {"max_tokens", "max_completion_tokens"} & set(payload)


def test_naming_max_completion_tokens_in_extra_body_stops_max_tokens():
    s = _openai("https://gateway.example.com/v1", openai_extra_body={"max_completion_tokens": 800})
    payload = _openai_batch(s, openai_extra_body={"max_completion_tokens": 800})[0]
    assert payload["max_completion_tokens"] == 800
    assert "max_tokens" not in payload


def test_summarizer_temperature_is_a_config_key_defaulting_to_zero():
    assert config_module.DEFAULTS["summarizer_temperature"] == 0.0
    assert config_module.ENV_VAR_MAPPING["JCODEMUNCH_SUMMARIZER_TEMPERATURE"] == "summarizer_temperature"
    assert '"summarizer_temperature"' in config_module.generate_template()


def _real_anthropic_call(tmp_path, monkeypatch, config_text=None, env=None):
    """One batch through the real loader: no mock of ``_config.get``."""
    if config_text is not None:
        (tmp_path / "config.jsonc").write_text(config_text, encoding="utf-8")
    if env is not None:
        monkeypatch.setenv("JCODEMUNCH_SUMMARIZER_TEMPERATURE", env)
    config_module.load_config(str(tmp_path), create_missing=False)
    with patch.object(BatchSummarizer, "_init_client"):
        s = BatchSummarizer()
    s.model, s.base_url = "claude-haiku-4-5-20251001", None
    s.client = MagicMock()
    s.client.messages.create.return_value = _ok_message()
    s._summarize_one_batch([_sym()])
    return s.client.messages.create.call_args.kwargs


def test_the_env_var_reaches_the_request_through_the_real_loader(tmp_path, monkeypatch, caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        kwargs = _real_anthropic_call(tmp_path, monkeypatch, env="0.2")
    assert kwargs["temperature"] == 0.2
    assert not [r for r in caplog.records if "0.2" in r.getMessage()]


def test_a_config_file_null_reaches_the_request_through_the_real_loader(tmp_path, monkeypatch):
    kwargs = _real_anthropic_call(tmp_path, monkeypatch, config_text='{"summarizer_temperature": null}')
    assert "temperature" not in kwargs


def test_the_real_loader_default_sends_zero(tmp_path, monkeypatch):
    assert _real_anthropic_call(tmp_path, monkeypatch)["temperature"] == 0.0


def _openai_400_then(retry_status: int, message: str, echo: str = "", param=None):
    body_ok = {"choices": [{"message": {"content": "1. Multiplies."}}]}

    def post(url, json):
        req = httpx.Request("POST", url)
        if "temperature" in json:
            err = {"message": message}
            if param:
                err["param"] = param
            return httpx.Response(400, json={"error": err, "input": echo}, request=req)
        if retry_status == 200:
            return httpx.Response(200, json=body_ok, request=req)
        return httpx.Response(retry_status, json={"error": {"message": message}}, request=req)
    return post


def test_an_echoed_prompt_naming_temperature_is_not_a_refusal():
    """The body echoes user source; only the server's own message is read."""
    post = _openai_400_then(200, "context length exceeded", echo="# temperature is deprecated here\ndef convert_temperature(): ...")
    s = _openai("https://api.openai.com/v1", post=post)
    assert len(_openai_batch(s)) == 1
    assert not _refused()


def test_an_out_of_range_value_is_not_read_as_a_refusal():
    s = _openai("https://api.openai.com/v1", post=_openai_400_then(200, "temperature must be <= 2"))
    assert len(_openai_batch(s, summarizer_temperature=5)) == 1
    assert not _refused()


def test_a_param_field_naming_temperature_is_a_refusal():
    s = _openai("https://api.openai.com/v1", post=_openai_400_then(200, "Unsupported value.", param="temperature"))
    assert len(_openai_batch(s)) == 2
    assert _refused()


def test_nothing_is_remembered_when_the_retry_also_fails():
    post = _openai_400_then(400, "Unsupported parameter: 'temperature' is not supported with this model.")
    s = _openai("https://api.openai.com/v1", post=post)
    assert len(_openai_batch(s)) == 2
    assert not _refused()


def test_an_anthropic_retry_that_fails_remembers_nothing():
    def create(**kw):
        if "temperature" in kw:
            raise _HAIKU_TYPEERROR
        raise RuntimeError("503 overloaded")
    s = _anthropic(model="claude-haiku-5-5", side_effect=create)
    _batch(s)
    assert len(_calls(s)) == 2
    assert not _refused()
