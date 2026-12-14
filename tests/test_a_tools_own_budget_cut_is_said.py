"""assemble_task_context says what its own token_budget cut.

`_add_entry` returned False once the budget was spent and no caller read it,
so a stage's entries were dropped with nothing in the reply saying so, and
`stages_run` still listed the stage, so a cut reply claimed callers and
callees had run. The first entry was also admitted over the budget
(`and entries`). Measured on v1 main's own source: a debugging task kept 4
entries at token_budget 8000, 2 at 600 and 1 at 300, and listed all five
stages as run each time.

Now `entries_truncated` and `stages_cut` say which stages the budget cut,
a stage the budget cut before it added anything is not in `stages_run`, and
no entry, the first included, takes the reply's total past the budget.
"""

from __future__ import annotations

from pathlib import Path

from jcodemunch_mcp.tools.assemble_task_context import assemble_task_context
from jcodemunch_mcp.tools.index_folder import index_folder

_REPO = {
    "core.py": (
        "def load(path):\n"
        "    return open(path).read()\n\n\n"
        "def parse(path):\n"
        "    return load(path).split()\n"
    ),
    "a.py": "from core import parse\n\n\ndef run_a(p):\n    return parse(p)\n",
    "b.py": "from core import parse\n\n\ndef run_b(p):\n    return parse(p) + parse(p)\n",
    "c.py": "from core import parse\n\n\ndef run_c(p):\n    return len(parse(p))\n",
}

TASK = "debug why parse fails on a large file"


def _repo(tmp_path: Path) -> tuple[str, str]:
    for rel, text in _REPO.items():
        p = tmp_path / rel
        p.write_text(text, encoding="utf-8")
    store = str(tmp_path / ".index")
    res = index_folder(str(tmp_path), use_ai_summaries=False, storage_path=store)
    assert res["success"] is True, res
    return res["repo"], store


def _call(repo: str, store: str, budget: int) -> dict:
    out = assemble_task_context(repo=repo, task=TASK, intent="debug", token_budget=budget, storage_path=store)
    assert "error" not in out, out
    return out


def test_a_reply_the_budget_did_not_cut_says_so(tmp_path):
    repo, store = _repo(tmp_path)
    out = _call(repo, store, 8000)
    assert out["entries_truncated"] is False
    assert out["stages_cut"] == []
    assert {e["stage"] for e in out["entries"]} >= {"anchor", "callers"}


def test_a_cut_names_the_stage_and_drops_it_from_stages_run(tmp_path):
    repo, store = _repo(tmp_path)
    full = _call(repo, store, 8000)
    anchor_tokens = next(e["tokens"] for e in full["entries"] if e["stage"] == "anchor")
    out = _call(repo, store, anchor_tokens)

    assert [e["stage"] for e in out["entries"]] == ["anchor"]
    assert out["entries_truncated"] is True
    assert "callers" in out["stages_cut"]
    assert "callers" not in out["stages_run"]
    assert "anchor" in out["stages_run"]
    assert not set(out["stages_cut"]) & set(out["stages_run"])


def test_no_entry_takes_the_total_past_the_budget(tmp_path):
    repo, store = _repo(tmp_path)
    out = _call(repo, store, 1)
    assert out["total_tokens"] <= 1
    assert out["entries"] == []
    assert out["entries_truncated"] is True
    assert "anchor" in out["stages_cut"]
    assert "anchor" not in out["stages_run"]
    # A stage that ran and found nothing to add (no runtime traces here)
    # still ran; only the stages the budget cut leave `stages_run`.
    assert not set(out["stages_cut"]) & set(out["stages_run"])


# --- find_implementations: the same silent cut ------------------------------
#
# Its token_budget (and max_results) dropped implementations past the cut,
# and `relationship_counts` counts only what is returned, so nothing in the
# reply showed one. Measured on v1 main's own source: ContextProvider's 10
# implementations at token_budget 300 returned 6 with no flag.

_IMPL_REPO = {
    "base.py": "class Base:\n    def run(self):\n        raise NotImplementedError\n",
    **{
        f"impl_{i}.py": f"from base import Base\n\n\nclass Impl{i}(Base):\n    def run(self):\n        return {i}\n"
        for i in range(6)
    },
}


def _impl_repo(tmp_path: Path) -> tuple[str, str]:
    for rel, text in _IMPL_REPO.items():
        (tmp_path / rel).write_text(text, encoding="utf-8")
    store = str(tmp_path / ".index")
    res = index_folder(str(tmp_path), use_ai_summaries=False, storage_path=store)
    assert res["success"] is True, res
    return res["repo"], store


def test_find_implementations_says_when_its_own_limit_cut_the_list(tmp_path):
    from jcodemunch_mcp.tools.find_implementations import find_implementations

    repo, store = _impl_repo(tmp_path)
    whole = find_implementations(repo, "Base", storage_path=store)
    assert "error" not in whole, whole
    n = whole["implementations_returned"]
    assert n >= 6, whole
    assert whole["implementations_total"] == n
    assert whole["implementations_truncated"] is False

    by_budget = find_implementations(repo, "Base", token_budget=100, storage_path=store)
    assert by_budget["implementations_returned"] < n
    assert by_budget["implementations_total"] == n
    assert by_budget["implementations_truncated"] is True

    by_count = find_implementations(repo, "Base", max_results=2, storage_path=store)
    assert by_count["implementations_returned"] == 2
    assert by_count["implementations_total"] == n
    assert by_count["implementations_truncated"] is True
