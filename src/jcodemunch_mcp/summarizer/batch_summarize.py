"""Three-tier summarization: docstring > AI provider > signature fallback."""

import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

from .. import config as _config
from ..parser.symbols import Symbol
from ..key_files import mask_text_of
from ..private_keys import NO_KEYS, KeyPieces, key_pieces, may_hold_a_piece
from ..redact import redact_text
from ..security import resolve_within
from .xml_doc import unwrap_xml_doc_summary

logger = logging.getLogger(__name__)

_LOCALHOST_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_AUTO_DETECT_ORDER = [
    ("ANTHROPIC_API_KEY", "anthropic"),
    ("GOOGLE_API_KEY", "gemini"),
    ("OPENAI_API_BASE", "openai"),
    ("MINIMAX_API_KEY", "minimax"),
    ("ZHIPUAI_API_KEY", "glm"),
    ("OPENROUTER_API_KEY", "openrouter"),
]
# The model an OpenAI summarizer uses when neither OPENAI_MODEL nor
# `summarizer_model` names one. OpenAI retires gpt-4o-mini on 2027-01-14 and
# names gpt-6-luna as its replacement (developers.openai.com deprecations,
# notice of 2026-10-14).
OPENAI_DEFAULT_MODEL = "gpt-6-luna"
# The default for any other OpenAI-compatible base (a local server, a
# self-hosted gateway), which does not serve OpenAI's hosted models.
OPENAI_LOCAL_DEFAULT_MODEL = "qwen3-coder"
_OPENAI_HOSTED_HOST = "api.openai.com"


def openai_default_model(base_url: Optional[str]) -> str:
    """The model sent when nothing names one, decided by the base URL.

    The one rule: `_create_summarizer` sends it and `config --check` reports it,
    so the two cannot disagree. No base, or an OpenAI host (api.openai.com or a
    regional host under it), gets the hosted default; any other base gets the
    local default.
    """
    if not base_url:
        return OPENAI_DEFAULT_MODEL
    host = (urlparse(base_url.strip()).hostname or "").lower().rstrip(".")
    hosted = host == _OPENAI_HOSTED_HOST or host.endswith("." + _OPENAI_HOSTED_HOST)
    return OPENAI_DEFAULT_MODEL if hosted else OPENAI_LOCAL_DEFAULT_MODEL


_VALID_PROVIDERS = {"anthropic", "gemini", "openai", "minimax", "glm", "openrouter", "none"}

# Providers that bill a remote cloud account per call. A bare env key for any of
# these must NEVER auto-enable summarization — that silently spends real money
# during indexing (a stray ANTHROPIC_API_KEY in the environment was doing exactly
# this). Paid-cloud auto-selection requires explicit opt-in; see
# _paid_summaries_allowed. "openai" is handled separately because OPENAI_API_BASE
# may point at a free local endpoint (Ollama / LM Studio).
_PAID_CLOUD_PROVIDERS = frozenset({"anthropic", "gemini", "minimax", "glm", "openrouter"})
_WARNED_SUPPRESSED_PAID: set[str] = set()


def _paid_summaries_allowed(repo: Optional[str] = None) -> bool:
    """Whether the user has explicitly opted in to paid-cloud auto-summaries.

    Off by default: an ambient cloud API key never bills on its own. Turn on with
    JCODEMUNCH_ALLOW_PAID_SUMMARIES=1 or the `allow_paid_summaries` config key.
    Naming a provider explicitly (`summarizer_provider`) is always honored and does
    not need this flag — that IS the opt-in.
    """
    env = os.environ.get("JCODEMUNCH_ALLOW_PAID_SUMMARIES", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    try:
        return bool(_config.get("allow_paid_summaries", False, repo=repo))
    except Exception:
        return False


def _auto_entry_is_paid_cloud(env_var: str, name: str) -> bool:
    """True if auto-selecting this provider from a bare env key would bill a
    remote cloud account. 'openai' bills only when OPENAI_API_BASE is a
    non-localhost endpoint (default https://api.openai.com/v1 is remote)."""
    if name in _PAID_CLOUD_PROVIDERS:
        return True
    if name == "openai":
        base = os.environ.get("OPENAI_API_BASE", "https://api.openai.com/v1")
        return not _is_localhost_url(base)
    return False

# When a summarization run finishes and at least this fraction of graded
# symbols fell back to generic signatures DESPITE successful responses,
# emit a degradation warning (#323 — thinking models burning the output
# budget on reasoning tokens return 200 OK with no usable summary text).
_DEGRADED_FALLBACK_WARN_RATIO = 0.5


def _is_localhost_url(url: str) -> bool:
    """Return True if url points to a loopback address."""
    try:
        parsed = urlparse(url)
        return parsed.hostname in _LOCALHOST_HOSTS
    except Exception:
        return False


def _resolve_extra_body(repo: Optional[str] = None) -> dict:
    """Resolve the optional OpenAI-compatible extra request body (#323).

    Merges the ``openai_extra_body`` config key (project-overridable via
    ``.jcodemunch.jsonc``) over the ``JCODEMUNCH_OPENAI_EXTRA_BODY`` env var
    (a JSON object); config keys win per top-level key. Returns {} when
    neither is set or either fails to parse.

    Primary use: disabling thinking on a local reasoning model so the output
    budget isn't spent on reasoning tokens, e.g.
    ``JCODEMUNCH_OPENAI_EXTRA_BODY='{"chat_template_kwargs":{"enable_thinking":false}}'``
    for llama.cpp / Qwen.
    """
    merged: dict = {}

    env_raw = os.environ.get("JCODEMUNCH_OPENAI_EXTRA_BODY")
    if env_raw:
        try:
            parsed = json.loads(env_raw)
        except (ValueError, json.JSONDecodeError) as e:
            logger.warning(
                "JCODEMUNCH_OPENAI_EXTRA_BODY is not valid JSON; ignoring: %s", e
            )
        else:
            if isinstance(parsed, dict):
                merged.update(parsed)
            else:
                logger.warning(
                    "JCODEMUNCH_OPENAI_EXTRA_BODY must be a JSON object; ignoring"
                )

    cfg = _config.get("openai_extra_body", None, repo=repo)
    if isinstance(cfg, dict):
        merged.update(cfg)
    elif cfg:
        logger.warning("openai_extra_body config must be a JSON object; ignoring")

    return merged


def _resolve_temperature(repo: Optional[str] = None) -> Optional[float]:
    """The ``summarizer_temperature`` to send, or None for "never send one" (#1722).

    The default is 0.0, the value every request carried before. ``null``
    sends none. A configured 0 is a value and is sent.
    """
    value = _config.get("summarizer_temperature", 0.0, repo=repo)
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        logger.warning("summarizer_temperature must be a number or null; sending 0")
        return 0.0


#: ``(provider, endpoint, model)`` that refused ``temperature`` in this
#: process (#1722). ⚠⚠ A newer model (Claude Haiku 5.5, OpenAI's reasoning
#: models) rejects the parameter outright, which made every batch fail. The
#: first refusal retries that batch once without it and records the model
#: here, so later batches skip it. Process memory only: a restart asks again.
_TEMPERATURE_REFUSED: set[tuple[str, str, str]] = set()
_TEMPERATURE_REFUSED_LOCK = threading.Lock()


def _temperature_refused(key: tuple[str, str, str]) -> bool:
    with _TEMPERATURE_REFUSED_LOCK:
        return key in _TEMPERATURE_REFUSED


def _remember_temperature_refused(key: tuple[str, str, str], reason: str) -> None:
    """Record *key* as refusing ``temperature``. Called only after a retry
    without it SUCCEEDED, so a misread error costs one request, never the
    setting for the rest of the process."""
    with _TEMPERATURE_REFUSED_LOCK:
        new = key not in _TEMPERATURE_REFUSED
        _TEMPERATURE_REFUSED.add(key)
    if new:
        logger.warning(
            "summarizer model %s refused a request carrying temperature (%s); the "
            "retry without it succeeded, so none is sent to it for the rest of this "
            "process (set summarizer_temperature to null to never send one)",
            key[2], reason[:200],
        )


#: How a server says it will not take the parameter. The word alone is not
#: enough: an unrelated 400 can echo the request, and the request carries the
#: user's source, which may well say "temperature".
_REFUSAL_RE = re.compile(
    r"temperature[^.\n]{0,60}?(?:deprecated|not supported|unsupported|not allowed|"
    r"does not support|is not available|cannot be (?:set|used))"
    r"|(?:unsupported|unknown|unrecognized|unexpected|extra)[^.\n]{0,40}?"
    r"(?:parameter|argument|field|keyword|inputs?)[^.\n]{0,20}?['\"`]?temperature\b",
    re.IGNORECASE,
)


def _error_message(exc: BaseException) -> tuple[str, str]:
    """``(message, param)`` from an API error's structured body, else ``(str(exc), "")``.

    Only the server's own message and ``param`` are read, never the raw body,
    which may echo the prompt.
    """
    body = getattr(exc, "body", None)
    if body is None:
        response = getattr(exc, "response", None)
        try:
            body = response.json() if response is not None else None
        except Exception:  # noqa: BLE001
            logger.debug("summarizer error body is not JSON", exc_info=True)
            body = None
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            param = err.get("param")
            return err["message"], param if isinstance(param, str) else ""
        if isinstance(err, str):
            return err, ""
    return str(exc), ""


def _rejects_temperature(exc: BaseException) -> Optional[str]:
    """The server's reason when *exc* refuses ``temperature``, else None.

    Two shapes are documented in #1721: the Anthropic SDK raises a client-side
    ``TypeError`` for the keyword, and the API answers 400 saying the parameter
    is deprecated. Any other failure (a 400 about something else, a 5xx, a
    timeout) is not this, and retrying it without temperature would hide it.
    """
    if isinstance(exc, TypeError):
        text = str(exc)
        return text if "'temperature'" in text and "keyword argument" in text else None
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    if status != 400:
        return None
    message, param = _error_message(exc)
    if param == "temperature" or _REFUSAL_RE.search(message):
        return message
    return None


#: Hosts whose ``/chat/completions`` takes ``max_completion_tokens`` (#1723).
#: OpenAI's reasoning models reject ``max_tokens`` there, and OpenAI and
#: Azure OpenAI document the newer key as its replacement. Other OpenAI-compatible servers
#: (local runtimes, OpenRouter, Anthropic's compatibility endpoint) are sent
#: ``max_tokens``, which is what they document.
_MAX_COMPLETION_TOKENS_HOSTS = ("api.openai.com",)
_MAX_COMPLETION_TOKENS_SUFFIXES = (".openai.azure.com",)


#: ``(provider, endpoint, model)`` whose answers ran out of output budget and
#: then finished on the retry shape (thinking off where the endpoint is
#: Anthropic's, twice the budget). Later batches for that model start with
#: the retry shape, so a thinking model is not charged two requests per batch.
#: Recorded only after a retry FINISHED. Process memory only.
_TRUNCATION_RETRY_FIRST: set[tuple[str, str, str]] = set()
_TRUNCATION_RETRY_FIRST_LOCK = threading.Lock()

#: The thinking setting a truncation retry sends to an Anthropic endpoint.
_THINKING_OFF = {"type": "disabled"}


def _retry_first(key: tuple[str, str, str]) -> bool:
    with _TRUNCATION_RETRY_FIRST_LOCK:
        return key in _TRUNCATION_RETRY_FIRST


def _remember_retry_first(key: tuple[str, str, str]) -> None:
    with _TRUNCATION_RETRY_FIRST_LOCK:
        new = key not in _TRUNCATION_RETRY_FIRST
        _TRUNCATION_RETRY_FIRST.add(key)
    if new:
        logger.warning(
            "summarizer model %s ran out of output budget mid-answer; the retry with "
            "more room finished, so later batches for it are sent that way for the "
            "rest of this process",
            key[2],
        )


#: ``(provider, endpoint, model)`` whose retry with more room failed or was
#: cut off again. Later batches for it are not retried, so an endpoint that
#: rejects the retry shape (a gateway, an older SDK) costs one extra request
#: per process, never one per batch. Process memory only.
_TRUNCATION_RETRY_FUTILE: set[tuple[str, str, str]] = set()


def _retry_futile(key: tuple[str, str, str]) -> bool:
    with _TRUNCATION_RETRY_FIRST_LOCK:
        return key in _TRUNCATION_RETRY_FUTILE


def _remember_retry_futile(key: tuple[str, str, str], why: str) -> None:
    with _TRUNCATION_RETRY_FIRST_LOCK:
        new = key not in _TRUNCATION_RETRY_FUTILE
        _TRUNCATION_RETRY_FUTILE.add(key)
    if new:
        logger.warning(
            "summarizer model %s ran out of output budget mid-answer and the retry "
            "with more room did not help (%s); later cut-off batches for it are not "
            "retried for the rest of this process",
            key[2], why[:200],
        )


def _is_transient(exc: BaseException) -> bool:
    """A failure that says nothing about the retry's shape: a rate limit, a
    server error, a timeout or a dropped connection. Such a failed retry does
    not mark the model as not helped by retrying."""
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    if isinstance(status, int) and (status == 429 or status >= 500):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "connect" in name


def _drop_partial_tail(text: str) -> str:
    """*text* without its last line: an answer cut at the output limit ends
    mid-sentence, and that line must not be kept as a summary."""
    body = text.rstrip()
    cut = body.rfind("\n")
    return body[:cut] if cut >= 0 else ""


def _is_anthropic_host(api_base: Optional[str]) -> bool:
    try:
        host = (urlparse(api_base or "").hostname or "").lower()
    except ValueError:
        logger.debug("summarizer base URL %r does not parse", api_base, exc_info=True)
        return False
    return host == "api.anthropic.com"


def _anthropic_answer(response) -> tuple[str, bool]:
    """``(text, truncated)`` from a Messages API response.

    Text is read from blocks whose type is ``text``: with thinking on, the
    first block is a thinking block, and reading ``content[0]`` failed every
    batch. An answer cut at the output limit may carry no text at all; that is
    an empty truncated answer, not an error.
    """
    truncated = getattr(response, "stop_reason", None) == "max_tokens"
    parts = []
    for block in getattr(response, "content", None) or []:
        kind = getattr(block, "type", None)
        if isinstance(kind, str) and kind != "text":
            continue
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
    if not parts and not truncated:
        raise ValueError("Anthropic response carried no text block")
    return "\n".join(parts), truncated


def _gemini_truncated(response) -> bool:
    """Whether a Gemini answer stopped at its output limit (``MAX_TOKENS``)."""
    try:
        reason = response.candidates[0].finish_reason
    except (AttributeError, IndexError, TypeError):
        logger.debug("Gemini response carried no finish_reason", exc_info=True)
        return False
    return getattr(reason, "name", reason) in ("MAX_TOKENS", 2)


def _chat_token_limit_key(api_base: Optional[str]) -> str:
    """The token-limit key ``/chat/completions`` on *api_base* accepts."""
    try:
        host = (urlparse(api_base or "").hostname or "").lower()
    except ValueError:
        return "max_tokens"
    if host in _MAX_COMPLETION_TOKENS_HOSTS or host.endswith(_MAX_COMPLETION_TOKENS_SUFFIXES):
        return "max_completion_tokens"
    return "max_tokens"


def extract_summary_from_docstring(docstring: str) -> str:
    """Extract first sentence from docstring (Tier 1).

    Takes the first line and truncates at first period. Costs zero tokens.

    ⚠ XML documentation comments are unwrapped FIRST (`summarizer/xml_doc.py`). They
    put the summary element's opening tag on line 1, so without this every
    `///`-documented C# and AL symbol got the literal tag as its summary.
    Summaries are scored by BM25 in `search_symbols`, so this was retrieval
    quality on every C# and AL codebase, not only display.
    """
    if not docstring:
        return ""

    docstring = unwrap_xml_doc_summary(docstring)

    # Take first line, strip whitespace
    first_line = docstring.strip().split("\n")[0].strip()

    # Truncate at first period if present
    if "." in first_line:
        first_line = first_line[: first_line.index(".") + 1]

    return first_line[:120]


def signature_fallback(symbol: Symbol) -> str:
    """Generate summary from signature when all else fails (Tier 3).

    Always produces something, even without API keys.
    """
    kind = symbol.kind
    name = symbol.name
    sig = symbol.signature

    if kind == "class":
        return f"Class {name}"
    elif kind == "constant":
        return f"Constant {name}"
    elif kind == "type":
        return f"Type definition {name}"
    else:
        # For functions/methods, include parameter hint
        return sig[:120] if sig else f"{kind} {name}"


@dataclass
class BaseSummarizer:
    """Base class for AI batch summarizers with shared prompt/parse logic.

    The optional `repo` field carries the active source_root for the index
    being summarized, so per-call `_config.get("...", repo=self.repo)` reads
    honor project-level overrides in `.jcodemunch.jsonc`. Without this, the
    summarizer was global-only at runtime — surfaced by @slazarov on #300
    and tracked as #304.
    """

    model: str = ""
    max_tokens_per_batch: int = 500
    client: object = None
    repo: Optional[str] = None
    # rel path -> the text the index holds for that file (the pipeline's
    # `file_contents`, or the index's content cache). None: no source to send.
    source_for: Optional[Callable[[str], Optional[str]]] = None
    _consecutive_failures: int = field(default=0, init=False, repr=False)
    _circuit_broken: bool = field(default=False, init=False, repr=False)
    _ai_summary_count: int = field(default=0, init=False, repr=False)
    _post_response_fallbacks: int = field(default=0, init=False, repr=False)
    # Batches whose answer was still cut at the output limit after the retry,
    # and every batch graded, for the truncation warning.
    _truncated_batches: int = field(default=0, init=False, repr=False)
    _truncated_after_retry: int = field(default=0, init=False, repr=False)
    _graded_batches: int = field(default=0, init=False, repr=False)
    _failure_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    _body_block_said: bool = field(default=False, init=False, repr=False)
    # (#1282) Ids of the symbols sent to the provider that came back with no
    # summary: a failed request, the circuit breaker, or a blank answer.
    _failed_ids: set = field(default_factory=set, init=False, repr=False)

    def failed_ids(self) -> set:
        """Ids of the symbols the provider was asked for and did not summarize."""
        with self._failure_lock:
            return set(self._failed_ids)

    def _fallback_failed(self, batch: list[Symbol]) -> None:
        """Give each unsummarized symbol of a failed batch its signature fallback."""
        failed = []
        for sym in batch:
            if not sym.summary:
                sym.summary = signature_fallback(sym)
                failed.append(sym.id)
        with self._failure_lock:
            self._failed_ids.update(failed)

    def _apply_answer(
        self, batch: list[Symbol], text: str, truncated: bool, retried: bool = False
    ) -> None:
        """Parse *text* into *batch*. A truncated answer loses its last line,
        which ends mid-sentence, and is counted for the run's warning;
        *retried* says it was cut off again on a retry with more room."""
        if truncated:
            text = _drop_partial_tail(text)
        with self._failure_lock:
            self._graded_batches += 1
            if truncated:
                self._truncated_batches += 1
                if retried:
                    self._truncated_after_retry += 1
        self._apply_summaries(batch, self._parse_response(text, len(batch)))

    def _apply_summaries(self, batch: list[Symbol], summaries: list[str]) -> None:
        """Assign parsed summaries to symbols; signature-fallback the blanks.

        Tracks how many symbols got a real AI summary vs. fell back to a
        generic signature DESPITE a successful response, so summarize_batch
        can report silent degradation at the end of the run (#323). A thinking
        model that spends its whole output budget on reasoning returns 200 OK
        with empty content — no exception fires, so the circuit breaker never
        sees it and the run looks successful while producing useless summaries.
        """
        ai = 0
        fallback = 0
        failed = []
        for sym, summary in zip(batch, summaries):
            if summary:
                sym.summary = summary
                ai += 1
            else:
                sym.summary = signature_fallback(sym)
                fallback += 1
                failed.append(sym.id)
        with self._failure_lock:
            self._failed_ids.update(failed)
            self._ai_summary_count += ai
            self._post_response_fallbacks += fallback

    def _degradation_hint(self) -> str:
        """Provider-specific remedy appended to the degradation warning (#323)."""
        return (
            "If the model emits reasoning/thinking tokens, they may be consuming "
            "the output budget; raise the token budget or disable thinking."
        )

    def _warn_if_degraded(self) -> None:
        """Warn when successful responses still yielded mostly generic summaries.

        Distinct from the circuit breaker (which counts HTTP/exception
        failures): this catches the silent case where responses return 200 OK
        but carry no usable summary text — typically a thinking/reasoning model
        spending its entire output budget on reasoning tokens (#323).
        """
        with self._failure_lock:
            ai = self._ai_summary_count
            fallback = self._post_response_fallbacks
            truncated = self._truncated_batches
            after_retry = self._truncated_after_retry
            batches = self._graded_batches
        if truncated:
            # Any count, not the 50% line below: a cut-off answer is a known
            # cause, and the reporter's cut-off batches stayed silent under
            # that line (#1721).
            logger.warning(
                "AI summarizer answers were cut off at the output limit in %d of %d "
                "batches (%d of them after a retry with more room); their unfinished "
                "lines fell back to generic signatures. %s",
                truncated, batches, after_retry, self._degradation_hint(),
            )
        graded = ai + fallback
        if fallback == 0 or graded == 0:
            return
        ratio = fallback / graded
        if ratio >= _DEGRADED_FALLBACK_WARN_RATIO:
            logger.warning(
                "AI summarizer produced usable summaries for only %d/%d symbols; "
                "%d (%d%%) fell back to generic signatures despite successful "
                "responses. %s",
                ai, graded, fallback, round(ratio * 100), self._degradation_hint(),
            )

    def _record_success(self) -> None:
        """Reset consecutive failure counter on a successful batch."""
        with self._failure_lock:
            self._consecutive_failures = 0

    def _record_failure(self) -> None:
        """Increment failure counter; trip circuit breaker if threshold reached."""
        max_failures = _config.get("summarizer_max_failures", 3, repo=self.repo)
        with self._failure_lock:
            self._consecutive_failures += 1
            if max_failures > 0 and self._consecutive_failures >= max_failures:
                if not self._circuit_broken:
                    logger.warning(
                        "AI summarizer failed %d consecutive batches — "
                        "disabling for remaining symbols (signature fallback)",
                        self._consecutive_failures,
                    )
                self._circuit_broken = True

    def summarize_batch(
        self, symbols: list[Symbol], batch_size: int = 10
    ) -> list[Symbol]:
        """Summarize a batch of symbols using AI.

        Only processes symbols that don't already have summaries.
        Uses concurrent requests for throughput (configurable via
        JCODEMUNCH_SUMMARIZER_CONCURRENCY, default 4).
        Trips a circuit breaker after summarizer_max_failures (default 3)
        consecutive failures, falling back to signature for all remaining.
        Returns updated symbols.
        """
        if not self.client:
            for sym in symbols:
                if not sym.summary:
                    sym.summary = signature_fallback(sym)
            return symbols

        to_summarize = [s for s in symbols if not s.summary and not s.docstring]

        if not to_summarize:
            return symbols

        total = len(to_summarize)
        logger.info("AI summarization starting: %d symbols to process", total)

        max_workers = _config.get("summarizer_concurrency", 4)
        batches = [
            to_summarize[i : i + batch_size]
            for i in range(0, len(to_summarize), batch_size)
        ]
        log_every = max(1, len(batches) // 10)  # log ~10 progress updates

        if max_workers <= 1 or len(batches) <= 1:
            for i, batch in enumerate(batches):
                self._run_batch(batch)
                if (i + 1) % log_every == 0 or (i + 1) == len(batches):
                    processed = min((i + 1) * batch_size, total)
                    logger.info(
                        "AI summarization: %d/%d symbols (%d%%)",
                        processed, total, 100 * processed // total,
                    )
        else:
            completed_count = 0
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(self._run_batch, batch): batch
                    for batch in batches
                }
                for future in as_completed(futures):
                    future.result()
                    completed_count += 1
                    if completed_count % log_every == 0 or completed_count == len(batches):
                        processed = min(completed_count * batch_size, total)
                        logger.info(
                            "AI summarization: ~%d/%d symbols (%d%%)",
                            processed, total, 100 * processed // total,
                        )

        logger.info("AI summarization complete: %d symbols processed", total)
        self._warn_if_degraded()
        return symbols

    def _run_batch(self, batch: list[Symbol]) -> None:
        """Run a single batch with circuit breaker check."""
        if self._circuit_broken:
            self._fallback_failed(batch)
            return
        self._summarize_one_batch(batch)

    def _summarize_one_batch(self, batch: list[Symbol]):
        """Summarize one batch of symbols. Override in subclasses."""
        raise NotImplementedError

    def _build_prompt(self, symbols: list[Symbol]) -> str:
        """Build summarization prompt for a batch."""
        lines = [
            "Summarize each code symbol in ONE short sentence (max 15 words).",
            "Focus on what it does, not how. Use business context when available.",
            "",
        ]

        # Inject ecosystem context if any symbol has it, in first-seen order.
        # A set() iterated in hash-seed order, so identical runs sent different
        # prompts and re-indexing rewrote summaries (#1178, @skibadubskiybadubs).
        context_lines = list(
            dict.fromkeys(s.ecosystem_context for s in symbols if s.ecosystem_context)
        )
        keys: dict[str, Optional[KeyPieces]] = {}
        if context_lines:
            lines.append("Context:")
            for ctx in context_lines:
                lines.append(self._sendable(ctx, [s.file for s in symbols if s.ecosystem_context == ctx], keys))
            lines.append("")

        # summarizer_body_chars > 0 (opt-in, default 0): also send each symbol's
        # decorators and its own source, cut to that many characters. At 0, when the
        # provider is remote and allow_remote_summarizer is off, or when the index
        # has no text for the symbol, its prompt is the signature-only one.
        body_chars = self._body_chars()
        source_bytes: dict[str, bytes] = {}
        lines.append("Input:")
        for i, sym in enumerate(symbols, 1):
            # A constant's signature holds its value.
            lines.append(f"{i}. {sym.kind}: {self._sendable(sym.signature or '', [sym.file], keys)}")
            body = self._symbol_body(sym, body_chars, source_bytes, keys) if body_chars > 0 else ""
            if not body:
                continue  # signature only
            if sym.decorators:
                lines.append("   decorators: " + self._sendable(" ".join(sym.decorators), [sym.file], keys))
            lines.append("   body:")
            lines.extend("   | " + line for line in body.splitlines())

        lines.extend(
            [
                "",
                "Output format: NUMBER. SUMMARY",
                "Example: 1. Authenticates users with username and password.",
                "",
                "Summaries:",
            ]
        )

        return "\n".join(lines)

    def _is_remote(self) -> bool:
        """Whether this summarizer sends to a non-local endpoint. Subclasses with a
        local option override it; the default is remote."""
        return True

    def _body_chars(self) -> int:
        """summarizer_body_chars, or 0 when it would send source to a remote
        provider without allow_remote_summarizer (said once in the log)."""
        chars = int(_config.get("summarizer_body_chars", 0, repo=self.repo) or 0)
        if chars <= 0:
            return 0
        if self._is_remote() and not _config.get("allow_remote_summarizer", False, repo=self.repo):
            if not self._body_block_said:
                self._body_block_said = True
                logger.warning(
                    "summarizer_body_chars is set but the %s endpoint is remote; "
                    "sending signatures only. Set allow_remote_summarizer "
                    "(JCODEMUNCH_ALLOW_REMOTE_SUMMARIZER=1) to send symbol source.",
                    type(self).__name__,
                )
            return 0
        return chars

    def _symbol_body(
        self, sym: Symbol, limit: int, source_bytes: dict[str, bytes], keys: Optional[dict[str, Optional[KeyPieces]]] = None
    ) -> str:
        """The symbol's own source from the index's text, first `limit` characters.

        byte_offset/byte_length are positions in the UTF-8 encoding of the text the
        index holds, so the span is cut from that text, never from the file on disk.
        The whole span is redacted before it is cut, so a credential the cap would
        split is still caught. Returns "" when the index has no text for the file.
        """
        if self.source_for is None:
            return ""
        raw = source_bytes.get(sym.file)
        if raw is None:
            try:
                text = self.source_for(sym.file)
            except Exception:  # an unreadable cache entry must not fail the batch
                logger.debug("summarizer_body_chars: no indexed text for %s", sym.file, exc_info=True)
                text = None
            raw = source_bytes[sym.file] = text.encode("utf-8") if text else b""
        span = raw[sym.byte_offset : sym.byte_offset + sym.byte_length]
        return self._sendable(span.decode("utf-8", "replace"), [sym.file], {} if keys is None else keys)[:limit]

    def _sendable(self, text: str, files: list[str], keys: dict[str, Optional[KeyPieces]]) -> str:
        """``text`` of ``files`` with credentials masked. A part of a private key
        is known only by the whole file, so that is read, once for each file in
        ``keys``, when the text holds anything that looks like key text. With no
        copy to read, everything that could be a part of a key is masked."""
        if may_hold_a_piece(text):
            for file in files:
                if file not in keys:
                    source = self._text_of(file)
                    keys[file] = None if source is None else key_pieces([source])
                pieces = keys[file]
                text = mask_text_of(text, pieces or NO_KEYS, pieces is None)
        return redact_text(text)

    def _text_of(self, file: str) -> Optional[str]:
        """The index's text of ``file``, or without one (`cache_mode:
        metadata_only`) the file on disk. Only to learn from, never to send."""
        try:
            source = self.source_for(file) if self.source_for is not None else None
            if source is None and self.repo and file:
                path = resolve_within(Path(self.repo), file)
                source = path.read_text("utf-8", "replace") if path else None
            return source
        except Exception:  # no text is no failure of the batch
            logger.debug("no text for %s", file, exc_info=True)
            return None

    def _parse_response(self, text: str, expected_count: int) -> list[str]:
        """Parse numbered summaries from response."""
        summaries = [""] * expected_count

        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue

            if "." in line:
                parts = line.split(".", 1)
                try:
                    num = int(parts[0].strip())
                    if 1 <= num <= expected_count:
                        summary = parts[1].strip()
                        if summary:
                            summaries[num - 1] = summary
                except ValueError:
                    continue

        return summaries


@dataclass
class BatchSummarizer(BaseSummarizer):
    """AI-based batch summarization using Claude Haiku (Tier 2)."""

    model: str = "claude-haiku-4-5-20251001"

    def __post_init__(self):
        self.client = None
        self._init_client()

    def _is_remote(self) -> bool:
        return not _is_localhost_url(self.base_url or "")

    def _init_client(self):
        """Initialize Anthropic client if API key is available."""
        self.base_url = None  # None: the SDK's default endpoint (remote)
        try:
            from anthropic import Anthropic

            api_key = os.environ.get("ANTHROPIC_API_KEY")
            if api_key:
                cfg_model = (_config.get("summarizer_model", "", repo=self.repo) or "").strip()
                self.model = cfg_model or os.environ.get("ANTHROPIC_MODEL", self.model)
                base_url = os.environ.get("ANTHROPIC_BASE_URL")
                kwargs = {"api_key": api_key}
                if base_url:
                    allow_remote = _config.get("allow_remote_summarizer", False, repo=self.repo)
                    if _is_localhost_url(base_url) or allow_remote:
                        kwargs["base_url"] = self.base_url = base_url
                    else:
                        logger.warning(
                            "ANTHROPIC_BASE_URL points to non-localhost URL (%s). "
                            "Ignoring for security. Set JCODEMUNCH_ALLOW_REMOTE_SUMMARIZER=1 to allow.",
                            urlparse(base_url).hostname,
                        )
                self.client = Anthropic(**kwargs)
        except ImportError:
            if os.environ.get("ANTHROPIC_API_KEY"):
                import warnings

                warnings.warn(
                    "ANTHROPIC_API_KEY is set but the 'anthropic' package is not installed. "
                    'Install it with: pip install "jcodemunch-mcp[anthropic]"',
                    stacklevel=2,
                )
            self.client = None

    def _summarize_one_batch(self, batch: list[Symbol]):
        """Summarize one batch of symbols."""
        prompt = self._build_prompt(batch)

        try:
            refusal_key = ("anthropic", getattr(self, "base_url", None) or "", self.model)
            temperature = _resolve_temperature(self.repo)
            send_temperature = temperature is not None and not _temperature_refused(refusal_key)

            def _create(with_temperature: bool, roomy: bool):
                kwargs = {
                    "model": self.model,
                    "max_tokens": self.max_tokens_per_batch * (2 if roomy else 1),
                    "messages": [{"role": "user", "content": prompt}],
                }
                if with_temperature:
                    kwargs["temperature"] = temperature
                if roomy:
                    # Through extra_body, not the SDK's ``thinking`` keyword: the
                    # floor (anthropic>=0.40) predates that keyword, and an SDK
                    # without it raises TypeError before sending anything.
                    kwargs["extra_body"] = {"thinking": dict(_THINKING_OFF)}
                return self.client.messages.create(**kwargs)

            def _ask(roomy: bool):
                nonlocal send_temperature
                try:
                    return _create(send_temperature, roomy)
                except Exception as e:
                    reason = _rejects_temperature(e) if send_temperature else None
                    if not reason:
                        raise
                    response = _create(False, roomy)
                    _remember_temperature_refused(refusal_key, reason)
                    send_temperature = False
                    return response

            roomy = _retry_first(refusal_key)
            text, truncated = _anthropic_answer(_ask(roomy))
            retried = roomy
            if truncated and not roomy and not _retry_futile(refusal_key):
                # (#1721) Cut off at the output limit: once more with thinking
                # off and twice the budget. A failed retry keeps the first
                # answer's complete lines; it is not a failed batch.
                try:
                    retry_text, retry_truncated = _anthropic_answer(_ask(True))
                except Exception as e:  # noqa: BLE001
                    logger.debug("retry of a cut-off summarizer batch failed", exc_info=True)
                    if not _is_transient(e):
                        _remember_retry_futile(refusal_key, f"the retry failed: {e}")
                else:
                    retried = True
                    text, truncated = retry_text, retry_truncated
                    if truncated:
                        _remember_retry_futile(refusal_key, "the retry was cut off too")
                    else:
                        _remember_retry_first(refusal_key)

            self._apply_answer(batch, text, truncated, retried=retried)

            self._record_success()

        except Exception as e:
            logger.warning("AI summarization failed, falling back to signature: %s", e)
            self._record_failure()
            self._fallback_failed(batch)


@dataclass
class GeminiBatchSummarizer(BaseSummarizer):
    """AI-based batch summarization using Google Gemini Flash (Tier 2)."""

    # gemini-2.5-flash-lite is not deprecated, but Google limits 2.5 API access
    # to users who have used it before, so a new install could not call it.
    # Google recommends gemini-3.5-flash-lite for new projects (2026-11-12).
    model: str = "gemini-3.5-flash-lite"

    def __post_init__(self):
        self.client = None
        self._init_client()

    def _init_client(self):
        """Initialize Gemini client if API key is available (always a remote endpoint)."""
        try:
            import google.generativeai as genai

            api_key = os.environ.get("GOOGLE_API_KEY")
            if api_key:
                cfg_model = (_config.get("summarizer_model", "", repo=self.repo) or "").strip()
                self.model = cfg_model or os.environ.get("GOOGLE_MODEL", self.model)
                genai.configure(api_key=api_key)
                self.client = genai.GenerativeModel(self.model)
        except ImportError:
            if os.environ.get("GOOGLE_API_KEY"):
                import warnings

                warnings.warn(
                    "GOOGLE_API_KEY is set but the 'google-generativeai' package is not installed. "
                    'Install it with: pip install "jcodemunch-mcp[gemini]"',
                    stacklevel=2,
                )
            self.client = None

    def _summarize_one_batch(self, batch: list[Symbol]):
        """Summarize one batch of symbols."""
        prompt = self._build_prompt(batch)

        try:
            response = self.client.generate_content(prompt)
            # No output limit is sent here, so there is nothing to retry with
            # more room; a cut-off answer still drops its partial line (#1721).
            self._apply_answer(batch, response.text, _gemini_truncated(response))

            self._record_success()

        except Exception as e:
            logger.warning("AI summarization failed, falling back to signature: %s", e)
            self._record_failure()
            self._fallback_failed(batch)


@dataclass
class OpenAIBatchSummarizer(BaseSummarizer):
    """AI-based batch summarization using OpenAI-compatible endpoints (Tier 2).

    Supports OpenAI-hosted APIs, local LLMs, and compatible providers like MiniMax
    and GLM-5.
    """

    model: str = OPENAI_LOCAL_DEFAULT_MODEL
    api_base: Optional[str] = None
    api_key: str = "local-llm"

    def __post_init__(self):
        self.client = None
        self.extra_body = {}
        self.wire_api = (
            os.environ.get("OPENAI_WIRE_API", "chat").strip().lower() or "chat"
        )
        api_base = self.api_base or os.environ.get("OPENAI_API_BASE")
        self.api_base = api_base.rstrip("/") if api_base else None
        if self.api_base:
            # Strip trailing slash if present
            # Security: restrict to localhost unless explicitly overridden
            allow_remote = _config.get("allow_remote_summarizer", False, repo=self.repo)
            if not _is_localhost_url(self.api_base) and not allow_remote:
                logger.warning(
                    "OPENAI_API_BASE points to non-localhost URL (%s). "
                    "Ignoring for security. Set JCODEMUNCH_ALLOW_REMOTE_SUMMARIZER=1 to allow.",
                    urlparse(self.api_base).hostname,
                )
                self.api_base = None
                return
            cfg_model = (_config.get("summarizer_model", "", repo=self.repo) or "").strip()
            if cfg_model:
                self.model = cfg_model
            elif not self.api_base or self.api_base == os.environ.get("OPENAI_API_BASE", "").rstrip("/"):
                self.model = os.environ.get("OPENAI_MODEL", self.model)
            self.max_tokens_per_batch = int(
                os.environ.get("OPENAI_MAX_TOKENS", str(self.max_tokens_per_batch))
            )
            self.extra_body = _resolve_extra_body(self.repo)
            self._init_client()

    def _is_remote(self) -> bool:
        return not _is_localhost_url(self.api_base or "")

    @property
    def wire_api(self) -> str:
        return getattr(self, "_wire_api", "chat")

    @wire_api.setter
    def wire_api(self, value: str):
        normalized = (value or "chat").strip().lower()
        self._wire_api = normalized or "chat"

    def _init_client(self):
        """Initialize HTTP client for OpenAI requests."""
        try:
            import httpx

            timeout_str = os.environ.get("OPENAI_TIMEOUT", "60.0")
            try:
                timeout = float(timeout_str)
            except ValueError:
                timeout = 60.0

            headers = {"Authorization": f"Bearer {self.api_key}"}
            self.client = httpx.Client(timeout=timeout, headers=headers)
        except ImportError:
            self.client = None

    def summarize_batch(
        self, symbols: list[Symbol], batch_size: int = 10
    ) -> list[Symbol]:
        """Summarize a batch of symbols using OpenAI compatible endpoint."""
        if not self.client or not self.api_base:
            for sym in symbols:
                if not sym.summary:
                    sym.summary = signature_fallback(sym)
            return symbols

        batch_size = int(os.environ.get("OPENAI_BATCH_SIZE", str(batch_size)))
        to_summarize = [s for s in symbols if not s.summary and not s.docstring]

        if not to_summarize:
            return symbols

        total = len(to_summarize)
        logger.info("AI summarization starting: %d symbols to process (provider=openai model=%s)", total, self.model)

        max_workers = int(os.environ.get("OPENAI_CONCURRENCY", str(_config.get("summarizer_concurrency", 4))))
        batches = [
            to_summarize[i : i + batch_size]
            for i in range(0, len(to_summarize), batch_size)
        ]
        log_every = max(1, len(batches) // 10)

        completed_count = 0
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # Submit via _run_batch (not _summarize_one_batch) so the circuit
            # breaker is honored: once summarizer_max_failures consecutive
            # batches fail, remaining batches short-circuit to signature
            # fallback instead of hammering a dead endpoint.
            futures = {
                executor.submit(self._run_batch, batch): batch
                for batch in batches
            }
            for future in as_completed(futures):
                future.result()
                completed_count += 1
                if completed_count % log_every == 0 or completed_count == len(batches):
                    processed = min(completed_count * batch_size, total)
                    logger.info(
                        "AI summarization: ~%d/%d symbols (%d%%)",
                        processed, total, 100 * processed // total,
                    )

        logger.info("AI summarization complete: %d symbols processed", total)
        self._warn_if_degraded()

        return symbols

    def _degradation_hint(self) -> str:
        """OpenAI-compatible remedy for the degradation warning (#323)."""
        return (
            "If you're using a thinking/reasoning model, the output budget is "
            "likely spent on reasoning tokens. Disable thinking (e.g. set "
            "JCODEMUNCH_OPENAI_EXTRA_BODY="
            "'{\"chat_template_kwargs\":{\"enable_thinking\":false}}') "
            "or raise OPENAI_MAX_TOKENS."
        )

    def _refusal_key(self) -> tuple[str, str, str]:
        return ("openai", self.api_base or "", self.model)

    def _request_spec(self, prompt: str, send_temperature: bool = True) -> tuple[str, dict]:
        """Build request path and payload for the configured wire API.

        Merges ``self.extra_body`` (from openai_extra_body config /
        JCODEMUNCH_OPENAI_EXTRA_BODY) into the payload so callers can pass
        provider-specific knobs such as disabling a thinking model's
        reasoning (#323).
        """
        if self.wire_api == "responses":
            payload = {
                "model": self.model,
                "input": prompt,
                "max_output_tokens": self.max_tokens_per_batch,
            }
            temperature = _resolve_temperature(self.repo)
            if temperature is not None and send_temperature and not _temperature_refused(self._refusal_key()):
                payload["temperature"] = temperature
            if self.extra_body:
                payload.update(self.extra_body)
            return "/responses", payload

        if self.wire_api != "chat":
            raise ValueError(f"Unsupported OPENAI_WIRE_API: {self.wire_api}")

        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            _chat_token_limit_key(self.api_base): self.max_tokens_per_batch,
        }
        temperature = _resolve_temperature(self.repo)
        if temperature is not None and send_temperature and not _temperature_refused(self._refusal_key()):
            payload["temperature"] = temperature
        if self.extra_body:
            payload.update(self.extra_body)
            # (#1723) A merge adds keys and cannot remove one, so naming the
            # newer limit is how a user behind a gateway or an unlisted host
            # stops sending the older one a reasoning model rejects.
            if "max_completion_tokens" in self.extra_body and "max_tokens" not in self.extra_body:
                payload.pop("max_tokens", None)
        return "/chat/completions", payload

    def _roomy(self, payload: dict) -> dict:
        """The retry shape for an answer cut at the output limit (#1721): twice
        the budget, and thinking off on Anthropic's endpoint. A key the user
        set in ``openai_extra_body`` is theirs and is left alone."""
        payload = dict(payload)
        for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            if key in payload and key not in self.extra_body:
                payload[key] = payload[key] * 2
        if _is_anthropic_host(self.api_base) and "thinking" not in self.extra_body:
            payload["thinking"] = dict(_THINKING_OFF)
        return payload

    def _is_truncated(self, data: dict) -> bool:
        """Whether the answer stopped at the output limit."""
        if self.wire_api == "responses":
            details = data.get("incomplete_details") or {}
            return data.get("status") == "incomplete" and details.get("reason") == "max_output_tokens"
        choices = data.get("choices") or [{}]
        return choices[0].get("finish_reason") == "length"

    def _answer(self, data: dict) -> tuple[str, bool]:
        """``(text, truncated)``. A truncated answer may carry no text at all
        (a thinking model spent the budget); that is an empty answer."""
        truncated = self._is_truncated(data)
        try:
            text = self._extract_response_text(data)
        except (KeyError, IndexError, TypeError):
            if not truncated:
                raise
            logger.debug("cut-off summarizer answer carried no text", exc_info=True)
            text = ""
        return text or "", truncated

    def _extract_response_text(self, data: dict) -> str:
        """Extract response text for the configured wire API."""
        if self.wire_api == "responses":
            output_text = data.get("output_text")
            if isinstance(output_text, str) and output_text.strip():
                return output_text

            text_parts = []
            for output in data.get("output", []):
                for content in output.get("content", []):
                    if content.get("type") == "output_text":
                        text = content.get("text", "")
                        if text:
                            text_parts.append(text)

            if text_parts:
                return "\n".join(text_parts)

            raise KeyError("Responses API payload did not contain output text")

        return data["choices"][0]["message"]["content"]

    def _summarize_one_batch(self, batch: list[Symbol]):
        """Summarize one batch of symbols via HTTP POST."""
        prompt = self._build_prompt(batch)

        try:
            def _post(send_temperature: bool, roomy: bool):
                path, payload = self._request_spec(prompt, send_temperature=send_temperature)
                if roomy:
                    payload = self._roomy(payload)
                return self.client.post(f"{self.api_base}{path}", json=payload), payload

            def _ask(roomy: bool) -> tuple[str, bool]:
                response, payload = _post(True, roomy)
                try:
                    response.raise_for_status()
                except Exception as e:
                    # (#1722) A model that refuses temperature: once without it.
                    reason = _rejects_temperature(e) if "temperature" in payload else None
                    if not reason:
                        raise
                    response, _ = _post(False, roomy)
                    response.raise_for_status()
                    _remember_temperature_refused(self._refusal_key(), reason)
                return self._answer(response.json())

            key = self._refusal_key()
            roomy = _retry_first(key)
            text, truncated = _ask(roomy)
            retried = roomy
            if truncated and not roomy and not _retry_futile(key):
                # (#1721) Cut off at the output limit: once more with room to
                # finish. A failed retry keeps the first answer's complete lines.
                try:
                    retry_text, retry_truncated = _ask(True)
                except Exception as e:  # noqa: BLE001
                    logger.debug("retry of a cut-off summarizer batch failed", exc_info=True)
                    if not _is_transient(e):
                        _remember_retry_futile(key, f"the retry failed: {e}")
                else:
                    retried = True
                    text, truncated = retry_text, retry_truncated
                    if truncated:
                        _remember_retry_futile(key, "the retry was cut off too")
                    else:
                        _remember_retry_first(key)

            self._apply_answer(batch, text, truncated, retried=retried)

            self._record_success()

        except Exception as e:
            logger.warning("AI summarization failed, falling back to signature: %s", e)
            self._record_failure()
            self._fallback_failed(batch)


def get_model_name(repo: Optional[str] = None) -> Optional[str]:
    """Return the configured summarizer_model override, or None if unset.

    Reads the summarizer_model config key, honoring project-level overrides
    in `.jcodemunch.jsonc` when `repo` is given (#304). Returns the stripped
    value, or None if the key is empty or not set.
    """
    val = _config.get("summarizer_model", "", repo=repo)
    if not val:
        return None
    return str(val).strip() or None


def _create_summarizer(repo: Optional[str] = None) -> Optional[BaseSummarizer]:
    """Return the appropriate summarizer based on tri-state use_ai_summaries + provider config.

    Tri-state semantics for use_ai_summaries:
    - False / "false" / "0" / "no" / "off": AI disabled — returns None immediately.
    - True (bool, explicit): use summarizer_provider + summarizer_model from config;
      falls back to auto-detect if provider is empty/unset.
    - "auto" / "true" / anything else truthy: auto-detect by env vars (legacy behavior).

    `repo` (when given) routes all config reads through the project-aware path
    so `.jcodemunch.jsonc` overrides for `summarizer_model`, `summarizer_provider`,
    and `use_ai_summaries` are honored at runtime (#304).
    """
    name = _named_provider(repo=repo)
    if name is None:
        return None
    return _build_summarizer(name, repo=repo)


def _named_provider(repo: Optional[str] = None) -> Optional[str]:
    """The provider the configuration selects, or None when AI summaries are off
    or no provider is selected. `_create_summarizer` builds its client from this
    name; when that build fails, `summarize_symbols` reports the name as
    unavailable (L-274), so both read one answer to "which provider"."""
    raw = _config.get("use_ai_summaries", "auto", repo=repo)

    # Normalize to disabled / explicit / auto
    if isinstance(raw, bool):
        disabled = not raw
        explicit_mode = raw  # True → explicit, False → disabled
    else:
        s = str(raw).strip().lower()
        disabled = s in ("false", "0", "no", "off")
        explicit_mode = False  # string "true"/"auto" → auto-detect

    if disabled:
        return None

    if explicit_mode:
        # Use summarizer_provider from config; fall back to auto-detect if unset
        explicit_provider = (_config.get("summarizer_provider", "", repo=repo) or "").lower().strip()
        if explicit_provider == "":
            logger.warning(
                "use_ai_summaries is 'true' but summarizer_provider is not set; falling back to auto-detect"
            )
            name = get_provider_name(repo=repo)
        elif explicit_provider not in _VALID_PROVIDERS:
            logger.warning(
                "summarizer_provider '%s' is not a valid provider; falling back to auto-detect. "
                "Valid values: %s",
                explicit_provider,
                ", ".join(sorted(_VALID_PROVIDERS - {"none"})),
            )
            name = get_provider_name(repo=repo)
        else:
            name = None if explicit_provider == "none" else explicit_provider
    else:
        name = get_provider_name(repo=repo)
    return name


def _build_summarizer(name: str, repo: Optional[str] = None) -> Optional[BaseSummarizer]:
    """A summarizer for `name`, or None when its client cannot be built."""
    model_override = get_model_name(repo=repo)
    if name == "anthropic":
        s = BatchSummarizer(repo=repo)
        return s if s.client else None
    if name == "gemini":
        s = GeminiBatchSummarizer(repo=repo)
        return s if s.client else None
    if name == "openai":
        base_url = os.environ.get("OPENAI_API_BASE", "https://api.openai.com/v1")
        s = _make_openai_compat(
            api_key=os.environ.get("OPENAI_API_KEY", "local-llm"),
            base_url=base_url,
            model=model_override or os.environ.get("OPENAI_MODEL", openai_default_model(base_url)),
            repo=repo,
        )
        return s if s.client else None
    if name == "minimax":
        try:
            s = _make_openai_compat(
                api_key=os.environ.get("MINIMAX_API_KEY"),
                base_url="https://api.minimax.io/v1",
                model=model_override or "minimax-m2.7",
                repo=repo,
            )
        except ValueError:
            return None
        return s if s.client else None
    if name == "glm":
        try:
            s = _make_openai_compat(
                api_key=os.environ.get("ZHIPUAI_API_KEY"),
                base_url="https://api.z.ai/api/paas/v4/",
                model=model_override or "glm-5",
                repo=repo,
            )
        except ValueError:
            return None
        return s if s.client else None
    if name == "openrouter":
        try:
            s = _make_openai_compat(
                api_key=os.environ.get("OPENROUTER_API_KEY"),
                base_url="https://openrouter.ai/api/v1",
                model=model_override or "meta-llama/llama-3.3-70b-instruct:free",
                repo=repo,
            )
        except ValueError:
            return None
        return s if s.client else None
    return None


def get_provider_name(repo: Optional[str] = None) -> Optional[str]:
    """Return the active summarizer provider name, or None if disabled/unset.

    Priority: summarizer_provider config key > JCODEMUNCH_SUMMARIZER_PROVIDER env var > auto-detect by key.
    Auto-detect order: Anthropic > Gemini > OpenAI-compatible > MiniMax > GLM-5 > OpenRouter.

    `repo` routes the config read through the project-aware path so a
    `summarizer_provider` set in `.jcodemunch.jsonc` is honored (#304).
    """
    explicit = (_config.get("summarizer_provider", "", repo=repo) or os.environ.get("JCODEMUNCH_SUMMARIZER_PROVIDER", "")).lower().strip()
    if explicit in _VALID_PROVIDERS:
        return None if explicit == "none" else explicit

    # Auto-detect by env key — but NEVER auto-bill a paid cloud provider from a
    # bare key. A stray ANTHROPIC_API_KEY / GOOGLE_API_KEY / etc. in the
    # environment must not silently spend during indexing. Paid-cloud
    # auto-selection requires explicit opt-in; naming the provider bypasses this
    # (handled above). Free/local endpoints still auto-enable.
    allow_paid = _paid_summaries_allowed(repo)
    for env_var, name in _AUTO_DETECT_ORDER:
        if not os.environ.get(env_var):
            continue
        if not allow_paid and _auto_entry_is_paid_cloud(env_var, name):
            if name not in _WARNED_SUPPRESSED_PAID:
                _WARNED_SUPPRESSED_PAID.add(name)
                logger.warning(
                    "%s is set but paid-cloud AI summaries are opt-in — NOT billing "
                    "%s automatically. To enable, set summarizer_provider=%s (or "
                    "JCODEMUNCH_ALLOW_PAID_SUMMARIES=1). Indexing continues with "
                    "signature/docstring summaries.",
                    env_var, name, name,
                )
            continue
        return name
    return None


def _make_openai_compat(
    api_key: Optional[str],
    base_url: str,
    model: str,
    repo: Optional[str] = None,
) -> OpenAIBatchSummarizer:
    """Factory helper for OpenAI-compatible providers."""
    if not api_key:
        raise ValueError("Missing API key for OpenAI-compatible summarizer")
    return OpenAIBatchSummarizer(model=model, api_base=base_url, api_key=api_key, repo=repo)


def _docstring_summaries_enabled(repo: Optional[str] = None) -> bool:
    """Return True if the docstring-extraction tier is enabled (P1.5).

    Defaults to True for back-compat. When set to False via the
    ``summarize_from_docstrings`` config key, the docstring-extraction tier
    is skipped entirely and summaries fall through to AI summarization (if
    configured) or to the signature_fallback. Recommended for security-conscious
    deployments that want to eliminate the indirect-prompt-injection surface
    that docstring-extracted content introduces (F-04).
    """
    try:
        from .. import config as _cfg
        return bool(_cfg.get("summarize_from_docstrings", True, repo=repo))
    except Exception:
        return True  # config unavailable, preserve default behavior


def summarize_symbols_simple(symbols: list[Symbol]) -> list[Symbol]:
    """Tier 1 + Tier 3: Docstring extraction + signature fallback.

    No AI required. Fast and deterministic. Docstring tier honors the
    ``summarize_from_docstrings`` config key (P1.5); when disabled, symbols
    without an existing summary fall straight through to signature_fallback.
    """
    use_docstrings = _docstring_summaries_enabled()
    for sym in symbols:
        if sym.summary:
            continue

        # Try docstring (gated by P1.5 config)
        if use_docstrings and sym.docstring:
            sym.summary = extract_summary_from_docstring(sym.docstring)

        # Fall back to signature
        if not sym.summary:
            sym.summary = signature_fallback(sym)

    return symbols


def summarize_symbols(
    symbols: list[Symbol],
    use_ai: bool = True,
    repo: Optional[str] = None,
    source_for: Optional[Callable[[str], Optional[str]]] = None,
    report: Optional[dict] = None,
) -> list[Symbol]:
    """Full three-tier summarization.

    Tier 1: Docstring extraction (free)
    Tier 2: AI batch summarization (Claude Haiku, Gemini Flash, OpenAI, MiniMax, GLM-5)
    Tier 3: Signature fallback (always works)

    Provider selection (Tier 2 priority):
      1. ANTHROPIC_API_KEY set or provider=anthropic → Claude Haiku
      2. GOOGLE_API_KEY set or provider=gemini       → Gemini Flash
      3. OPENAI provider/base                         → OpenAI-compatible endpoint
      4. MINIMAX_API_KEY set or provider=minimax     → MiniMax M2.7
      5. ZHIPUAI_API_KEY set or provider=glm         → GLM-5
      6. OPENROUTER_API_KEY set or provider=openrouter → OpenRouter
      - None set               → skip to Tier 3

    `repo` (absolute path of the index source_root) routes config reads
    through the project-aware path so `summarizer_provider` /
    `summarizer_model` / `use_ai_summaries` set in `.jcodemunch.jsonc` are
    honored at runtime (#304). Defaults to None for callers that don't have
    a repo context, preserving the global-only behavior.

    `source_for` maps a rel path to the text the index holds for that file; it is
    what `summarizer_body_chars` sends. Without it no symbol body is sent.

    `report`, when given, receives `provider_failed`: the ids of the symbols
    the provider was asked to summarize and did not (#1282). It is empty when
    no provider was called, so a signature fallback outside it is the
    pipeline's answer, never a provider failure. When the configuration names
    a provider whose client cannot be built (a missing key, a remote base the
    localhost rule refuses), `report` receives `provider_unavailable`: that
    name (L-274). No request was sent, so nothing is in `provider_failed`.
    """
    # Tier 1: Extract from docstrings (gated by summarize_from_docstrings, P1.5)
    if _docstring_summaries_enabled(repo=repo):
        for sym in symbols:
            if sym.docstring and not sym.summary:
                sym.summary = extract_summary_from_docstring(sym.docstring)

    # Tier 2: AI summarization for remaining symbols
    if use_ai:
        summarizer = _create_summarizer(repo=repo)
        if summarizer:
            summarizer.source_for = source_for
            symbols = summarizer.summarize_batch(symbols)
            if report is not None:
                report["provider_failed"] = summarizer.failed_ids()
        elif report is not None:
            unavailable = _named_provider(repo=repo)
            if unavailable:
                report["provider_unavailable"] = unavailable

    # Tier 3: Signature fallback for any still missing
    for sym in symbols:
        if not sym.summary:
            sym.summary = signature_fallback(sym)

    return symbols


def keep_stored_summaries(
    symbols: list[Symbol],
    stored: dict[str, tuple[str, str]],
    report: dict,
    *,
    require_hash: bool = False,
) -> dict[str, int]:
    """Give back the stored summary a provider could not replace (#1282, L-274, L-323).

    THE ONE rule every caller of `summarize_symbols` applies when it has a stored
    summary to lose: `summarize_repo` and the indexer's re-parse paths.
    `stored` maps a symbol id to its stored `(summary, content_hash)`.

    A symbol keeps what was stored when the provider was asked for it and gave
    no summary (`report["provider_failed"]`), or when the configured provider
    never got a client (`report["provider_unavailable"]`) and the symbol was
    left with its signature fallback. A docstring summary is the pipeline's own
    answer and is written. A symbol whose body changed keeps nothing: a summary
    of the old body is not a summary of this one.

    ``require_hash`` is for a caller that re-parsed the file: the stored and
    parsed symbols are two readings, so a summary is kept only when both carry
    a content hash and the hashes match. A missing hash on either side is a
    comparison that could not be made, never an unchanged body (several
    extractors build symbols with no hash, and migrated rows store ``''``).
    `summarize_repo` compares a stored row with itself and keeps the default.

    Returns the counts the caller reports: `provider_fallbacks` (symbols the
    provider was asked for and did not answer), `failed_kept` and
    `unavailable_kept`.
    """
    failed = report.get("provider_failed") or set()
    unavailable = report.get("provider_unavailable")
    counts = {"provider_fallbacks": 0, "failed_kept": 0, "unavailable_kept": 0}
    for sym in symbols:
        was_failed = sym.id in failed
        if was_failed:
            counts["provider_fallbacks"] += 1
        elif not unavailable:
            continue
        previous, previous_hash = stored.get(sym.id, ("", ""))
        if not previous or previous == sym.summary:
            continue
        if require_hash:
            if not (previous_hash and sym.content_hash and previous_hash == sym.content_hash):
                continue
        elif previous_hash and sym.content_hash and previous_hash != sym.content_hash:
            continue
        if was_failed:
            sym.summary = previous
            counts["failed_kept"] += 1
        elif sym.summary == signature_fallback(sym):
            sym.summary = previous
            counts["unavailable_kept"] += 1
    return counts


def unavailable_reason(provider: str, kept: int) -> str:
    """The `provider_unavailable_reason` every caller reports, in one wording."""
    reason = (
        f"summarizer provider '{provider}' is configured but its client could not be built "
        "(a missing API key, its SDK package not installed, or a remote endpoint refused "
        "without allow_remote_summarizer), so no request was sent"
    )
    if kept:
        reason += (
            f"; {kept} symbol(s) kept the summary they already had "
            "instead of a signature fallback"
        )
    return reason
