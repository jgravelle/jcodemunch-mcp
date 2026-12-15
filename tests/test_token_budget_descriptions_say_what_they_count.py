"""A `token_budget` description never promises a cap on the whole reply.

Every tool's budget counts one part of its reply (source text, signatures, a
flat per-record estimate, the capsule's entries) and the rest comes on top.
Seven descriptions called the budget a hard cap on the reply, or said the
reply was bounded by it, and a caller planning a context window around the
number got a reply up to five times larger (i2052; CHANGELOG, "a token
budget's description says what it counts").

The test reads the descriptions the server publishes, so a new tool with a
budget parameter is covered on arrival.
"""
from __future__ import annotations

import re

from jcodemunch_mcp import server

# Wording that claims the budget bounds the reply. "cap" alone is not here:
# winnow_symbols' max_results is a hard cap on a result COUNT, which is true,
# and get_repo_map "greedy-packs signatures (not bodies) under token_budget",
# which is what its budget counts.
_OVERCLAIM = re.compile(
    r"hard cap on (returned tokens|response payload|the response's payload|total tokens)"
    r"|end-to-end hard cap|bounded by token_budget|capsule under token_budget|cap response size",
    re.IGNORECASE,
)


def _published_tools():
    return server._build_tools_list(profile_override="full", surface_override="full")


def _budget_texts():
    for tool in _published_tools():
        yield tool.name, "description", tool.description or ""
        props = (tool.inputSchema or {}).get("properties", {})
        budget = props.get("token_budget")
        if budget:
            yield tool.name, "token_budget", budget.get("description", "")


def test_the_scan_sees_budget_parameters():
    """Non-vacuity: the scan must reach the tools this rule was written for."""
    with_budget = {name for name, where, _ in _budget_texts() if where == "token_budget"}
    for name in (
        "get_ranked_context", "get_repo_map", "find_similar_symbols",
        "find_implementations", "get_group_contracts", "assemble_task_context",
        "get_context_bundle",
    ):
        assert name in with_budget, name


def test_the_pattern_matches_the_old_wording():
    """Non-vacuity: every retired spelling is still caught by the pattern."""
    for old in (
        "Hard cap on returned tokens (default 4000).",
        "Hard cap on response payload (default 4000).",
        "Hard cap on the response's payload (default 4000).",
        "End-to-end hard cap on returned tokens (default 8000).",
        " Bounded by token_budget; see intent_detected.",
        "returns one source-attributed capsule under token_budget.",
        "Set token_budget to cap response size; use budget_strategy",
    ):
        assert _OVERCLAIM.search(old), old


def test_no_budget_description_claims_to_cap_the_reply():
    hits = [
        f"{name} ({where}): {text}"
        for name, where, text in _budget_texts()
        if _OVERCLAIM.search(text)
    ]
    assert not hits, "a budget described as a cap on the reply:\n" + "\n".join(hits)


def test_get_untested_symbols_does_not_call_its_fallback_a_word_match():
    (desc,) = [t.description for t in _published_tools() if t.name == "get_untested_symbols"]
    assert "word-boundary" not in desc
    assert "skips imports" in desc
