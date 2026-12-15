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
    assert "anchor" not in out["stages_cut"]


def test_no_entry_takes_the_total_past_the_budget(tmp_path):
    repo, store = _repo(tmp_path)
    out = _call(repo, store, 1)
    assert out["total_tokens"] <= 1
    assert out["entries"] == []
    assert out["entries_truncated"] is True
    assert "anchor" in out["stages_cut"]
    assert "anchor" not in out["stages_run"]
    # A stage the budget cut before it added anything is not in stages_run.
    for stage in out["stages_cut"]:
        assert stage not in out["stages_run"] or any(e["stage"] == stage for e in out["entries"]), stage


def test_a_stage_that_lost_some_entries_is_in_both_lists(tmp_path):
    """Review: with two anchors and room for one, the anchor stage ran and was cut."""
    repo, store = _repo(tmp_path)

    def call(budget):
        out = assemble_task_context(repo=repo, task=TASK, intent="debug", symbols=["parse", "load"],
                                    token_budget=budget, storage_path=store)
        assert "error" not in out, out
        return out

    full = call(8000)
    anchors = [e["tokens"] for e in full["entries"] if e["stage"] == "anchor"]
    assert len(anchors) == 2, full["entries"]
    out = call(anchors[0])
    assert [e["stage"] for e in out["entries"]] == ["anchor"]
    assert "anchor" in out["stages_run"]
    assert "anchor" in out["stages_cut"]
    assert out["entries_truncated"] is True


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


def test_the_implementations_stage_counts_every_implementation(tmp_path):
    """Review: the stage asks for a page of 8 and published its length as `count`."""
    files = dict(_IMPL_REPO)
    files.update({
        f"impl_{i}.py": f"from base import Base\n\n\nclass Impl{i}(Base):\n    def run(self):\n        return {i}\n"
        for i in range(6, 11)
    })
    for rel, text in files.items():
        (tmp_path / rel).write_text(text, encoding="utf-8")
    store = str(tmp_path / ".index")
    res = index_folder(str(tmp_path), use_ai_summaries=False, storage_path=store)
    out = assemble_task_context(repo=res["repo"], task="refactor Base", intent="refactor", symbols=["Base"],
                                token_budget=8000, storage_path=store)
    entry = next(e for e in out["entries"] if e["stage"] == "implementations")
    assert entry["count"] == 11, entry


def test_a_cluster_find_similar_symbols_left_out_for_the_budget_is_a_cut(tmp_path, monkeypatch):
    """Review: the similar stages hand find_similar_symbols part of the budget,
    and the clusters it left out for that budget never reached the reply."""
    from jcodemunch_mcp.tools import find_similar_symbols as fss

    repo, store = _repo(tmp_path)
    # The key read below is the real producer's, not one the stub invents.
    real = fss.find_similar_symbols(repo, storage_path=store)
    assert "clusters_omitted_by_token_budget" in real["output_limits"], real

    def stub(*args, omitted, **kwargs):
        return {
            "clusters": [{"verdict": "dup", "size": 2, "canonical": {"symbol_id": "x"}, "avg_similarity": 0.9}],
            "output_limits": {"clusters_omitted_by_token_budget": omitted},
        }

    for omitted, cut in ((2, True), (0, False)):
        monkeypatch.setattr(fss, "find_similar_symbols", lambda *a, _o=omitted, **k: stub(*a, omitted=_o, **k))
        out = assemble_task_context(repo=repo, task="refactor parse", intent="refactor", symbols=["parse"],
                                    include=["similar"], token_budget=8000, storage_path=store)
        assert any(e["stage"] == "similar" for e in out["entries"]), out["entries"]
        assert ("similar" in out["stages_cut"]) is cut, out
        assert out["entries_truncated"] is cut, out
