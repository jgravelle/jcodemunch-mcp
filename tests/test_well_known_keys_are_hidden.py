"""Keys that a service issues with a beginning of its own are masked in replies.

Every key here is made up, and put together at run time from a beginning and a
filler, so that no scanner takes this file for a leak.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from jcodemunch_mcp.redact import _PATTERNS, _PrefixPattern, redact_dict, redact_text
from jcodemunch_mcp.runtime.redact import redact_trace_record

HEX = "0123456789abcdef"
UPPER = "Q7ZP2MXK4JTR9WLD"
MIXED = "Ab3dEf6hIj9kLm2nOp5q"


def fill(n: int, alphabet: str = MIXED) -> str:
    return (alphabet * (n // len(alphabet) + 1))[:n]


# label, beginning, the rest at the length that the service issues
KEYS = [
    ("aws_access_key", "AK" + "IA", fill(16, UPPER)),
    ("aws_access_key", "AS" + "IA", fill(16, UPPER)),
    ("openai_api_key", "sk" + "-svcacct-", fill(150)),
    ("openai_api_key", "sk" + "-admin-", fill(120)),
    ("google_api_key", "AI" + "za", fill(35)),
    ("google_oauth_secret", "GOC" + "SPX-", fill(28)),
    ("google_access_token", "ya" + "29.", fill(120)),
    ("google_access_token", "ya" + "29.c.", fill(150)),
    ("stripe_key", "sk" + "_live_", fill(24)),
    ("stripe_key", "sk" + "_test_", fill(99)),
    ("stripe_key", "rk" + "_live_", fill(24)),
    ("stripe_key", "rk" + "_test_", fill(24)),
    ("stripe_webhook_secret", "wh" + "sec_", fill(32)),
    ("gitlab_token", "gl" + "pat-", fill(20)),
    ("gitlab_token", "gl" + "pat-", fill(27) + ".01." + fill(9, HEX)),
    ("gitlab_token", "gl" + "dt-", fill(20)),
    ("gitlab_token", "gl" + "rt-", fill(20)),
    ("gitlab_token", "gl" + "rtr-", fill(20)),
    ("gitlab_token", "gl" + "ptt-", fill(40, HEX)),
    ("gitlab_token", "gl" + "soat-", fill(20)),
    ("gitlab_token", "gl" + "cbt-", "64_" + fill(20)),
    ("gitlab_token", "gl" + "ft-", fill(20)),
    ("gitlab_token", "gl" + "jsrt-", fill(20)),
    ("gitlab_token", "gl" + "agent-", fill(50)),
    ("gitlab_token", "gl" + "imt-", fill(25)),
    ("gitlab_token", "gl" + "oas-", fill(64, HEX)),
    ("gitlab_token", "gl" + "ffct-", fill(20)),
    ("gitlab_token", "gl" + "wt-", fill(20)),
    ("gitlab_token", "gl" + "hcat-", fill(20)),
    ("npm_token", "np" + "m_", fill(36)),
    ("pypi_token", "py" + "pi-AgE", fill(150)),
    ("huggingface_token", "h" + "f_", fill(34)),
    ("groq_api_key", "gs" + "k_", fill(52)),
    ("openrouter_api_key", "sk" + "-or-v1-", fill(64, HEX)),
    ("sendgrid_api_key", "S" + "G.", fill(22) + "." + fill(43)),
    ("digitalocean_token", "do" + "p_v1_", fill(64, HEX)),
    ("digitalocean_token", "do" + "o_v1_", fill(64, HEX)),
    ("digitalocean_token", "do" + "r_v1_", fill(64, HEX)),
    ("shopify_token", "shp" + "at_", fill(32, HEX)),
    ("shopify_token", "shp" + "ca_", fill(32, HEX)),
    ("shopify_token", "shp" + "pa_", fill(32, HEX)),
    ("shopify_token", "shp" + "ss_", fill(32, HEX)),
    ("shopify_token", "shp" + "ua_", fill(32, HEX)),
    ("shopify_token", "shp" + "tka_", fill(32, HEX)),
    ("shopify_token", "shp" + "rt_", fill(32, HEX)),
    ("databricks_token", "da" + "pi", fill(32, HEX)),
    ("databricks_token", "do" + "se", fill(32, HEX + "gh")),
    ("databricks_token", "da" + "pi", fill(32, HEX) + "-2"),
    ("vault_token", "hv" + "s.", fill(24)),
    ("vault_token", "hv" + "b.", fill(138)),
    ("vault_token", "hv" + "r.", fill(90)),
    ("docker_token", "dckr" + "_pat_", fill(27)),
    ("docker_token", "dckr" + "_oat_", fill(32)),
]
IDS = [f"{label}-{begin}{len(rest)}" for label, begin, rest in KEYS]

LINES = [
    "{}",
    'client = Client("{}")',
    "client = Client('{}');",
    "SERVICE_VALUE={}",
    "backup_{}.csv",
    "MY_{} = 1",
    "value: {}  # rotate me",
    "curl -H 'X-Whatever: {}' https://example.test",
    "https://example.test/?q=1&v={}&w=2",
    "https://example.test/?v%3D{}",
    "| `{}` | the key |",
    '"line one\\n{}\\nline three"',
    '"a\\u003d{}\\u0026b"',
    '"a\\x22{}\\x22"',
    "https://example.test/?next=%2Fa%253D{}",
    "<string>{}</string>",
]


def test_security_md_names_each_beginning():
    """The table there says that a kind of key which is not in it passes."""
    text = (Path(__file__).parent.parent / "SECURITY.md").read_text(encoding="utf-8")
    table = "".join(line for line in text.splitlines() if line.startswith("| "))
    begins = {b for _, pat in _PATTERNS if isinstance(pat, _PrefixPattern) for b in pat.prefixes}
    # The older rows, which are plain patterns.
    begins |= {"github_pat_", "sk-ant-", "sk-proj-"}
    begins |= {f"gh{c}_" for c in "pousr"} | {f"xox{c}-" for c in "bpasor"}
    assert begins <= set(re.findall(r"`([^`]+)`", table))


@pytest.mark.parametrize("label, begin, rest", KEYS, ids=IDS)
def test_a_key_is_hidden_whole_in_every_kind_of_line(label, begin, rest):
    for line in LINES:
        got = redact_text(line.format(begin + rest))
        assert got == line.format(f"[REDACTED:{label}]"), line


@pytest.mark.parametrize(
    "label, begin, rest",
    [k for k in KEYS if not k[2].endswith("-2") and k[0] != "aws_access_key"],
)
def test_a_longer_key_leaves_no_end_behind(label, begin, rest):
    """The length is a minimum: a service that adds characters stays covered."""
    longer = rest + (HEX if set(rest) <= set(HEX + "gh") or ".01." in rest else MIXED)
    assert redact_text(f"k = '{begin}{longer}'") == f"k = '[REDACTED:{label}]'"


@pytest.mark.parametrize("label, begin, rest", KEYS, ids=IDS)
def test_a_beginning_inside_a_word_is_ordinary_text(label, begin, rest):
    """Base64 holds any short run of letters sooner or later."""
    text = f"data = 'xY{begin}{rest}'"
    assert f"[REDACTED:{label}]" not in redact_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "PREFIXES = ('AIza', 'GOCSPX-', 'ya29.', 'glpat-', 'npm_', 'hf_', 'gsk_', 'SG.', 'dapi', 'hvs.')",
        "npm_config_registry_and_some_other_long_setting_name = 1",
        "from npm_package_with_a_very_long_descriptive_name import thing",
        "hf_hub_download(repo_id, filename, cache_dir=cache_dir, revision=rev)",
        "hf_model_configuration_for_sequence_classification = load()",
        "sk_live_your_key_here",
        "sk_test_...",
        "STRIPE = 'sk_live_xxxx'",
        "pk = 'pk_live_" + fill(24) + "'",
        "whsec_your_webhook_signing_secret_goes_here",
        "glpat-<your-token>",
        "pypi-attestations and pypi-simple are packages",
        "class='sk-admin-dashboard-navigation-row'",
        "hvs.someVeryLongAttributeNameOnThisObject.run()",
        "ya29.someAttributeNameThatIsLongOnThisObject.run()",
        "https://hooks.slack.com/services/your-webhook-path-goes-here",
        "SG.Configuration.GetSectionThatHasAVeryLongNameIndeedForReal()",
        "dapi_client_for_the_deployment_service = make()",
        "dapiserver.example.test/deadbeef",
        "gsk_estimator = GridSearchKernelEstimatorWithManyParameters()",
        "https://hooks.slack.com/services/T000/B000/XXX",
        "https://api.slack.com/messaging/webhooks",
        "shpat_xxxxxxxxxxxxxxxx",
        "dckr_pat_TOKEN",
    ],
)
def test_ordinary_code_and_short_placeholders_come_back_as_written(text):
    assert redact_text(text) == text


def test_a_slack_webhook_keeps_its_host():
    path = "services/T" + fill(9, "A1B2") + "/B" + fill(9, "A1B2") + "/" + fill(24)
    got = redact_text(f"url = 'https://hooks.slack.com/{path}'")
    assert got == "url = 'https://hooks.slack.com/[REDACTED:slack_webhook]'"


@pytest.mark.parametrize("slash", ["\\/", "\\\\/", "%2F", "%2f", "\\u002f"])
def test_a_slack_webhook_with_escaped_slashes_is_hidden(slash):
    colon = "%3A" if "%" in slash else ":"
    parts = ["services", "T" + fill(9, "A1B2"), "B" + fill(9, "A1B2"), fill(24)]
    host = f"https{colon}{slash}{slash}hooks.slack.com{slash}"
    got = redact_text(f'"{host}{slash.join(parts)}"')
    assert got == f'"{host}[REDACTED:slack_webhook]"'


# label, beginning, the shortest rest that is hidden
SHORTEST = [
    ("openai_api_key", "sk" + "-svcacct-", fill(20)),
    ("google_api_key", "AI" + "za", fill(35)),
    ("google_oauth_secret", "GOC" + "SPX-", fill(24)),
    ("google_access_token", "ya" + "29.", fill(20)),
    ("stripe_key", "sk" + "_live_", fill(20)),
    ("stripe_webhook_secret", "wh" + "sec_", fill(32)),
    ("gitlab_token", "gl" + "pat-", fill(20)),
    ("npm_token", "np" + "m_", fill(36)),
    ("pypi_token", "py" + "pi-AgE", fill(50)),
    ("huggingface_token", "h" + "f_", fill(34)),
    ("groq_api_key", "gs" + "k_", fill(48)),
    ("openrouter_api_key", "sk" + "-or-v1-", fill(40, HEX)),
    ("sendgrid_api_key", "S" + "G.", fill(20) + "." + fill(39)),
    ("digitalocean_token", "do" + "p_v1_", fill(64, HEX)),
    ("shopify_token", "shp" + "at_", fill(32, HEX)),
    ("databricks_token", "da" + "pi", fill(32, HEX)),
    ("vault_token", "hv" + "s.", fill(24)),
    ("docker_token", "dckr" + "_pat_", fill(24)),
    ("aws_access_key", "AS" + "IA", fill(16, UPPER)),
    ("slack_webhook", "https://hooks.slack.com/", "services" + "/T1/B2/" + fill(13)),
]


@pytest.mark.parametrize("label, begin, rest", SHORTEST, ids=[s[0] for s in SHORTEST])
def test_one_character_less_is_ordinary_text(label, begin, rest):
    """A shorter minimum would start to hide ordinary code."""
    assert f"[REDACTED:{label}]" in redact_text(f"k = '{begin}{rest}'")
    short = f"k = '{begin}{rest[:-1]}'"
    assert redact_text(short) == short


def test_every_row_with_a_beginning_has_its_shortest_key_here():
    rows = {label for label, pat in _PATTERNS if isinstance(pat, _PrefixPattern)}
    assert rows <= {label for label, _, _ in SHORTEST}


def test_each_beginning_has_a_key_here():
    begins = {b for _, pat in _PATTERNS if isinstance(pat, _PrefixPattern) for b in pat.prefixes}
    assert begins <= {begin for _, begin, _ in KEYS}


@pytest.mark.parametrize(
    "label, begin, rest",
    # The generic row ends at a dot and wants a capital, a small letter and a digit.
    [k for k in KEYS if "." not in k[1] + k[2] and k[0] != "openai_api_key"],
)
def test_a_value_that_was_hidden_whole_leaves_no_part(label, begin, rest):
    """The name beside a value hides all of it, also when a key stands inside."""
    head, tail = "Head1Middle9Part-", "_Zz9TailOfRowQq8"
    for value in (begin + rest + tail, head + begin + rest):
        assert redact_text(f"api_key = '{value}'") == "api_key = '[REDACTED:generic_api_key]'"


def test_a_reply_and_a_runtime_trace_hide_them_too():
    """The two places that use the list: every tool reply, and ingested traces."""
    keys = [begin + rest for _, begin, rest in KEYS]
    reply, n = redact_dict({"results": [{"source": f'x = "{k}"'} for k in keys]})
    assert n == len(keys)
    record, _ = redact_trace_record({"message": " ".join(keys)}, "stack_log")
    for k in keys:
        assert k not in str(reply)
        assert k not in str(record)


def test_a_beginning_that_leads_nowhere_does_not_cover_the_key_after_it():
    key = "gl" + "pat-" + fill(20)
    assert redact_text(f"xglpat-{key}") == "xglpat-[REDACTED:gitlab_token]"
    assert redact_text(f"glpat- npm_ {key}") == "glpat- npm_ [REDACTED:gitlab_token]"


def test_two_keys_on_one_line_are_both_hidden():
    a, b = "AI" + "za" + fill(35), "h" + "f_" + fill(34)
    assert (
        redact_text(f"{a},{b}")
        == "[REDACTED:google_api_key],[REDACTED:huggingface_token]"
    )


@pytest.mark.parametrize(
    "unit",
    [p for _, pat in _PATTERNS if isinstance(pat, _PrefixPattern) for p in pat.prefixes],
)
def test_a_long_run_of_beginnings_takes_linear_time(unit):
    """One pass over a long text takes about as long as sixteen over a sixteenth of it.

    Purely quadratic code takes sixteen times as long. The limit, 8/3, is where
    a quadratic part takes twice the time of the linear part on the long text;
    growth with an exponent above 1.36 is over it too. Both sides are the same
    amount of work, so a busy machine slows them about equally. A miss is
    measured again, and each side keeps its best time of all rounds.
    """

    def text(n: int) -> str:
        return " ".join([unit + "a"] * n) + unit * n

    def took(passes: int, over: str) -> float:
        t = time.perf_counter()
        for _ in range(passes):
            redact_text(over)
        return time.perf_counter() - t

    short, long = text(500), text(8000)
    took(1, short)
    in_parts = in_one = float("inf")
    for _ in range(5):
        for _ in range(3):
            in_parts = min(in_parts, took(16, short))
            in_one = min(in_one, took(1, long))
        if in_one < 8 / 3 * max(in_parts, 0.0015):
            break
    assert in_one < 8 / 3 * max(in_parts, 0.0015)
