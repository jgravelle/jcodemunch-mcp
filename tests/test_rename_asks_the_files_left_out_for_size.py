"""A file too large to index can still use a renamed name, so a rename asks it.

The index holds no symbols, imports or text of a file over `max_file_size`, and
1.108.567 answered `safe: true` with the only caller in one. The file is on the
disk: it is searched for the old and the new name. Not found, the answer stays;
found, or not readable, it is undecided and the file is named.
"""

import asyncio
import importlib

import httpx
import pytest

from jcodemunch_mcp import config
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.tools import _left_out
from jcodemunch_mcp.tools.check_rename_safe import check_rename_safe
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.plan_refactoring import plan_refactoring

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

FILES = {"m.py": "def helper(x):\n    return x\n", "small.py": "y = 1\n"}
FOUND, UNREAD = "name_in_left_out_file", "left_out_files_not_searched"


@pytest.fixture
def project(tmp_path, monkeypatch):
    """``index(big)`` indexes FILES beside ``{path: bytes}`` over the limit; ``ask(...)`` asks all three."""
    monkeypatch.setitem(config._GLOBAL_CONFIG, "max_file_size", 2000)
    root, store = tmp_path / "p", str(tmp_path / "s")

    class Project:
        path = root

        def index(self, big, pad="# filler\n"):
            for name, body in {**FILES, **big}.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                body = body if isinstance(body, bytes) else body.encode()
                if name in big:
                    body += (pad if isinstance(pad, bytes) else pad.encode()) * (2100 // len(pad) + 1)
                (root / name).write_bytes(body)
            done = index_folder(str(root), use_ai_summaries=False, storage_path=store)
            assert done["success"], done
            self.repo = done["repo"]
            held = IndexStore(store).load_index(*self.repo.split("/", 1))
            assert not set(big) & set(held.source_files), "the file was meant to be left out"
            return self

        def ask(self, new="compute", symbol="helper"):
            check = check_rename_safe(self.repo, symbol, new, storage_path=store)
            plan = plan_refactoring(self.repo, symbol, "rename", new_name=new, storage_path=store)
            assert plan["collision_check"]["safe"] is check["safe"], (check, plan)
            return check, plan

        def signature(self):
            return plan_refactoring(
                self.repo, "helper", "signature", new_signature="helper(x, y)", storage_path=store
            )

    return Project()


@pytest.mark.parametrize("body, name", [
    ("from m import helper\n\nhelper(1)\n", "helper"),
    ("from m import *\n\ncompute = 7\n", "compute"),
    ("# é\nfrom m import helper\n".encode("latin-1"), "helper"),
    ("import m\nm.helper(1)\n".encode("utf-16"), "helper"),
], ids=["the old name", "the new name", "not utf-8", "utf-16"])
def test_a_name_in_a_left_out_file_is_undecided_and_the_file_is_named(project, body, name):
    utf16 = isinstance(body, bytes) and body[:1] in (b"\xff", b"\xfe")
    check, plan = project.index({"big.py": body}, "# filler\n".encode("utf-16-le") if utf16 else "# filler\n").ask()
    why = check["unresolvable"]
    assert check["safe"] is None and why["reason"] == FOUND
    assert [(f["file"], f["name"]) for f in why["files"]] == [("big.py", name)]
    assert "big.py" in why["note"] and "max_file_size" in why["note"]
    assert plan["collision_check"]["unresolvable"] == why
    assert why in plan["warnings"] and plan["summary"]["warnings"] == len(plan["warnings"])
    # The edits are short only where the old name is written.
    assert ("affected_files_unresolvable" in plan) is (name == "helper")


@pytest.mark.parametrize("body", ["x = 1\n", "helpers = my_helper = 1\n"], ids=["neither", "only inside other names"])
def test_a_left_out_file_without_the_name_changes_nothing(project, body):
    check, plan = project.index({"big.py": body}).ask()
    assert check["safe"] is True and "unresolvable" not in check
    assert not plan["warnings"] and "affected_files_unresolvable" not in plan


def test_a_data_file_is_not_asked_whatever_its_size(project):
    """One that fits in the index is no use of a name either."""
    check, _ = project.index({"lock.json": '{"helper": 1}\n'}, " \n").ask()
    assert check["safe"] is True


@pytest.mark.usefixtures("the_disk_confirms")
def test_a_collision_stands_and_the_plan_names_the_file_all_the_same(project):
    project.index({"big.py": "from m import helper\n"})
    (project.path / "m.py").write_text(FILES["m.py"] + "\n\ndef compute():\n    pass\n", encoding="utf-8")
    check, plan = project.ask()
    assert check["safe"] is False and "unresolvable" not in check
    assert [w["files"][0]["file"] for w in plan["warnings"] if w["reason"] == FOUND] == ["big.py"]
    assert plan["affected_files_unresolvable"]["reason"] == FOUND


def test_a_changed_signature_names_the_file_with_a_call(project):
    got = project.index({"big.py": "from m import helper\n\nhelper(1)\n"}).signature()
    assert got["affected_files_unresolvable"]["reason"] == FOUND
    assert [f["file"] for f in got["affected_files_unresolvable"]["files"]] == ["big.py"]


def test_a_changed_signature_is_not_asked_about_another_name(project):
    got = project.index({"big.py": "compute = 1\n"}).signature()
    assert "affected_files_unresolvable" not in got


def test_a_file_that_cannot_be_read_is_undecided(project, monkeypatch):
    project.index({"big.py": "x = 1\n"})
    monkeypatch.setattr(_left_out, "_bytes_of", lambda path, room: None)
    check, plan = project.ask()
    assert check["safe"] is None and check["unresolvable"]["reason"] == UNREAD
    assert check["unresolvable"]["not_read"] == ["big.py"]
    assert plan["affected_files_unresolvable"]["not_read"] == ["big.py"]


def test_a_file_too_long_to_search_is_undecided(project, monkeypatch):
    monkeypatch.setattr(_left_out, "SEARCH_MAX_BYTES", 2050)
    check, _ = project.index({"big.py": "x = 1\n"}).ask()
    assert check["safe"] is None and check["unresolvable"]["not_read"] == ["big.py"]


def _index(root, **coverage):
    class Index:
        source_root = str(root)

    Index.coverage = coverage
    return Index()


def _listed(*names, total=None):
    return {
        "withheld": {"too_large": total or len(names)}, "withheld_files_total": total or len(names),
        "withheld_files": {n: {"size": 1, "limit": 1} for n in names},
    }


def test_files_the_record_does_not_name_are_undecided(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    why = _left_out.named_in_left_out_files(_index(tmp_path, **_listed("a.py", total=5)), ["helper"])
    assert why["reason"] == UNREAD and why["not_named"] == 4 and "index_folder" in why["note"]
    # An index from before the names were kept holds the count alone.
    why = _left_out.named_in_left_out_files(_index(tmp_path, withheld={"too_large": 2}), ["helper"])
    assert why["reason"] == UNREAD and why["not_named"] == 2


def test_an_accented_name_in_another_encoding_is_not_read_as_absent(tmp_path):
    (tmp_path / "a.py").write_bytes("prix_réduit = 1\n".encode("latin-1"))
    index = _index(tmp_path, **_listed("a.py"))
    assert _left_out.named_in_left_out_files(index, ["réduit"])["not_read"] == ["a.py"]
    assert _left_out.named_in_left_out_files(index, ["helper"]) is None
    (tmp_path / "a.py").write_text("réduit = 1\n", encoding="utf-8")
    assert _left_out.named_in_left_out_files(index, ["réduit"])["files"][0]["line"] == 1


def test_a_left_out_file_that_is_gone_uses_nothing(tmp_path):
    assert _left_out.named_in_left_out_files(_index(tmp_path, **_listed("gone.py")), ["helper"]) is None


@pytest.mark.parametrize("name", ["../secret.py", "C:/secret.py", "//host/share/secret.py", "/secret.py"])
def test_a_recorded_path_outside_the_project_is_not_opened(tmp_path, monkeypatch, name):
    opened = []
    monkeypatch.setattr(_left_out, "_bytes_of", lambda path, room: opened.append(str(path)) or b"helper")
    why = _left_out.named_in_left_out_files(_index(tmp_path, **_listed(name)), ["helper"])
    assert all(p.startswith(str(tmp_path.resolve())) for p in opened)
    assert opened or why["not_read"] == [name]


def test_a_file_that_is_a_folder_now_cannot_be_read_and_is_undecided(tmp_path):
    (tmp_path / "a.py").mkdir()
    why = _left_out.named_in_left_out_files(_index(tmp_path, **_listed("a.py")), ["helper"])
    assert why["reason"] == UNREAD and why["not_read"] == ["a.py"]


@pytest.mark.parametrize("body", [b"helperX " * 12 + b"1234", b"\0" * 100], ids=["text", "zeros"])
def test_the_files_of_one_call_share_one_limit(tmp_path, monkeypatch, body):
    monkeypatch.setattr(_left_out, "SEARCH_MAX_BYTES", 250)
    for n in "abc":
        (tmp_path / f"{n}.py").write_bytes(body)
    why = _left_out.named_in_left_out_files(_index(tmp_path, **_listed("a.py", "b.py", "c.py")), ["helper"])
    assert why["reason"] == UNREAD and why["not_read"] == ["c.py"]


def test_a_project_folder_that_is_gone_is_not_a_project_of_deleted_files(tmp_path):
    why = _left_out.named_in_left_out_files(_index(tmp_path / "moved", **_listed("a.py")), ["helper"])
    assert why["reason"] == UNREAD and why["not_read"] == ["a.py"]


def test_a_file_the_index_could_not_read_is_asked_and_counted(tmp_path):
    (tmp_path / "a.py").write_text("helper()\n")
    why = _left_out.named_in_left_out_files(_index(tmp_path, unreadable_files=["a.py"]), ["helper"])
    assert why["reason"] == FOUND and why["files"][0]["file"] == "a.py"
    counted = _index(tmp_path, withheld={"unreadable": 3}, unreadable_files=["a.py"])
    assert _left_out.named_in_left_out_files(counted, ["other"])["not_named"] == 2


@pytest.mark.parametrize("name, body", [(".btn", "x = 'btn'\n"), ("add/2", "add(1, 2)\n")])
def test_a_name_is_searched_as_a_use_writes_it(tmp_path, name, body):
    (tmp_path / "a.py").write_text(body)
    assert _left_out.named_in_left_out_files(_index(tmp_path, **_listed("a.py")), [name])["reason"] == FOUND


@pytest.mark.parametrize("coverage", [
    {"withheld": ["too_large"]}, {"withheld": {"too_large": "many"}}, {"withheld_files": ["a.py"]},
    {"unreadable_files": 5}, {"unreadable_files": [None]}, {"withheld_files_total": float("inf")},
], ids=str)
def test_a_record_that_makes_no_sense_is_undecided_and_not_an_error(tmp_path, coverage):
    why = _left_out.named_in_left_out_files(_index(tmp_path, **coverage), ["helper"])
    assert why["reason"] == UNREAD and "index_folder" in why["note"]


def test_the_lists_are_cut_and_the_totals_are_not(tmp_path):
    names = [f"f{i:03}.py" for i in range(60)]
    for n in names:
        (tmp_path / n).write_text("helper()\n")
    why = _left_out.named_in_left_out_files(_index(tmp_path, **_listed(*names)), ["helper"])
    assert len(why["files"]) == 20 and why["files_total"] == 60 and why["files"][0]["line"] == 1


def test_a_github_index_cannot_ask_and_says_to_clone(tmp_path, monkeypatch):
    monkeypatch.setitem(config._GLOBAL_CONFIG, "max_file_size", 2000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    module, store = importlib.import_module("jcodemunch_mcp.tools.index_repo"), str(tmp_path / "s")
    files = {**FILES, "big.py": "x = 1\n" * 900}

    def answer(request):
        path = request.url.path
        if "/git/trees/" in path:
            tree = [{"path": p, "type": "blob", "size": len(c), "sha": f"{len(c):040}"} for p, c in files.items()]
            return httpx.Response(200, json={"sha": "a" * 40, "tree": tree, "truncated": False})
        body = files.get(path.split("/contents/", 1)[-1])
        return httpx.Response(404) if body is None else httpx.Response(200, text=body)

    real = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    done = asyncio.run(module.index_repo("o/r", use_ai_summaries=False, storage_path=store))
    assert done["success"], done
    check = check_rename_safe("o/r", "helper", "compute", storage_path=store)
    plan = plan_refactoring("o/r", "helper", "rename", new_name="compute", storage_path=store)
    for why in (check["unresolvable"], plan["collision_check"]["unresolvable"]):
        assert why["reason"] == UNREAD and why["not_named"] == 1 and "Clone" in why["note"]
    assert check["safe"] is None
