"""A signature is text of the file as it was indexed, so only that text can say
whether a private key stands in it. A copy in another state proves nothing.
"""

import pytest

from tests import test_private_keys_are_masked_whole as whole
from jcodemunch_mcp import config
from jcodemunch_mcp.private_keys import mask_lookalikes
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.tools import embed_repo, summarize_repo
from jcodemunch_mcp.tools.index_folder import index_folder

KEY, OTHER = whole._key(41), whole._key(42)
#: Long, and no key: an ordinary answer keeps it.
DIGEST = "sha256-Zm9vYmFyQmF6MTIzNDU2Nzg5MEFCQ0RFRkdISUpLTE1OT1A"


def _source(key):
    lines = whole._block("RSA PRIVATE KEY", key)
    parts = "".join(f'P{i} = "{line}"\n' for i, line in enumerate(lines))
    return parts + f'\n\ndef load(x="{key[2]}"):\n    """Reads {key[3]}"""\n    return x\n'


CHANGES = {
    "replaced": _source(OTHER),
    "removed": "import os\n\n\ndef load():\n    return os.environ['K']\n",
    "no-begin": _source(KEY).split("\n", 1)[1],
}


@pytest.fixture
def project(tmp_path, monkeypatch):
    """``make(state)`` -> (repo, folder, content folder) with the key indexed."""
    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    monkeypatch.setitem(config._GLOBAL_CONFIG, "refresh_on_read", False)
    src = tmp_path / "src"
    src.mkdir()

    def make(state, text=_source(KEY)):
        mode = "full" if state == "copy-gone" else "metadata_only"
        monkeypatch.setitem(config._GLOBAL_CONFIG, "cache_mode", mode)
        (src / "other.py").write_text(f'DIGEST = "{DIGEST}"\n')
        if state == "old-copy":
            monkeypatch.setitem(config._GLOBAL_CONFIG, "cache_mode", "full")
            (src / "conf.py").write_text("A = 1\n")
        repo = index_folder(str(src), use_ai_summaries=False)["repo"]
        monkeypatch.setitem(config._GLOBAL_CONFIG, "cache_mode", mode)
        (src / "conf.py").write_text(text)
        assert index_folder(str(src), use_ai_summaries=False)["success"]
        content = IndexStore()._content_dir(*repo.split("/", 1))
        if state == "copy-gone":
            (content / "conf.py").unlink()
        assert (content / "conf.py").exists() is (state == "old-copy")
        return repo, src, content

    return make


def _call(tool, **arguments):
    import asyncio

    from jcodemunch_mcp import server

    out = asyncio.run(server.call_tool(tool, {"format": "json", **arguments}))
    return "\n".join(part.text for part in getattr(out, "content", out))


STATES = ["added-later", "old-copy", "copy-gone"]


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("state", STATES)
def test_no_answer_shows_a_key_the_file_no_longer_holds(project, state, change):
    repo, src, _ = project(state)
    (src / "conf.py").write_text(CHANGES[change])
    ids = [f"conf.py::P{i}#constant" for i in range(1, 9)] + ["conf.py::load#function"]
    for tool, arguments in (
        ("get_file_outline", {"file_path": "conf.py"}),
        ("search_symbols", {"query": "P2 load", "detail_level": "full"}),
        ("get_symbol_source", {"symbol_ids": ids}),
        ("get_context_bundle", {"symbol_ids": ids}),
        ("get_ranked_context", {"query": "load"}),
        ("get_repo_map", {}),
    ):
        out = _call(tool, repo=repo, **arguments)
        assert "conf.py" in out, (tool, out[:300])
        assert not whole._seen(out, KEY), (tool, out)


@pytest.mark.parametrize("change", ["same", *CHANGES])
@pytest.mark.parametrize("state", STATES)
def test_nothing_sent_to_a_service_holds_that_key(project, monkeypatch, state, change):
    """`same` too: an old stored copy hid from the summarizer a key that is
    still in the file."""
    from jcodemunch_mcp.groq.retriever import retrieve_context
    from jcodemunch_mcp.summarizer.batch_summarize import BaseSummarizer

    repo, src, _ = project(state)
    if change != "same":
        (src / "conf.py").write_text(CHANGES[change])
    sent = []
    monkeypatch.setattr(embed_repo, "_detect_provider_detailed", lambda: (("openai", "m"), "", []))
    monkeypatch.setattr(
        embed_repo, "_embed_openai", lambda texts, model: sent.extend(texts) or [[1.0, 0.5]] * len(texts)
    )
    embed_repo.embed_repo(repo)
    assert any("P2" in text for text in sent)

    def summarize(symbols, use_ai=True, repo=None, source_for=None, report=None):
        summarizer = BaseSummarizer(repo=repo)
        summarizer.source_for = source_for
        monkeypatch.setattr(summarizer, "_body_chars", lambda: 500)
        sent.append(summarizer._build_prompt([s for s in symbols if s.file == "conf.py"]))
        return symbols

    monkeypatch.setattr(summarize_repo, "summarize_symbols", summarize)
    summarize_repo.summarize_repo(repo, force=True)
    assert "constant: P2" in sent[-1]
    sent.append(retrieve_context(repo, "load P2")[0])
    assert not whole._seen("\n".join(sent), KEY), sent


@pytest.mark.parametrize("mode", ["full", "metadata_only"])
def test_a_long_value_stays_readable_while_the_indexed_text_is_known(
    tmp_path, monkeypatch, mode
):
    monkeypatch.setitem(config._GLOBAL_CONFIG, "cache_mode", mode)
    serve = whole._index_for_server(tmp_path, monkeypatch, {"a.py": f'DIGEST = "{DIGEST}"\n'})
    assert DIGEST in serve("search_symbols", query="DIGEST")
    if mode == "full":  # the index's own copy still says it is no key
        (tmp_path / "src" / "a.py").write_text("B = 1\n")
        assert DIGEST in serve("search_symbols", query="DIGEST")


@pytest.mark.parametrize(
    "text, gone",
    [
        ('P9 = "aB3dE5gH7jK9mN1pQ3=="', True),
        ("x\naB3dE5gH7jK9mN1pQ3s=\ny", True),
        (r'"line\naB3dE5gH7jK9mN1pQ3==\n"', True),
        ('call(base64Name2="x", userId12=3)', False),
        ("https://x.test/?pageToken2=&b=1", False),
        ("aB3dE5gH7jK9mN1pQ3", False),
    ],
)
def test_the_padded_last_line_of_a_key_is_known_without_its_file(text, gone):
    assert (mask_lookalikes(text)[0] != text) is gone
