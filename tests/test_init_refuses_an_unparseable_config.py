"""`init` never rewrites a config file it could not read (2026-11-27).

`_read_json` returned `{}` for a file that existed and did not parse, so a
client config with one trailing comma read as empty and the next write
replaced it with our entry alone: the user's other MCP servers were gone, and
with `--no-backup` there was no copy. Repro (through the real CLI):
`~/.cursor/mcp.json` holding `{"mcpServers": {"other": {...}},}` and
`jcodemunch-mcp install cursor` printed "added jcodemunch" with no warning.

The property:
- a config file that exists is read as a JSON object or not at all; a parse
  error, an unreadable file, a top level that is not an object, or a server
  table that is not an object raises `ConfigUnreadable` naming the file (and
  the line, for a parse error), and the file is left byte-for-byte untouched,
  with or without a backup;
- `run_init` reports the refused file, carries on with the other targets and
  exits non-zero;
- VS Code reads `mcp.json` as JSONC, so comments and trailing commas there are
  parsed, not refused; a rewrite does not keep the comments, so it needs the
  backup (it refuses under `--no-backup`);
- a missing file is still created, and an empty one still counts as empty.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from jcodemunch_mcp.cli import init as init_mod
from jcodemunch_mcp.cli.init import ConfigUnreadable, MCPClient, configure_client

OTHER = {"command": "other-server", "args": []}

# Every client init patches through the generic `mcpServers` writer.
JSON_PATCH_CLIENTS = ["Claude Desktop", "Cursor", "Windsurf", "Continue", "Gemini CLI", "Cline"]

UNPARSEABLE = {
    "trailing comma": '{"mcpServers": {"other": {"command": "other-server", "args": []}},}\n',
    "unclosed object": '{"mcpServers": {"other": {"command": "other-server", "args": []}}\n',
    "top level is a list": '[{"mcpServers": {}}]\n',
    "mcpServers is a list": '{"mcpServers": [{"command": "other-server"}]}\n',
    "mcpServers is a string": '{"mcpServers": "other"}\n',
}


# The developer's real Claude Code folder, resolved the way
# `init._settings_json_path` resolves it, read once at import.
_REAL_CLAUDE = (
    Path(os.environ.get("USERPROFILE", str(Path.home()))) if sys.platform == "win32" else Path.home()
) / ".claude"


class RealSettingsWrite(RuntimeError):
    """A test was about to write the developer's real Claude Code settings.

    A ``RuntimeError``, never an ``assert``: ``python -O`` removes asserts, and
    the guard must hold under any runner and any flag.
    """


def _protected() -> tuple[list[Path], list[Path]]:
    """The real folder as written and as resolved, and the real settings
    file's resolved target. Either may be a link: a ``.claude`` folder or a
    ``settings.json`` linked into a dotfiles checkout is common, and a write
    through a link lands on its target."""
    folders = [Path(os.path.abspath(_REAL_CLAUDE)), _REAL_CLAUDE.resolve()]
    files = [(_REAL_CLAUDE / "settings.json").resolve()]
    return folders, files


def _owned_settings_path() -> Path:
    """The settings path this module may write, never the real one (L-443).

    ``tests/conftest.py`` redirects ``init._settings_json_path`` to a per-test
    directory (W-34). Under a runner without that conftest the helper points at
    the real ``~/.claude/settings.json``, and the tests below would overwrite it:
    that happened on 2026-12-16. This check holds under any runner.

    The path is checked as written and with every link resolved, against the
    real folder as written and resolved and the real file's resolved target.
    Where the real file or folder exists, the path (or the nearest folder of it
    that exists) is also compared by file identity (``os.path.samefile``),
    which catches what no spelling comparison can: a hard link to the real
    file, a ``\\\\?\\`` extended path, an admin share. A path that cannot be
    resolved is refused.
    """
    path = init_mod._settings_json_path()
    try:
        folders, files = _protected()
        candidates = [Path(os.path.abspath(path)), path.resolve()]
    except OSError as exc:
        raise RealSettingsWrite(f"refusing to write {path}: could not resolve it ({exc})") from exc
    for cand in candidates:
        if any(cand == f for f in files) or any(cand.is_relative_to(d) for d in folders) or _same_as_real(cand, folders, files):
            raise RealSettingsWrite(
                f"refusing to write {path}: it is the developer's real Claude Code settings "
                f"(as {cand}), so conftest's redirect is missing (run these tests with pytest "
                "from this repo)"
            )
    return path


def _same_as_real(cand: Path, folders: list[Path], files: list[Path]) -> bool:
    """File identity, for the spellings a path comparison cannot see."""
    try:
        if cand.exists() and any(f.exists() and os.path.samefile(cand, f) for f in files):
            return True
        for parent in [cand, *cand.parents]:
            if parent.exists():
                return any(d.exists() and os.path.samefile(parent, d) for d in folders) or any(
                    d.exists() and _is_inside(parent, d) for d in folders
                )
    except OSError as exc:
        raise RealSettingsWrite(f"refusing to write {cand}: could not compare it ({exc})") from exc
    return False


def _is_inside(path: Path, folder: Path) -> bool:
    """True when an existing ``path`` sits under ``folder`` by identity."""
    return any(os.path.samefile(p, folder) for p in path.parents if p.exists())


def _assert_untouched(path: Path, before: bytes) -> None:
    assert path.read_bytes() == before
    assert not init_mod._backup_path(path).exists(), "a refused file must not be backed up and rewritten"


@pytest.mark.parametrize("client", JSON_PATCH_CLIENTS)
@pytest.mark.parametrize("case", sorted(UNPARSEABLE))
@pytest.mark.parametrize("backup", [True, False], ids=["backup", "no-backup"])
def test_a_broken_client_config_is_refused_and_left_untouched(tmp_path, client, case, backup):
    path = tmp_path / "mcp.json"
    path.write_text(UNPARSEABLE[case], encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ConfigUnreadable) as err:
        configure_client(MCPClient(client, path, "json_patch"), backup=backup)
    assert str(path) in str(err.value)
    _assert_untouched(path, before)


def test_a_parse_error_names_the_line(tmp_path):
    path = tmp_path / "mcp.json"
    text = '{\n  "mcpServers": {\n    "other": {}\n  },\n}\n'
    path.write_text(text, encoding="utf-8")
    # The position json reports for a trailing comma moved between Python
    # versions (newer ones point at the comma on line 4, older ones at the
    # brace on line 5), so the expected line comes from json itself.
    with pytest.raises(json.JSONDecodeError) as parsed:
        json.loads(text)
    assert parsed.value.lineno in (4, 5)
    want = f"line {parsed.value.lineno}, column {parsed.value.colno}"
    with pytest.raises(ConfigUnreadable) as err:
        configure_client(MCPClient("Cursor", path, "json_patch"))
    assert want in str(err.value), str(err.value)


def test_an_unreadable_file_is_refused_not_read_as_empty(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"other": OTHER}}), encoding="utf-8")
    before = path.read_bytes()
    real = Path.read_text

    def locked(self, *a, **k):
        if self == path:
            raise PermissionError(13, "locked")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", locked)
    with pytest.raises(ConfigUnreadable):
        configure_client(MCPClient("Cursor", path, "json_patch"))
    monkeypatch.undo()
    _assert_untouched(path, before)


def test_a_valid_config_keeps_the_other_servers(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"other": OTHER}, "theme": "dark"}), encoding="utf-8")
    configure_client(MCPClient("Cursor", path, "json_patch"))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["other"] == OTHER and "jcodemunch" in data["mcpServers"]
    assert data["theme"] == "dark"


@pytest.mark.parametrize("text", [None, "", "  \n"], ids=["missing", "empty", "blank"])
def test_a_missing_or_empty_file_is_still_written(tmp_path, text):
    path = tmp_path / "sub" / "mcp.json"
    if text is not None:
        path.parent.mkdir()
        path.write_text(text, encoding="utf-8")
    configure_client(MCPClient("Cursor", path, "json_patch"))
    assert "jcodemunch" in json.loads(path.read_text(encoding="utf-8"))["mcpServers"]


def test_run_init_reports_the_refusal_and_exits_non_zero(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "cursor" / "mcp.json"
    good = tmp_path / "windsurf" / "mcp_config.json"
    bad.parent.mkdir()
    good.parent.mkdir()
    bad.write_text(UNPARSEABLE["trailing comma"], encoding="utf-8")
    before = bad.read_bytes()
    monkeypatch.setattr(
        init_mod, "_detect_clients",
        lambda: [MCPClient("Cursor", bad, "json_patch"), MCPClient("Windsurf", good, "json_patch")],
    )
    rc = init_mod.run_init(clients=["cursor", "windsurf"], yes=True, minimal=True, no_backup=True)
    out = capsys.readouterr().out
    assert rc != 0
    assert str(bad) in out and "line 1" in out, out
    assert bad.read_bytes() == before
    assert "jcodemunch" in json.loads(good.read_text(encoding="utf-8"))["mcpServers"]


# --- VS Code reads mcp.json as JSONC --------------------------------------

VSCODE_JSONC = """{
  // servers this user added by hand
  "servers": {
    "other": {"command": "other-server", "args": [],},
  },
}
"""


def test_vscode_jsonc_is_parsed_and_its_servers_kept(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(VSCODE_JSONC, encoding="utf-8")
    msg = configure_client(MCPClient("VS Code", path, "json_vscode"), backup=True)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["servers"]["other"] == OTHER and "jcodemunch" in data["servers"]
    assert init_mod._backup_path(path).read_text(encoding="utf-8") == VSCODE_JSONC
    assert "comment" in msg, msg


def test_vscode_jsonc_is_refused_without_a_backup(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(VSCODE_JSONC, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ConfigUnreadable) as err:
        configure_client(MCPClient("VS Code", path, "json_vscode"), backup=False)
    assert "--no-backup" in str(err.value)
    _assert_untouched(path, before)


@pytest.mark.parametrize("text", ['{"servers": {"other": {}}\n', '["servers"]\n', '{"servers": []}\n'])
def test_vscode_broken_jsonc_is_refused(tmp_path, text):
    path = tmp_path / "mcp.json"
    path.write_text(text, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ConfigUnreadable):
        configure_client(MCPClient("VS Code", path, "json_vscode"), backup=True)
    _assert_untouched(path, before)


@pytest.mark.parametrize("text", ['{"mcp": {"other": {}},}\n', '{"mcp": []}\n'])
def test_opencode_broken_config_is_refused(tmp_path, text):
    path = tmp_path / "opencode.json"
    path.write_text(text, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ConfigUnreadable):
        configure_client(MCPClient("OpenCode", path, "json_opencode"), backup=True)
    _assert_untouched(path, before)


# --- ~/.claude/settings.json (hooks) ---------------------------------------

@pytest.mark.parametrize(
    "text",
    ['{"permissions": {"allow": ["Bash"]},}\n', '{"hooks": []}\n', '["hooks"]\n'],
    ids=["trailing comma", "hooks is a list", "top level is a list"],
)
@pytest.mark.parametrize("installer", ["install_hooks", "install_enforcement_hooks"])
def test_a_broken_settings_json_is_refused_by_the_hook_installers(text, installer):
    path = _owned_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ConfigUnreadable):
        getattr(init_mod, installer)(backup=True)
    _assert_untouched(path, before)


def test_the_read_only_and_uninstall_paths_do_not_crash_on_a_broken_file(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    path.write_text(UNPARSEABLE["trailing comma"], encoding="utf-8")
    before = path.read_bytes()
    settings = _owned_settings_path()
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text('{"hooks": {},}\n', encoding="utf-8")
    settings_before = settings.read_bytes()
    monkeypatch.setattr(init_mod, "_detect_clients", lambda: [MCPClient("Cursor", path, "json_patch")])
    init_mod.install_status()
    msg = init_mod.unconfigure_client(MCPClient("Cursor", path, "json_patch"), backup=True)
    assert "untouched" in msg, msg
    assert "untouched" in init_mod.uninstall_hooks(backup=True)
    assert path.read_bytes() == before and settings.read_bytes() == settings_before


def _empty_dict(node) -> bool:
    import ast

    if isinstance(node, ast.Dict):
        return not node.keys
    return (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "dict"
            and not node.args and not node.keywords)


# The only functions allowed to fall back to an empty view: each is a status
# report that writes nothing (asserted below). A reader that hands {} to a
# writer is the defect itself, so "this function writes nothing" is not an
# exemption: main's `_read_json` wrote nothing and was the bug.
READ_ONLY_VIEWS = {"guidance_leftovers", "install_status"}


def test_no_function_in_cli_turns_a_failed_read_into_an_empty_config():
    """The ratchet: an `except` anywhere under `cli/`, whatever it catches,
    may skip or refuse, but never hand back an empty config."""
    import ast

    root = Path(__file__).resolve().parents[1] / "src" / "jcodemunch_mcp" / "cli"
    found = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if fn.name in READ_ONLY_VIEWS:
                continue
            for handler in ast.walk(fn):
                if not isinstance(handler, ast.ExceptHandler):
                    continue
                for sub in ast.walk(handler):
                    if isinstance(sub, (ast.Return, ast.Assign)) and _empty_dict(sub.value):
                        found.append(f"{path.relative_to(root)}:{sub.lineno} in {fn.name}")
    assert found == [], found


def test_the_read_only_fallbacks_stay_read_only():
    """The two functions that fall back to an empty view must keep writing
    nothing; the ratchet above exempts them only for that."""
    import inspect

    for name in READ_ONLY_VIEWS:
        src = inspect.getsource(getattr(init_mod, name))
        for verb in ("_write_json", "write_text", "write_bytes", "copy2", ".replace(", ".rename("):
            assert verb not in src, (name, verb)


def test_install_status_names_an_unreadable_client_config(tmp_path, monkeypatch, capsys):
    path = tmp_path / "mcp.json"
    path.write_text(UNPARSEABLE["trailing comma"], encoding="utf-8")
    monkeypatch.setattr(init_mod, "_detect_clients", lambda: [MCPClient("Cursor", path, "json_patch")])
    report = init_mod.install_status()
    entry = next(c for c in report["clients"] if c["name"] == "Cursor")
    # unknown, never "not configured"
    assert entry["configured"] is None and "line 1" in entry["unreadable"]
    init_mod.print_status(report)
    out = capsys.readouterr().out
    assert "[?] Cursor" in out and "line 1" in out, out


def test_install_status_does_not_read_an_unreadable_settings_json_as_no_hooks(monkeypatch, capsys):
    settings = _owned_settings_path()
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text('{"hooks": {"PostToolUse": []},}\n', encoding="utf-8")
    monkeypatch.setattr(init_mod, "_detect_clients", lambda: [])
    report = init_mod.install_status()
    cs = report["hooks"]["claude_settings"]
    assert cs["events_with_jcm_rules"] is None and "line 1" in cs["unreadable"]
    init_mod.print_status(report)
    out = capsys.readouterr().out
    assert "[?] Claude settings.json" in out and "no jcodemunch rules" not in out, out


@pytest.mark.parametrize("text", ["", "  \n"], ids=["empty", "blank"])
@pytest.mark.parametrize("backup", [True, False], ids=["backup", "no-backup"])
def test_an_empty_vscode_config_is_written_with_no_comment_warning(tmp_path, text, backup):
    path = tmp_path / "mcp.json"
    path.write_text(text, encoding="utf-8")
    msg = configure_client(MCPClient("VS Code", path, "json_vscode"), backup=backup)
    assert "jcodemunch" in json.loads(path.read_text(encoding="utf-8"))["servers"]
    assert "comment" not in msg, msg


@pytest.mark.parametrize("method,key", [("json_patch", "mcpServers"), ("json_vscode", "servers")])
def test_a_byte_order_mark_is_read_not_refused(tmp_path, method, key):
    path = tmp_path / "mcp.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({key: {"other": OTHER}}).encode("utf-8"))
    configure_client(MCPClient("Cursor" if method == "json_patch" else "VS Code", path, method), backup=False)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data[key]["other"] == OTHER and "jcodemunch" in data[key]


@pytest.mark.parametrize(
    "text",
    ['{"hooks": {"PostToolUse": {"x": 1}}}\n', '{"hooks": {"WorktreeCreate": ["cmd"]}}\n'],
    ids=["event is an object", "rule is a string"],
)
@pytest.mark.parametrize("installer", ["install_hooks", "install_enforcement_hooks"])
def test_a_hook_event_of_the_wrong_shape_is_refused_not_crashed_on(text, installer):
    path = _owned_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ConfigUnreadable) as err:
        getattr(init_mod, installer)(backup=True)
    assert "hooks." in str(err.value)
    _assert_untouched(path, before)
