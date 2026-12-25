"""Response-level secret redaction for tool output.

Scans string values inside tool-response dicts for credential patterns and
replaces them with ``[REDACTED:<type>]`` placeholders.  Designed to prevent
accidental secret leakage into LLM context windows.

Patterns are deliberately conservative (high-entropy + structural anchors)
to avoid false-positives on code identifiers and documentation.

Controlled by the ``redact_response_secrets`` config key (default: ``true``).
Disable with ``"redact_response_secrets": false`` in config.jsonc or
``JCODEMUNCH_REDACT_RESPONSE_SECRETS=0`` environment variable.
"""

from __future__ import annotations

import logging
import math
import os
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Pattern registry: (label, compiled regex)
# ---------------------------------------------------------------------------
# Each pattern must include a named group ``secret`` spanning the value to
# redact.  If no named group, the entire match is redacted.
#
# We anchor on structural prefixes (AKIA, ya29., eyJ, etc.) so we don't
# false-positive on ordinary code tokens.
# ---------------------------------------------------------------------------

# The key-anchored patterns below (aws_secret_key, azure_*, generic_api_key)
# read a value after the key name, a separator of spaces, `:`, `=`, quotes,
# `]` (the key closes a subscript: os.environ["AWS_SECRET_ACCESS_KEY"] = "...")
# and a backslash (the same line stored JSON-escaped, in a notebook).

_PATTERNS: list[tuple[str, re.Pattern]] = [
    # AWS access key IDs: always start with AKIA and are 20 chars
    ("aws_access_key", re.compile(
        r"(?<![A-Za-z0-9/+])(?P<secret>AKIA[0-9A-Z]{16})(?![A-Za-z0-9/+])"
    )),
    # AWS secret keys: 40-char base64 after a key-like context
    ("aws_secret_key", re.compile(
        r"(?i)(?:aws_secret|secret_access_key|aws_secret_access_key)"
        r"[\s:=\"'\]\\]+(?P<secret>[A-Za-z0-9/+=]{40})"
    )),
    # GCP service account emails
    ("gcp_service_account", re.compile(
        r"(?P<secret>[a-z][a-z0-9\-]{4,28}[a-z0-9]@[a-z0-9\-]+\.iam\.gserviceaccount\.com)"
    )),
    # Azure storage account keys (base64, 88 chars with == padding)
    ("azure_storage_key", re.compile(
        r"(?i)(?:account_?key|storage_?key|azure_?key)"
        r"[\s:=\"'\]\\]+(?P<secret>[A-Za-z0-9/+=]{86,90}==)"
    )),
    # Azure client secret / tenant patterns
    ("azure_client_secret", re.compile(
        r"(?i)(?:client_?secret|azure_?secret)"
        r"[\s:=\"'\]\\]+(?P<secret>[A-Za-z0-9~._\-]{34,})"
    )),
    # JWT tokens (three dot-separated base64url segments)
    ("jwt", re.compile(
        r"(?P<secret>eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_\-]{10,})"
    )),
    # Bearer tokens in Authorization-header form.
    # Require the `Authorization` header prefix — matching a bare `Bearer`
    # produced false positives on prose/docstrings containing the word
    # (audit finding F9). A quote, escaped quote or backtick may close the
    # key and open the value (JSON, dict literals, shell, Markdown), and the
    # scheme name is case-insensitive (RFC 7235). The token takes RFC 6750's
    # b64token set (letters, digits, `- . _ ~ + /`, trailing `=`) plus `!`,
    # which Salesforce tokens carry after a 15-character org id, and `\!`
    # with any number of backslashes: the shell form Salesforce's cURL docs
    # give inside double quotes, and that line stored JSON-escaped (`\\!`)
    # in a fixture, a notebook or a Postman collection (#1558).
    ("bearer_token", re.compile(
        r"(?i:authorization)\\?[\"'`]?\s*[:=]\s*\\?[\"'`]?(?i:bearer)\s+"
        r"(?P<secret>(?:[A-Za-z0-9_\-.~+/!]|\\+!){20,}=*)"
    )),
    # GitHub personal access tokens (ghp_, gho_, ghu_, ghs_, ghr_)
    ("github_token", re.compile(
        r"(?P<secret>gh[pousr]_[A-Za-z0-9_]{36,})"
    )),
    # GitHub fine-grained PATs (github_pat_...). The classic gh[pousr]_ pattern
    # above does NOT match these — different prefix shape.
    ("github_fine_grained_pat", re.compile(
        r"(?P<secret>github_pat_[A-Za-z0-9_]{20,})"
    )),
    # Anthropic API keys (sk-ant-...). Listed BEFORE the OpenAI pattern so the
    # ant- form is labelled + redacted first; the OpenAI bare branch then can't
    # re-scan it.
    ("anthropic_api_key", re.compile(
        r"(?P<secret>sk-ant-[A-Za-z0-9_-]{20,})"
    )),
    # OpenAI API keys: project keys (sk-proj-...) and legacy bare keys (sk-...).
    # The bare branch forbids a hyphen so it can't swallow an sk-ant- key.
    ("openai_api_key", re.compile(
        r"(?P<secret>sk-(?:proj-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{20,}))"
    )),
    # Slack tokens
    ("slack_token", re.compile(
        r"(?P<secret>xox[bpasor]-[A-Za-z0-9\-]{10,})"
    )),
    # Private key blocks are not one pattern: see `mask_private_keys`.
    # Generic high-entropy API key patterns (key=... or api_key=...)
    # Requires 32+ chars of high-entropy content to reduce false positives
    ("generic_api_key", re.compile(
        r"(?i)(?:api_?key|apikey|secret_?key|auth_?token|access_?token)"
        r"[\s:=\"'\]\\]+(?P<secret>[A-Za-z0-9_\-]{32,})"
    )),
    # Credentials only (L-423 ruling): a private IPv4 address or an email
    # address grants nothing, and masking one in returned source leaves a
    # caller holding text that is not the file's. The runtime trace ingest
    # strips IPs and emails as PII with its own patterns (runtime/redact.py).
]


# ---------------------------------------------------------------------------
# Private key blocks
# ---------------------------------------------------------------------------
# The key is the lines AFTER the BEGIN line, in whatever form the file holds
# them. ⚠⚠ A pattern for the BEGIN line alone put a marker over the label and
# let the key through. ⚠⚠ The mask keeps the length of what it covers, so line
# numbers and byte offsets into the text still hold: mask the whole file, then
# cut (`mask_file_text`). A piece cut first may hold no BEGIN line, and nothing
# in it says it is a key.

_KEY_MARK = "[REDACTED:private_key]"
_PEM_MARKER = re.compile(
    r"-----(?P<edge>BEGIN|END) (?P<label>[A-Z0-9]{1,20}(?: [A-Z0-9]{1,20}){0,4})-----"
)
_PRIVATE_LABEL = re.compile(r"(?:^|\s)PRIVATE KEY(?: BLOCK)?$")
# A line ends for real, or as the escape a string or JSON file holds (`\n`,
# `\\n`, `\r\n`).
_KEY_LINE_END = re.compile(r"\r\n|\r|\n|(?:\\{1,8}r)?\\{1,8}n")
_KEY_LINE_START = re.compile(r"""[ \t]*(?:(?://|/\*|\#|\*|>|\||;|--?|<<|[+.,(\[{])[ \t]*){0,4}(?:[A-Za-z@$]{0,2}["'`]{1,3})?[ \t]*""")
_KEY_LINE_TAIL = " \t,;.)]}&\\<\"'`"
_KEY_TEXT = re.compile(r"(?:[A-Za-z0-9+=]|\\{0,4}/)+")
_KEY_HEADERS = re.compile(r"(?:(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset|MessageID): [^ \t]*[ \t]*)*")
_KEY_LONG_RUN = re.compile(r"(?:[A-Za-z0-9+=]|\\{0,4}/){40,}")
_KEY_IN_CALL = re.compile(r"""[^"'`\\]{1,80}["'`]""")
#: A full line of a key is longer than this; its last line may be shorter.
_KEY_LINE_MIN = 16
#: Between BEGIN and the key stand encryption headers and, in a string built up
#: line by line, two empty pieces for each line.
_KEY_GAP = 12
#: Read upwards from END, the key's short last line comes before any full one.
_ANY_CALL = "\0"


def _end(pattern: re.Pattern, line: str, start: int = 0) -> int:
    """Where ``pattern``, which can match nothing at all, ends."""
    found = pattern.match(line, start)
    return found.end() if found else start


def _mask_run(length: int) -> str:
    return (_KEY_MARK + "*" * (length - len(_KEY_MARK))) if length >= len(_KEY_MARK) else "*" * length


def _key_spans_in_line(line: str) -> Optional[list[tuple[int, int]]]:
    """Where the key text of one line is: ``[]`` for a blank or header line, None
    when the line is something else."""
    start = _end(_KEY_LINE_START, line)
    end = len(line.rstrip(_KEY_LINE_TAIL))
    if line[:end].endswith("+"):  # `"MIIE" +`: the operator, not the key's own `+`
        before = line[: end - 1].rstrip(" \t")
        if before[-1:] in ("'", '"', "`"):
            end = len(before)
    end = max(start, len(line[:end].rstrip(_KEY_LINE_TAIL)))
    after_header = _end(_KEY_HEADERS, line, start)
    header, start = after_header > start, min(end, after_header)
    if start == end:
        return []
    spans = []
    for word in re.finditer(r"[^ \t]+", line[start:end]):
        if not _KEY_TEXT.fullmatch(word.group()):
            return [] if header else None
        spans.append((start + word.start(), start + word.end()))
    # A key with its line ends turned into spaces has full lines before the last
    # word; `return someName` does not.
    if any(b - a < _KEY_LINE_MIN for a, b in spans[:-1]):
        return [] if header else None
    return spans


def _key_spans_in_call(line: str, last: Optional[str]) -> tuple[Optional[str], list[tuple[int, int]]]:
    """``(what stands before the string, its key text)`` for a key put together
    line by line: `key += "MIIE"`, `sb.append("MIIE")`. A short string counts
    only after the same words as the line before (``last``); an empty one or a
    header is no key text, and no end of the block either."""
    call = _KEY_IN_CALL.match(line)
    if call is None:
        return None, []
    at = call.end() - 1
    found = _key_spans_in_line(line[at:])
    if found is None:
        return None, []
    here = [(at + a, at + b) for a, b in found]
    if not here:
        return last or "", []
    if (last in (call.group(), _ANY_CALL) or _is_key_line(line, here, False)):
        return call.group(), here
    return None, []


def _is_key_line(line: str, spans: list[tuple[int, int]], closed: bool) -> bool:
    """Long enough for a full line of a key. With no END line to say the block
    goes on, a name alone on a line must not pass for one."""
    words = "".join(line[a:b] for a, b in spans)
    if closed or len(words) >= 40:
        return len(words) >= _KEY_LINE_MIN
    return (
        len(words) >= _KEY_LINE_MIN
        and any(c.isdigit() or c in "+/=" for c in words)
        and any(c.isupper() for c in words)
        and any(c.islower() for c in words)
    )


def _mask_key_lines(text: str, start: int, stop: int, closed: bool) -> list[tuple[int, int]]:
    """The key text in ``text[start:stop]``.

    ``closed``: an END line follows, so anything a key can look like is masked,
    whatever stands between. Otherwise the block was cut off, and the mask ends
    with the first line that does not look like key text.
    """
    spans: list[tuple[int, int]] = []
    at, long_line, short_after, blanks, first = start, False, 0, 0, True
    call: Optional[str] = None
    while at < stop:
        found = _KEY_LINE_END.search(text, at, stop)
        line_stop, after = (found.start(), found.end()) if found else (stop, stop)
        line = text[at:line_stop]
        here = _key_spans_in_line(line)
        full = bool(here) and _is_key_line(line, here, closed)
        if here and (full or (long_line and short_after < 2)):
            spans += [(at + a, at + b) for a, b in here]
            if full:
                long_line, short_after = True, 0
            else:
                short_after += 1
            blanks = 0
        elif here == []:
            blanks += 1
            if not closed and blanks > _KEY_GAP:
                break
        elif (made := _key_spans_in_call(line, call))[0] is not None:
            call, blanks = made[0], 0 if made[1] else blanks + 1
            if not closed and blanks > _KEY_GAP:
                break
            spans += [(at + a, at + b) for a, b in made[1]]
        else:
            runs = [m.span() for m in _KEY_LONG_RUN.finditer(line)]
            if not closed:  # the key's last line, with other text after it
                runs = [run for run in runs if run[0] <= _end(_KEY_LINE_START, line)]
            spans += [(at + a, at + b) for a, b in runs]
            if not closed and not first:
                break
            long_line = bool(runs)
        first = False
        at = after
    return spans


def mask_private_keys(text: str) -> tuple[str, int]:
    """``text`` with every private key block masked, and how many there were.

    The length and the line ends stay as they were. Public keys and
    certificates are left alone.
    """
    if "PRIVATE KEY" not in text or "-----" not in text:
        return text, 0
    markers = list(_PEM_MARKER.finditer(text))
    spans: list[tuple[int, int]] = []
    count = 0
    for i, marker in enumerate(markers):
        if not _PRIVATE_LABEL.search(marker["label"]):
            continue
        if marker["edge"] == "BEGIN":
            follows = markers[i + 1] if i + 1 < len(markers) else None
            closed = follows is not None and follows["edge"] == "END"
            stop = follows.start() if follows is not None else len(text)
            spans.append(marker.span())
            spans += _mask_key_lines(text, marker.end(), stop, closed)
            count += 1
        elif i == 0 or markers[i - 1]["edge"] != "BEGIN":
            # An END line alone: the text was cut inside the key.
            begin = markers[i - 1].end() if i else 0
            tail = _key_lines_before(text, begin, marker.start())
            spans += tail
            count += bool(tail)
    if not spans:
        return text, 0
    out, at = [], 0
    for a, b in spans:
        out += [text[at:a], _mask_run(b - a)]
        at = b
    out.append(text[at:])
    return "".join(out), count


def _key_lines_before(text: str, start: int, stop: int) -> list[tuple[int, int]]:
    """The key text that ends at ``stop``, read upwards to the first other line."""
    lines, at = [], start
    for found in _KEY_LINE_END.finditer(text, start, stop):
        lines.append((at, found.start()))
        at = found.end()
    lines.append((at, stop))
    spans: list[tuple[int, int]] = []
    seen_long, call = False, _ANY_CALL
    for a, b in reversed(lines):
        here = _key_spans_in_line(text[a:b])
        if here is None:
            made = _key_spans_in_call(text[a:b], call)
            if made[0] is not None:
                call = made[0]
                seen_long = seen_long or any(y - x >= _KEY_LINE_MIN for x, y in made[1])
                spans += [(a + x, a + y) for x, y in reversed(made[1])]
                continue
        if here is None:  # the key's first line, with other text before it
            line = text[a:b].rstrip(_KEY_LINE_TAIL)
            spans += [(a + m.start(), a + m.end()) for m in _KEY_LONG_RUN.finditer(line) if m.end() == len(line)]
            break
        full = bool(here) and _is_key_line(text[a:b], here, False)
        if seen_long and here and not full and a != start:
            break
        seen_long = seen_long or full
        spans += [(a + x, a + y) for x, y in reversed(here)]
    return spans[::-1] if seen_long or spans else []


def mask_file_text(text: str) -> str:
    """A whole file's text with its private keys masked, for a tool that returns
    part of it. ⚠⚠ Call it BEFORE the cut; the response's own redaction sees
    only the part. Unchanged when response redaction is off."""
    if "PRIVATE KEY" not in text or not is_redaction_enabled():
        return text
    return mask_private_keys(text)[0]


# Minimum Shannon entropy (bits per char) for the generic_api_key secret
# candidate. Real high-entropy tokens sit well above 3.5; typical code
# identifiers (snake_case_value_names) fall below.
_MIN_ENTROPY_BITS = 3.5


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    length = len(s)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _redact_string(text: str) -> tuple[str, int]:
    """Scan a single string for secrets and return (redacted_text, count).

    Returns the original string unchanged if no patterns match.
    """
    masked_before = _KEY_MARK in text
    text, count = mask_private_keys(text)
    # A tool masked the file before it took this part of it: one more to report.
    count = count or int(masked_before)
    for label, pattern in _PATTERNS:
        def _replacer(m: re.Match, _label: str = label) -> str:
            nonlocal count
            # For generic_api_key, avoid scrubbing identifier-shaped values
            # like `api_key: DEFAULT_CONFIG_IDENTIFIER_CONSTANT`. Real secrets
            # almost always mix cases and digits; SCREAMING_CASE and
            # snake_case identifiers do not. Require all three character
            # classes AND high entropy.
            if _label == "generic_api_key":
                try:
                    candidate = m.group("secret")
                    has_lower = any(c.islower() for c in candidate)
                    has_upper = any(c.isupper() for c in candidate)
                    has_digit = any(c.isdigit() for c in candidate)
                    if not (has_lower and has_upper and has_digit):
                        return m.group()
                    if _shannon_entropy(candidate) < _MIN_ENTROPY_BITS:
                        return m.group()
                except IndexError:
                    pass
            count += 1
            try:
                secret = m.group("secret")
                start = m.start("secret") - m.start()
                prefix = m.group()[:start]
                suffix = m.group()[start + len(secret):]
                return f"{prefix}[REDACTED:{_label}]{suffix}"
            except IndexError:
                return f"[REDACTED:{_label}]"

        text = pattern.sub(_replacer, text)
    return text, count


def redact_text(text: str) -> str:
    """Scrub secrets from ONE string and return it; the public single-string form.

    ``redact_dict`` is the response chokepoint. A producer that builds a
    string from an exception message before the response exists (a provider
    echoes the request, key included, into its error text) needs the same
    patterns at the point the string is made, and the private helper had no
    second consumer until then.
    """
    return _redact_string(text)[0]


def redact_dict(data: Any, _depth: int = 0) -> tuple[Any, int]:
    """Recursively redact secrets in a dict/list structure.

    Only scans string values; keys are never modified.
    Returns (redacted_data, total_redaction_count).

    Caps recursion at depth 20 to prevent pathological nesting.
    """
    if _depth > 20:
        # Don't return raw data past the cap — that would leak secrets we were
        # asked to scrub. Collapse every scalar/container to a sentinel; the
        # prior 16-char length gate let short high-signal prefixes (e.g. an
        # AWS access-key prefix) slip through (audit finding F10).
        if isinstance(data, (str, dict, list)):
            return "[REDACTED:depth_exceeded]", 1
        return data, 0

    total = 0

    if isinstance(data, dict):
        result = {}
        for key, value in data.items():
            # Inside _meta, bypass only scalar numeric/bool fields (timings,
            # counters). Strings and nested containers still get scanned —
            # secrets can land in _meta.hint, _meta.error, etc.
            # `source` and `content` carry raw code payloads from
            # get_symbol_source / get_file_content. The bearer_token pattern
            # is now header-anchored and generic_api_key is entropy-gated, so
            # normal code traverses cleanly; we still scan them for the
            # anchored high-confidence patterns (AWS keys, PEM blocks, etc.).
            if key == "_meta" and isinstance(value, dict):
                meta_result: dict = {}
                for mk, mv in value.items():
                    if isinstance(mv, (int, float, bool)) or mv is None:
                        meta_result[mk] = mv
                    else:
                        redacted, count = redact_dict(mv, _depth + 1)
                        meta_result[mk] = redacted
                        total += count
                result[key] = meta_result
                continue
            redacted, count = redact_dict(value, _depth + 1)
            result[key] = redacted
            total += count
        return result, total

    if isinstance(data, list):
        result_list = []
        for item in data:
            redacted, count = redact_dict(item, _depth + 1)
            result_list.append(redacted)
            total += count
        return result_list, total

    if isinstance(data, str) and len(data) >= 16:
        # Only scan strings long enough to plausibly contain a secret
        redacted_str, count = _redact_string(data)
        return redacted_str, count

    return data, 0


def is_redaction_enabled() -> bool:
    """Check whether response secret redaction is enabled.

    Controlled by config key ``redact_response_secrets`` (default: True)
    or env var ``JCODEMUNCH_REDACT_RESPONSE_SECRETS`` (set "0" to disable).
    """
    env = os.environ.get("JCODEMUNCH_REDACT_RESPONSE_SECRETS")
    if env is not None:
        return env not in ("0", "false", "no", "off")

    try:
        from . import config as _cfg
        val = _cfg.get("redact_response_secrets", True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.lower() not in ("0", "false", "no", "off")
        return bool(val)
    except Exception:
        return True  # safe default
