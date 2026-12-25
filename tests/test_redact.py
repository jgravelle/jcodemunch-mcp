"""Tests for redact.py — response-level secret redaction.

Covers findings F1 (pattern tightening), F2 (depth cap), F6 (_meta scan).
"""

import pytest

from jcodemunch_mcp.redact import redact_dict, redact_text, _redact_string, _shannon_entropy


# ── F1: pattern tightening ─────────────────────────────────────────────────

class TestBearerTokenPattern:
    """bearer_token is header-anchored; doesn't match identifiers."""

    def test_identifier_in_source_is_preserved(self):
        # `token ` followed by 20+ chars in code must NOT redact.
        source = "def refresh_token  session_identifier_for_handler():\n    pass"
        out, count = _redact_string(source)
        assert count == 0
        assert out == source

    def test_lowercase_token_word_boundary_preserved(self):
        source = "The token validates_against_our_service_boundary_checks_ok"
        out, count = _redact_string(source)
        assert count == 0

    def test_authorization_bearer_header_redacted(self):
        header = "Authorization: Bearer eyJabcdefghijklmnopqrst.u.v"
        out, count = _redact_string(header)
        assert count >= 1
        assert "[REDACTED:" in out

    def test_bare_bearer_in_prose_preserved(self):
        # Bare `Bearer <token>` outside an Authorization header is too noisy —
        # docstrings referencing the word Bearer produced false positives
        # (audit finding F9). We now require the `Authorization` anchor.
        line = "Send a Bearer abcdefghij1234567890 request to the endpoint."
        out, count = _redact_string(line)
        assert count == 0
        assert out == line

    def test_authorization_bearer_case_insensitive(self):
        # Anchor is case-insensitive; common header casings all redact.
        for header in (
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz12345",
            "authorization=Bearer abcdefghijklmnopqrstuvwxyz12345",
            "AUTHORIZATION : Bearer abcdefghijklmnopqrstuvwxyz12345",
        ):
            out, count = _redact_string(header)
            assert count >= 1, header
            assert "[REDACTED:bearer_token]" in out


class TestGenericApiKeyEntropy:
    """generic_api_key only redacts when entropy >= threshold."""

    def test_low_entropy_identifier_preserved(self):
        # `api_key: DEFAULT_CONFIG_IDENTIFIER_CONSTANT` — low entropy, identifier-shaped
        source = "api_key: DEFAULT_CONFIG_IDENTIFIER_CONSTANT_VALUE"
        out, count = _redact_string(source)
        assert count == 0
        assert out == source

    def test_high_entropy_secret_redacted(self):
        # Dense random 40+ char base62 value
        source = "api_key=aZ3x9Kp2Rt8QwE4uYi7Om6Ln5Vb0Cf1Dg2Hj3Kl4Mn"
        out, count = _redact_string(source)
        assert count >= 1
        assert "[REDACTED:generic_api_key]" in out


class TestShannonEntropy:
    def test_empty_string(self):
        assert _shannon_entropy("") == 0.0

    def test_single_char(self):
        assert _shannon_entropy("aaaaa") == 0.0

    def test_high_entropy_is_higher(self):
        low = _shannon_entropy("DEFAULT_CONFIG_IDENTIFIER_CONSTANT")
        high = _shannon_entropy("aZ3x9Kp2Rt8QwE4uYi7Om6Ln5Vb0Cf1Dg")
        assert high > low


# ── F2: depth cap redacts instead of leaking ──────────────────────────────

class TestDepthCap:
    def test_past_depth_cap_is_sentinel_not_raw(self):
        # Build a nested dict 25 levels deep with a secret at the leaf.
        secret = "-----BEGIN RSA PRIVATE KEY-----"
        leaf = {"key": secret}
        nested = leaf
        for _ in range(25):
            nested = {"x": nested}
        out, _ = redact_dict(nested)
        # Walk down: at some point we hit the sentinel. Verify the raw secret
        # never survives end-to-end.
        flat = repr(out)
        assert secret not in flat

    def test_past_depth_cap_collapses_short_strings_too(self):
        # Prior cap logic returned short (<16-char) strings unchanged past
        # depth 20 — a 15-char AWS access-key prefix could slip through
        # (audit finding F10). Any string at the cap must now become a
        # sentinel.
        short_prefix = "AKIAIOSFODNN7"  # 13 chars, still a recognizable leak
        leaf = {"x": short_prefix}
        nested = leaf
        for _ in range(25):
            nested = {"n": nested}
        out, _ = redact_dict(nested)
        assert short_prefix not in repr(out)


# ── F6: _meta string fields get scanned ────────────────────────────────────

class TestMetaScanning:
    def test_meta_string_scanned_for_secrets(self):
        aws_key = "AKIAIOSFODNN7EXAMPLE"
        payload = {"_meta": {"hint": f"See {aws_key} for context"}}
        out, count = redact_dict(payload)
        assert count >= 1
        assert aws_key not in repr(out)
        assert "[REDACTED:aws_access_key]" in out["_meta"]["hint"]

    def test_meta_numeric_fields_passed_through(self):
        payload = {"_meta": {"timing_ms": 12.3, "tokens_saved": 4000}}
        out, _ = redact_dict(payload)
        assert out["_meta"]["timing_ms"] == 12.3
        assert out["_meta"]["tokens_saved"] == 4000

    def test_meta_nested_container_scanned(self):
        aws_key = "AKIAIOSFODNN7EXAMPLE"
        payload = {"_meta": {"errors": [f"failed with {aws_key}"]}}
        out, count = redact_dict(payload)
        assert count >= 1
        assert aws_key not in repr(out)


class TestBearerTokenQuotedForms:
    """A quoted key or value (JSON, dict literal, shell, Markdown) is redacted."""

    TOKEN = "abcdefghijklmnopqrstuvwxyz12345"

    def test_quoted_header_forms_redacted(self):
        t = self.TOKEN
        for line in (
            f'"Authorization": "Bearer {t}"',
            f"'Authorization': 'Bearer {t}'",
            f'headers = {{"Authorization": "Bearer {t}"}}',
            f'authorization="Bearer {t}"',
            f'Authorization = "Bearer {t}"',
            f'{{"Authorization":\n    "Bearer {t}", "x": 1}}',
            f"`Authorization`: `Bearer {t}`",
            r'{\"Authorization\": \"Bearer ' + t + r'\"}',
            f'"Authorization": "bearer {t}"',
            f'"Proxy-Authorization": "BEARER {t}"',
        ):
            out, count = _redact_string(line)
            assert count == 1, line
            assert t not in out, line
            assert "[REDACTED:bearer_token]" in out, line

    def test_quoted_non_secrets_preserved(self):
        for line in (
            'The "Authorization" header takes "Bearer" then a short token.',
            f'"Authorization": "Bearer {self.TOKEN[:19]}"',
            '"Authorization": "Basic dXNlcjpwYXNzd29yZA=="',
            '"Authorization": "Bearer "',
        ):
            out, count = _redact_string(line)
            assert count == 0, line
            assert out == line


class TestKeyAnchoredSubscriptAndEscapedForms:
    """A key-anchored value after a closing subscript or JSON-escaped quotes."""

    AWS = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    API = "aB3dE5gH7jK9mN1pQ3" + "sT5vW7yZ1bC3dE5fG"  # gitleaks:allow (a test value, not a credential)
    CLIENT = "aaaaaaaaaa~._-ZZZZZZZZZZZZZZZZZZZZZZZZZ"

    def test_subscript_assignments_redacted(self):
        for line, secret, label in (
            (f'os.environ["AWS_SECRET_ACCESS_KEY"] = "{self.AWS}"', self.AWS, "aws_secret_key"),
            (f"os.environ['AWS_SECRET_ACCESS_KEY'] = '{self.AWS}'", self.AWS, "aws_secret_key"),
            (f'config["api_key"] = "{self.API}"', self.API, "generic_api_key"),
            (f"settings['client_secret'] = '{self.CLIENT}'", self.CLIENT, "azure_client_secret"),
        ):
            out, count = _redact_string(line)
            assert count == 1, line
            assert secret not in out, line
            assert f"[REDACTED:{label}]" in out, line

    def test_json_escaped_forms_redacted(self):
        bs = chr(92)
        for line, secret in (
            ('os.environ[' + bs + '"AWS_SECRET_ACCESS_KEY' + bs + '"] = ' + bs + '"' + self.AWS + bs + '"', self.AWS),
            ('{' + bs + '"api_key' + bs + '": ' + bs + '"' + self.API + bs + '"}', self.API),
            ('{' + bs + '"client_secret' + bs + '": ' + bs + '"' + self.CLIENT + bs + '"}', self.CLIENT),
        ):
            out, count = _redact_string(line)
            assert count == 1, line
            assert secret not in out, line

    def test_short_or_identifier_values_preserved(self):
        for line in (
            'os.environ["AWS_SECRET_ACCESS_KEY"] = "short"',
            'config["api_key"] = "DEFAULT_CONFIG_IDENTIFIER_CONSTANT_VALUE"',
            'settings["client_secret"] = "tooshort"',
        ):
            out, count = _redact_string(line)
            assert count == 0, line
            assert out == line


_JWT = "eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "." + "c" * 12


@pytest.mark.parametrize(
    ("before", "after"),
    [("", ""), ("token_", " x"), ("%22", "%22"), ("eyJ.", ""), ("eyJshort.", "\n"), ("x.y.", " ")],
)
def test_a_jwt_is_masked_wherever_it_starts_in_a_run(before, after):
    from jcodemunch_mcp.runtime.redact import _redact_string as redact_trace

    masked = f"{before}[REDACTED:jwt]{after}"
    assert redact_text(before + _JWT + after) == masked
    assert redact_trace(before + _JWT + after)[0] == masked


def test_a_long_run_of_token_starts_is_read_once():
    """200 KB of `eyJ` with no dot took about 16 s: each one read the run to its end."""
    import time

    text = "eyJ" * 66_000
    started = time.perf_counter()
    assert redact_text(text) == text
    assert time.perf_counter() - started < 3
    # The run is the first part of a token after all.
    assert redact_text(text + _JWT[_JWT.index(".") :]) == "[REDACTED:jwt]"
