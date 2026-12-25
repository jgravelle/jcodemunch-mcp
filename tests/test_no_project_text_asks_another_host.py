"""No text of a project makes the server ask for a file on another computer.

On Windows a folder joined with `//host/share/x` is that share, and a stat, a
listing or resolving it goes to the host, with the user's login offered to it.
A clone's own files name such paths freely: `package.json`, `tsconfig.json`,
`dbt_project.yml`, `rush.json`, a Django `include`. So can a file name in a
GitHub tree, and a row of an index somebody else made.

Every question to the file system is recorded and one for a share is refused, so
no test here reaches a network. Elsewhere `//host/x` is a local path: the calls
run and nothing is asserted about them.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import json
import ntpath
import os
import sqlite3
import subprocess
import sys

import pytest

from jcodemunch_mcp import path_names, server
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.storage.sqlite_store import _cache_clear
from jcodemunch_mcp.tools.index_folder import index_folder

HOST = "files.example.invalid"
WINDOWS = sys.platform == "win32"


def _slash(what):
    return f"//{HOST}/{what}/x"


def _back(what):
    return f"\\\\{HOST}\\{what}\\x"


FORMS = {"slash": _slash, "back": _back}


@pytest.fixture
def asked(monkeypatch):
    """The questions asked of another host. Each is refused, as a missing file."""
    found = []

    def spy(owner, name):
        real = getattr(owner, name)

        def call(path, *args, **kwargs):
            text = os.fspath(path) if isinstance(path, (str, os.PathLike)) else ""
            text = str(text).replace("\\", "/")
            if WINDOWS and text.startswith(("//", "/??/")) and text[5:6] != ":":
                found.append(f"{name} {text}")
                raise FileNotFoundError(2, "refused", str(path))
            return real(path, *args, **kwargs)

        monkeypatch.setattr(owner, name, call)

    for name in ("stat", "lstat", "open", "listdir", "scandir", "readlink", "mkdir"):
        spy(os, name)
    for name in ("isfile", "isdir", "exists", "islink", "lexists"):
        spy(os.path, name)
    for owner in (builtins, io):
        spy(owner, "open")
    if WINDOWS:
        spy(ntpath, "_getfinalpathname")
        spy(ntpath, "_nt_readlink")
    popen = subprocess.Popen.__init__

    def start(self, args, *rest, **kwargs):
        where = str(kwargs.get("cwd") or "").replace("\\", "/")
        if WINDOWS and where.startswith("//"):
            found.append(f"process in {where}")
            raise FileNotFoundError(2, "refused", where)
        return popen(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", start)
    return found


def _call(tool, **arguments):
    reply = asyncio.run(server.call_tool(tool, {"format": "json", **arguments}))
    return "\n".join(part.text for part in getattr(reply, "content", reply))


def _project(form):
    """name -> text. Each file names a path on another host, for one reader."""
    path, text = FORMS[form], json.dumps
    return {
        "package.json": text(
            {
                "name": "a",
                "main": path("main"),
                "module": path("module"),
                "bin": {"x": path("bin")},
                "exports": {".": {"import": path("exports")}},
                "workspaces": [path("ws") + "/*", path("ws2"), path("ws3") + "/**"],
                "scripts": {"s": "node " + path("script")},
                "dependencies": {"express": "1", "nuxt": "1"},
            }
        ),
        "tsconfig.json": text(
            {
                "extends": path("ts"),
                "references": [{"path": path("ts-ref")}],
                "compilerOptions": {"paths": {"@/*": [path("ts-paths") + "/*"]}},
            }
        ),
        "sub/tsconfig.json": text({"extends": [path("ts-sub"), path("ts-sub2")]}),
        "pnpm-workspace.yaml": f"packages:\n  - '{path('pnpm')}/*'\n",
        "lerna.json": text({"packages": [path("lerna") + "/*"]}),
        "rush.json": text(
            {"projects": [{"packageName": "r", "projectFolder": path("rush")}]}
        ),
        "go.work": f"go 1.21\nuse {path('go')}\nuse (\n\t{path('go2')}\n)\n",
        "Cargo.toml": f"[workspace]\nmembers = ['{path('cargo')}', '{path('c2')}/*']\n",
        "dbt_project.yml": f"name: d\nmodel-paths: ['{path('dbt')}']\n"
        f"docs-paths: ['{path('docs')}']\n",
        "nuxt.config.ts": f"export default {{ srcDir: '{path('nuxt')}' }}\n",
        "manage.py": "import django\n",
        "requirements.txt": "django\n",
        "urls.py": "from django.urls import path, include\n"
        f'urlpatterns = [path("x", include("{path("dj")}"))]\n',
        "app.js": 'const express = require("express");\nconst app = express();\n'
        f"const r = require({text(path('js'))});\napp.use('/x', r);\n"
        "app.get('/y', (q, s) => s.end());\n",
        "a.ts": f"import x from {text(path('ts-import'))};\nexport const f = () => x;\n",
        "c.c": f'#include "{path("inc")}"\nint f(void) {{ return 1; }}\n',
        "m.rkt": f'#lang racket\n(require (file "{path("rkt")}"))\n',
        "p.aspx": f'<%@ Page Language="C#" CodeFile="{path("aspx")}" %>\n',
        ".gitignore": path("ignored") + "\n",
        ".gitmodules": f'[submodule "x"]\n\tpath = {path("sub")}\n',
        "CLAUDE.md": f"See `{path('md')}/a.py`, {path('md2')}.py and @{path('md3')}.\n",
        "vendored/.git": f"gitdir: {path('gitdir')}\n",
        "vendored/v.py": "def v():\n    return 1\n",
    }


TOOLS = {
    "list_workspaces": {},
    "audit_agent_config": {"project_path": "ROOT"},
    "suggest_corrections": {"project_path": "ROOT"},
    "get_project_intel": {},
    "get_repo_health": {},
    "find_dead_code": {},
    "get_dead_code_v2": {},
    "get_repo_outline": {},
    "get_file_tree": {},
    "get_file_outline": {"file_path": "a.ts"},
    "get_file_content": {"file_path": "a.ts"},
    "search_text": {"query": "files"},
    "search_symbols": {"query": "f"},
    "search_ast": {"category": "all"},
    "find_importers": {"file_path": "a.ts"},
    "get_dependency_graph": {"file": "a.ts"},
    "get_ranked_context": {"query": "files"},
}


@pytest.mark.parametrize("form", FORMS)
def test_a_hostile_project_is_indexed_and_read_without_a_question(
    tmp_path, monkeypatch, asked, form
):
    root = tmp_path / "project"
    for name, text in _project(form).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("JCODEMUNCH_TOOL_SURFACE", "full")
    done = json.loads(_call("index_folder", path=str(root), use_ai_summaries=False))
    assert done["success"] and not asked, asked
    # The rest of the project is still there.
    assert {"a.ts", "app.js", "urls.py"} <= set(
        IndexStore().load_index(*done["repo"].split("/", 1)).source_files
    )
    for tool, arguments in TOOLS.items():
        arguments = {
            key: str(root) if value == "ROOT" else value
            for key, value in arguments.items()
        }
        reply = _call(tool, repo=done["repo"], **arguments)
        assert "Internal error" not in reply, (tool, reply[:300])
        assert not asked, (tool, asked)
    (root / "package.json").write_text("{}")  # a second run takes another route
    _call("index_folder", path=str(root), use_ai_summaries=False)
    _call("resolve_repo", path=str(root / "vendored"))
    assert not asked, asked


@pytest.mark.parametrize("table", ["files", "symbols"])
@pytest.mark.parametrize("form", FORMS)
def test_an_index_that_holds_such_a_path_is_not_served(
    tmp_path, monkeypatch, asked, form, table
):
    """An older `index_repo` left the row, or somebody else made the index."""
    root = tmp_path / "project"
    root.mkdir()
    for name in ("a.py", "b.py"):
        (root / name).write_text(f"def {name[0]}one():\n    return 1\n")
    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("JCODEMUNCH_TOOL_SURFACE", "full")
    repo = index_folder(str(root), use_ai_summaries=False)["repo"]
    database = next((tmp_path / "store").glob("*.db"))
    connection = sqlite3.connect(database)
    column = {"files": "path", "symbols": "file"}[table]
    with connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            f"UPDATE {table} SET {column} = ? WHERE {column} = 'b.py'",
            (FORMS[form]("row"),),
        )
    connection.close()
    _cache_clear()
    for tool, arguments in {**TOOLS, "check_delete_safe": {"symbol": "aone"}}.items():
        if "project_path" in arguments:
            continue
        reply = _call(tool, repo=repo, **arguments)
        assert not asked, (tool, asked)
        if WINDOWS and tool != "list_workspaces":
            assert "aone" not in reply and "safe_to_delete" not in reply, (tool, reply)
    if WINDOWS:
        assert IndexStore().load_index(*repo.split("/", 1)) is None
    # Indexing the project again is the way out.
    assert index_folder(str(root), use_ai_summaries=False)["success"]
    assert not asked
    index = IndexStore().load_index(*repo.split("/", 1))
    assert index is not None and set(index.source_files) == {"a.py", "b.py"}


def test_a_path_that_leaves_is_refused_before_anything_is_written(tmp_path):
    store = IndexStore(base_path=str(tmp_path / "store"))
    name = _back("save") + ".py"
    if not WINDOWS:
        return
    with pytest.raises(ValueError):
        store.save_index(
            owner="o",
            name="r",
            source_files=["a.py", name],
            symbols=[],
            raw_files={"a.py": "A = 1\n", name: "B = 1\n"},
        )
    assert store.load_index("o", "r") is None
    assert not list((tmp_path / "store").glob("o-r*.db"))


def test_the_rule_for_a_name(monkeypatch):
    """Read on Windows as Windows reads it, whatever the separators."""
    base = r"C:\work\project" if WINDOWS else "/work/project"
    leaves = [
        "//h/s/x",
        r"\\h\s\x",
        r"\/h/s/x",
        "//h",
        "//?/UNC/h/s/x",
        r"\\?\UNC\h\s\x",
        r"\\.\pipe\x",
        "//./COM1",
    ]
    stays = ["a/b.py", "./a", "../a", "a//b", "/a/b", "NUL", "a.py. ", "a.py:s", ""]
    for name in leaves:
        assert (path_names.join_local(base, name) is None) is WINDOWS, name
        assert path_names.leaves_its_folder(name) is WINDOWS, name
    for name in stays:
        assert path_names.join_local(base, name) is not None, name
    for name in ("C:x", "c:/x", "D:x", "/a/b", r"\a"):
        assert path_names.leaves_its_folder(name) is WINDOWS, name
    for name in ("a/b.py", "a//b", "a.py:s", "..a", ""):
        assert not path_names.leaves_its_folder(name), name
    # A project that itself lies on a share reads its own files.
    assert path_names.join_local("//h/s/project", "//H/S/project/a.py") is not None
    assert path_names.join_local("//h/s/project", "a.py") is not None
    assert (path_names.join_local("//h/s/project", "//h/t/a.py") is None) is WINDOWS


@pytest.mark.parametrize("form", FORMS)
def test_git_files_that_name_another_host_are_not_followed(tmp_path, asked, form):
    """`.git` can be a file, and a downloaded archive can hold one."""
    from jcodemunch_mcp import watcher
    from jcodemunch_mcp.retrieval import freshness
    from jcodemunch_mcp.tools import resolve_repo

    path = FORMS[form]
    (tmp_path / "file").mkdir()
    (tmp_path / "file" / ".git").write_text(f"gitdir: {path('gitdir')}\n")
    for part in ("head", "shared"):
        (tmp_path / part / ".git").mkdir(parents=True)
    (tmp_path / "head" / ".git" / "HEAD").write_text(f"ref: {path('ref')}\n")
    (tmp_path / "shared" / ".git" / "HEAD").write_text("ref: refs/heads/x\n")
    (tmp_path / "shared" / ".git" / "commondir").write_text(path("common"))
    for part in ("file", "head", "shared"):
        folder = tmp_path / part
        git_dir = freshness._resolve_git_dir(folder)
        assert part != "file" or git_dir is None or not WINDOWS
        if git_dir is not None:
            freshness._head_signature(git_dir)
        resolve_repo._git_common_dir_cheap(folder)
        watcher._git_dirs(str(folder))
        watcher._git_head_signature(str(folder))
        assert not asked, (part, asked)


@pytest.mark.parametrize("form", FORMS)
def test_a_name_from_git_or_a_caller_is_not_followed(tmp_path, asked, form):
    from jcodemunch_mcp import refresh_on_read, watch_scope
    from jcodemunch_mcp.runtime import _calls_store
    from jcodemunch_mcp.tools import get_churn_rate, index_folder

    name = FORMS[form]("named") + ".py"
    kept = ["a.py"] if WINDOWS else ["a.py", name.replace("\\", "/")]
    assert refresh_on_read._paths(f"a.py\0{name}\0".encode()) == kept
    (tmp_path / "a.py").write_text("A = 1\n")
    assert "a.py" in index_folder.indexable_paths(tmp_path, ["a.py", name])
    files, warnings, *_ = index_folder.resolve_explicit_paths(
        tmp_path.resolve(), [name, "a.py"], 100
    )
    assert [file.name for file in files] == ["a.py"] and warnings
    for command in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        who = ["-c", "user.name=a", "-c", "user.email=a@example.invalid"]
        subprocess.run(["git", "-C", str(tmp_path), *who, *command], check=True)
    done = index_folder.index_folder(
        str(tmp_path), use_ai_summaries=False, storage_path=str(tmp_path / "store")
    )
    get_churn_rate.get_churn_rate(
        done["repo"], name, storage_path=str(tmp_path / "store")
    )
    database = next((tmp_path / "store").glob("*.db"))
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    with connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO symbols (id, file, name, kind, line, content_hash) "
            "VALUES ('x', ?, 'x', 'function', 1, 'h')",
            (name,),
        )
        connection.execute("INSERT INTO files (path, mtime_ns) VALUES (?, 1)", (name,))
    assert _calls_store.observed_hashes(connection, ["x"])["x"] is None
    connection.close()
    watch_scope.tree_changed_since(str(tmp_path), database, 2**62)
    assert not asked, asked
