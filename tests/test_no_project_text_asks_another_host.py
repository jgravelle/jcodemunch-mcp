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
import importlib
import io
import json
import ntpath
import os
import pathlib
import sqlite3
import subprocess
import sys

import pytest

from jcodemunch_mcp import key_files, path_names, server
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.storage.sqlite_store import _cache_clear
from jcodemunch_mcp.tools.index_folder import index_folder
from tests.test_index_repo_reports_lost_downloads import (  # noqa: F401
    UTIL,
    USE,
    _certifies,
    github,
)
from tests.test_safety_checks_see_live_code import SIX

HOST = "files.example.invalid"


def _patch(monkeypatch, owner, name, call):
    """Python 3.10's pathlib keeps its own copy of what it asks the system with."""
    monkeypatch.setattr(owner, name, call)
    own = getattr(pathlib, "_normal_accessor", None)
    if owner in (os, io) and hasattr(own, name):
        if (owner, name) != (os, "open"):  # there `open` is io's
            monkeypatch.setattr(own, name, call)


WINDOWS = sys.platform == "win32"


def _slash(what):
    return f"//{HOST}/{what}/x"


def _back(what):
    return f"\\\\{HOST}\\{what}\\x"


def _middle(what):
    """Only the part is a share, so a check of the whole text does not see it."""
    return f"./\\\\{HOST}\\{what}"


def _deeper(what):
    return f"src/{_middle(what)[2:]}/x"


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

        _patch(monkeypatch, owner, name, call)

    for name in ("stat", "lstat", "open", "listdir", "scandir", "readlink", "mkdir"):
        spy(os, name)
    for name in ("isfile", "isdir", "exists", "islink", "lexists"):
        spy(os.path, name)
    for owner in (builtins, io):
        spy(owner, "open")
    if WINDOWS:
        spy(ntpath, "_getfinalpathname")
        spy(ntpath, "_nt_readlink")
    # Asking the system about the login service took most of the time here.
    watch = importlib.import_module("jcodemunch_mcp.tools.get_watch_status")
    monkeypatch.setattr(watch, "service_status", lambda: {"active": False})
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


def _project(path):
    """name -> text. Each file names a path on another host, for one reader."""
    text = json.dumps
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
        "composer.json": text(
            {
                "autoload": {"psr-4": {"App\\": path("psr")}},
                "repositories": [{"type": "path", "url": path("composer")}],
            }
        ),
        "settings.gradle": f"include ':a'\nproject(':a').projectDir = file('{path('gradle')}')\n",
        "crates/c/Cargo.toml": f"[package]\nname = 'c'\n[lib]\npath = '{path('lib')}'\n",
        "crates/c/src/lib.rs": f"#[path = {text(path('mod'))}]\nmod z;\n",
        ".jcodemunch.jsonc": text(
            {"extra_ignore_patterns": [path("ignore")], "trusted_folders": [path("t")]}
        ),
        ".env.example": f"FILE={path('env')}\n",
        "Dockerfile": f"FROM x\nCOPY {path('docker')} /x\n",
        "docker-compose.yml": f"services:\n  a:\n    build: '{path('compose')}'\n"
        f"    env_file: '{path('envfile')}'\n",
        ".github/workflows/x.yml": f"jobs:\n  a:\n    uses: '{path('uses')}'\n",
        "a.ts": f"import x from {text(path('ts-import'))};\nexport const f = () => x;\n",
        "c.c": f'#include "{path("inc")}"\nint f(void) {{ return 1; }}\n',
        "m.rkt": f'#lang racket\n(require (file "{path("rkt")}"))\n',
        "p.aspx": f'<%@ Page Language="C#" CodeFile="{path("aspx")}" %>\n',
        ".gitignore": path("ignored") + "\n",
        ".gitmodules": f'[submodule "x"]\n\tpath = {path("sub")}\n',
        "CLAUDE.md": f"See `{path('md')}/a.py`, {path('md2')}.py and @{path('md3')}.\n",
        "src/s.py": "def s():\n    return 1\n",
        "vendored/v.py": "def v():\n    return 1\n",
    }


#: Not run: each needs a network, a model or another service, or changes settings.
NOT_RUN = {
    "announce_model",
    "embed_repo",
    "index_repo",
    "set_tool_tier",
    "summarize_repo",
    "test_summarizer",
}
VALUES = {
    "action": "find_dead_code",
    "category": "all",
    "file": "a.ts",
    "file_path": "a.ts",
    "file_paths": ["a.ts"],
    "files": ["a.ts"],
    "identifier": "f",
    "new_name": "g",
    "package": "express",
    "path": "ROOT",
    "project_path": "ROOT",
    "query": "files",
    "refactor_type": "rename",
    "symbol": "f",
    "symbol_id": "a.ts::f#function",
    "symbols": ["a.ts::f#function"],
    "target": "a.ts::f#function",
    "target_file": "b.ts",
    "task": "how does f work",
}
#: Tools that take one of several arguments, none of them required.
ALSO = {
    "check_references": ("identifier",),
    "find_importers": ("file_path",),
    "find_references": ("identifier",),
    "get_context_bundle": ("symbol_id",),
    "get_file_outline": ("file_path",),
    "get_symbol_source": ("symbol_id",),
    "index_dependency": ("package",),
    "search_ast": ("category",),
    "audit_agent_config": ("project_path",),
    "suggest_corrections": ("project_path",),
}


def _arguments(tool, root, repo):
    """A call of ``tool`` that a new tool gets as well."""
    known = tool.inputSchema.get("properties", {})
    out = {}
    for name in (*tool.inputSchema.get("required", ()), *ALSO.get(tool.name, ())):
        value = VALUES.get(name)
        if value is None:
            kind = known[name].get("type")
            choice = (known[name].get("enum") or ["f"])[0]
            value = {"array": [], "object": {}, "integer": 1}.get(kind, choice)
        out[name] = str(root) if value == "ROOT" else value
    return {**out, "repo": repo} if "repo" in known else out


def _tools():
    return [tool for tool in server._raw_catalog_tools() if tool.name not in NOT_RUN]


@pytest.mark.parametrize("path", [_slash, _back, _middle, _deeper])
def test_a_hostile_project_is_indexed_and_read_without_a_question(
    tmp_path, monkeypatch, asked, path
):
    root = tmp_path / "project"
    for name, text in _project(path).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("JCODEMUNCH_TOOL_SURFACE", "full")
    done = json.loads(_call("index_folder", path=str(root), use_ai_summaries=False))
    assert done["success"] and not asked, asked
    trace = tmp_path / "trace.jsonl"
    span = {"name": "f", "attributes": {"code.filepath": path("trace")}}
    trace.write_text(json.dumps(span) + "\n")
    # The rest of the project is still there.
    assert {"a.ts", "app.js", "urls.py"} <= set(
        IndexStore().load_index(*done["repo"].split("/", 1)).source_files
    )
    for tool in _tools():
        if tool.name == "invalidate_cache":
            continue  # it deletes the index
        arguments = _arguments(tool, root, done["repo"])
        if tool.name == "import_runtime_signal":
            arguments["path"] = str(trace)
        reply = _call(tool.name, **arguments)
        assert "Internal error" not in reply, (tool.name, reply[:300])
        assert not asked, (tool.name, asked)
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
    for tool in _tools():
        if tool.name in ("invalidate_cache", "index_folder", "index_file"):
            continue
        reply = _call(tool.name, **_arguments(tool, root, repo))
        assert not asked, (tool.name, asked)
        if WINDOWS:
            assert "aone" not in reply, (tool.name, reply)
    if WINDOWS:
        safe = _call("check_delete_safe", repo=repo, symbol="aone")
        assert "safe_to_delete" not in safe and not asked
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
        "///h/s",
        r"\\h\\s\x",
        "//",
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


@pytest.mark.parametrize("start", ["\\\\?\\UNC", "//?/UNC", "//./unc"])
def test_a_project_opened_by_a_device_path_stays_on_its_share(asked, start):
    """Python 3.10 calls `\\\\?\\UNC` the drive of every share written so."""
    base = f"{start}/{HOST}/s/project"
    own = [
        "a.py",
        "sub/a.py",
        f"{start}/{HOST}/s/other/a.py",
        f"{start}/{HOST.upper()}/S/a",
    ]
    for name in own:
        assert path_names.join_local(base, name) is not None, name
    for name in [
        f"{start}/other.invalid/s/project/a.py",
        f"{start}/{HOST}/t/a.py",
        f"{start}/{HOST}",
        "//other.invalid/s/a.py",
        "../../../other.invalid/s/a.py",
        # The host is asked first, whatever `..` makes of the rest.
        f"{start}/other.invalid/s/../../{HOST}/s/project/a.py",
        f"../../../other.invalid/s/../../{HOST}/s/project/a.py",
        f"{start}/{HOST}/s/../../other.invalid/s/a.py",
        "//?/GLOBALROOT/Device/Mup/other.invalid/s",
    ]:
        assert (path_names.join_local(base, name) is None) is WINDOWS, name
        if WINDOWS and not name.startswith(".."):
            with pytest.raises(ValueError):
                key_files._behind_a_link(base, name.replace("/", "\\"))
    assert not asked, asked


@pytest.mark.parametrize("start", ["\\\\?\\C:", "//?/C:"])
def test_a_project_opened_by_a_device_drive_stays_on_its_drive(start):
    base = f"{start}/w/project"
    for name in ("a.py", "../a.py", "../../a.py", f"{start}/w/a.py"):
        assert path_names.join_local(base, name) is not None, name
    for name in (
        r"\\?\UNC\other.invalid\s\..\..\..\C:\w\project\a.py",
        r"\\?\UNC\other.invalid\..\..\C:\a.py",
        "//?/UNC/other.invalid/s/../../../C:/a.py",
        r"..\..\..\UNC\other.invalid\s\a.py",
        r"..\..\..\UNC\other.invalid\s\..\..\..\C:\a.py",
        "//other.invalid/s/a.py",
        r"\\?\D:\a.py",
    ):
        assert (path_names.join_local(base, name) is None) is WINDOWS, name


def test_a_share_in_the_middle_of_an_index_row_is_not_opened(asked, tmp_path):
    from jcodemunch_mcp.parser.imports import build_racket_collection_map

    rows = [f"a/\\\\{HOST}\\s/info.rkt", "lib/info.rkt"]
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "info.rkt").write_text('#lang info\n(define collection "c")\n')
    assert build_racket_collection_map(str(tmp_path), rows) == {"c": ["lib"]}
    assert not asked, asked


@pytest.mark.parametrize("folder", ["\\", "/\\/", "./\\\\"])
def test_a_nuxt_folder_of_separators_is_the_project(tmp_path, asked, folder):
    from jcodemunch_mcp.parser.context.nuxt import NuxtContextProvider

    (tmp_path / "nuxt.config.ts").write_text(f"export default {{ srcDir: '{folder}' }}")
    (tmp_path / "pages").mkdir()
    (tmp_path / "pages" / "one.vue").write_text("<template/>")
    provider = NuxtContextProvider()
    provider.load(tmp_path)
    assert not asked, asked
    assert not WINDOWS or "pages/one.vue" in provider._file_contexts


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


def test_a_project_on_a_share_is_indexed_and_read(tmp_path, monkeypatch):
    """Whoever indexes a network share keeps all of it, and reads no other share.

    The share is a folder here: every question for it is answered from there."""
    if not WINDOWS:
        return
    share, real_root = "\\\\files.example.invalid\\work", tmp_path / "share"
    elsewhere = []

    def here(path):
        text = os.fspath(path) if isinstance(path, (str, os.PathLike)) else path
        if not isinstance(text, str):
            return path
        plain = text.replace("/", "\\")
        if plain.lower().startswith(share):
            return str(real_root) + plain[len(share) :]
        if plain.startswith("\\\\") and plain[5:6] != ":":
            elsewhere.append(text)
            raise FileNotFoundError(2, "refused", text)
        return path

    def back(text):
        return (
            share + text[len(str(real_root)) :]
            if text.startswith(str(real_root))
            else text
        )

    def answer(owner, name):
        real = getattr(owner, name)
        _patch(
            monkeypatch,
            owner,
            name,
            lambda path=".", *a, **k: real(here(path), *a, **k),
        )

    real_scandir = os.scandir

    class Entry:
        def __init__(self, entry):
            self._entry, self.name, self.path = entry, entry.name, back(entry.path)

        def __fspath__(self):
            return self.path

        def __getattr__(self, name):
            return getattr(self._entry, name)

    class Listing:
        def __init__(self, path="."):
            self._listing = real_scandir(here(path))

        def __iter__(self):
            return self

        def __next__(self):
            return Entry(next(self._listing))

        def __enter__(self):
            return self

        def __exit__(self, *rest):
            self._listing.close()

        def close(self):
            self._listing.close()

    for name in ("stat", "lstat", "open", "listdir", "readlink", "access"):
        answer(os, name)
    for name in ("isfile", "isdir", "exists", "islink", "lexists", "isjunction"):
        if hasattr(os.path, name):
            answer(os.path, name)
    for owner in (builtins, io):
        answer(owner, "open")
    _patch(monkeypatch, os, "scandir", Listing)
    final = ntpath._getfinalpathname
    monkeypatch.setattr(
        ntpath,
        "_getfinalpathname",
        lambda path: back(final(here(path)).removeprefix("\\\\?\\")),
    )
    popen = subprocess.Popen.__init__

    def start(self, args, *rest, **kwargs):
        if kwargs.get("cwd"):
            kwargs["cwd"] = here(kwargs["cwd"])
        if isinstance(args, list):
            args = [here(arg) for arg in args]
        return popen(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", start)

    (real_root / "p" / "web" / "src").mkdir(parents=True)
    for name, text in {
        "package.json": '{"name": "p", "workspaces": ["web"], "main": "web/src/a.js"}',
        "web/package.json": '{"name": "web", "main": "src/a.js"}',
        "web/tsconfig.json": '{"extends": "./base.json"}',
        "web/base.json": '{"compilerOptions": {"paths": {"@/*": ["src/*"]}}}',
        "web/src/a.js": "export function one() { return 1; }\n",
        "web/src/b.ts": 'import { one } from "@/a";\nexport const two = () => one();\n',
        "other.json": json.dumps({"module": "//files.example.invalid/other/x"}),
    }.items():
        (real_root / "p" / name).write_text(text)
    monkeypatch.setenv("CODE_INDEX_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("JCODEMUNCH_TOOL_SURFACE", "full")
    root = share + "\\p"
    done = json.loads(_call("index_folder", path=root, use_ai_summaries=False))
    assert done["success"], done
    index = IndexStore().load_index(*done["repo"].split("/", 1))
    assert index.source_root.lower().replace("/", "\\").startswith(share)
    assert {"web/src/a.js", "web/src/b.ts"} <= set(index.source_files)
    (real_root / "p" / "web" / "src" / "c.js").write_text(
        "export function three() { return 3; }\n"
    )
    _call("index_folder", path=root, use_ai_summaries=False)
    repo = done["repo"]
    assert "three" in _call("search_symbols", repo=repo, query="three")
    got = _call("get_file_content", repo=repo, file_path="web/src/a.js")
    assert "return 1" in got
    importers = _call("find_importers", repo=repo, file_path="web/src/a.js")
    assert "web/src/b.ts" in importers
    assert '"web"' in _call("list_workspaces", repo=repo)
    assert not elsewhere, elsewhere


@pytest.mark.parametrize("tool", SIX)
@pytest.mark.parametrize("form", FORMS)
def test_a_github_file_with_such_a_name_is_left_out_and_said(
    github,  # noqa: F811
    asked,
    monkeypatch,
    tool,
    form,
):
    """Git allows the name. What the file holds is not known, so nothing that it
    could use is called safe."""
    monkeypatch.setenv("CODE_INDEX_PATH", github.store)
    name = FORMS[form]("tree") + ".py"
    files = {"util.py": UTIL, "z.py": "z = 1\n"}
    github.index(files)
    assert _certifies(tool, github.store)
    IndexStore(base_path=github.store).delete_index("o", "r")
    got = github.index({**files, name: USE})
    assert not asked, (got, asked)
    if not WINDOWS:
        # An absolute path there: the save refuses it, as it did before. A name
        # with backslashes is an ordinary one.
        said = f"Indexing failed: Unsafe file path in raw_files: {name}"
        assert got["success"] or (form, got["error"]) == ("slash", said), got
        assert got["success"] is (form == "back")
        return
    assert got["success"], got
    assert set(github.held().source_files) == set(files)
    assert name not in github.asked
    assert got["not_downloaded_files"] == [name]
    assert any("Windows cannot store their names" in said for said in got["warnings"])
    assert github.held().coverage["complete"] is False
    assert not _certifies(tool, github.store) and not asked, asked
