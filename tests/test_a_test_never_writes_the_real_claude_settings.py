"""A test never reaches the real Claude Code settings path unguarded (L-443).

On 2026-12-16 the developer's ``~/.claude/settings.json`` was replaced by
``{"hooks": {"WorktreeCreate": ["cmd"]}}``, the input of
``test_a_hook_event_of_the_wrong_shape_is_refused_not_crashed_on``. That test
writes ``init._settings_json_path()`` and was safe only because
``tests/conftest.py`` redirects the helper (W-34). Run without that conftest,
the redirect and its tripwire are both missing and the write lands on the real
file.

The guard lives in the test module itself, so it holds under any runner:
``_owned_settings_path`` returns the path only after checking it, as written
and with links resolved, against the real ``.claude`` folder and the real
settings file's target, and by file identity where they exist. It raises
rather than asserts, so ``python -O`` keeps it. A ratchet fails on any test
file, at any depth under ``tests/``, that reaches ``init._settings_json_path``
outside that one guard, by a call, an alias, ``from ... import``, ``getattr``,
``attrgetter`` or a ``__dict__``/``vars()`` lookup.

Scope, stated so the title is not read wider: the ratchet sees a test that
reaches the settings path helper itself. A test that calls code which writes
the settings (``install_hooks``, ``run_init``) relies on conftest alone; that
is L-443's residue in the ledger. The other three redirected helpers
(``_claude_md_path``, ``_cursor_rules_path``, ``_windsurf_rules_path``) have
no guarded route, so no test reaches them today and none is ratcheted.

The link tests call ``os.symlink`` without a skip: GitHub's runners allow it,
and the Windows skip count is at its ceiling. On a Windows box without
Developer Mode they fail with ``OSError``.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

from jcodemunch_mcp.cli import init as init_mod

TESTS = Path(__file__).resolve().parent
OWNER_FILE = TESTS / "test_init_refuses_an_unparseable_config.py"

_spec = importlib.util.spec_from_file_location("_l443_owner", OWNER_FILE)
owner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(owner)

# The helper conftest's W-34 fixture redirects and the guard covers. A test that
# reaches it writes wherever it points, which is the real home when the redirect
# is missing.
_REDIRECTED = {"_settings_json_path"}
_GUARD = "_owned_settings_path"


@pytest.fixture
def fake_home(tmp_path, monkeypatch) -> Path:
    """A real ``.claude`` folder the test owns, standing in for the developer's.
    Every link below points into tmp_path, never into the real home."""
    claude = tmp_path / "home" / ".claude"
    claude.mkdir(parents=True)
    monkeypatch.setattr(owner, "_REAL_CLAUDE", claude)
    return claude


def _point_helper_at(monkeypatch, path: Path) -> None:
    monkeypatch.setattr(init_mod, "_settings_json_path", lambda: path)


# -- the guard ---------------------------------------------------------------


def test_the_guard_refuses_the_real_settings_path(fake_home, monkeypatch):
    _point_helper_at(monkeypatch, fake_home / "settings.json")
    with pytest.raises(owner.RealSettingsWrite, match="real"):
        owner._owned_settings_path()


def test_the_guard_passes_a_redirected_path(fake_home, tmp_path, monkeypatch):
    redirected = tmp_path / "redirect" / ".claude" / "settings.json"
    _point_helper_at(monkeypatch, redirected)
    assert owner._owned_settings_path() == redirected


def test_a_real_claude_folder_that_is_a_link_is_still_refused(tmp_path, monkeypatch):
    """``~/.claude`` linked to a dotfiles checkout: a write to the checkout's
    copy is a write to the real settings."""
    dotfiles = tmp_path / "dotfiles" / "claude"
    dotfiles.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    os.symlink(dotfiles, home / ".claude", target_is_directory=True)
    monkeypatch.setattr(owner, "_REAL_CLAUDE", home / ".claude")
    _point_helper_at(monkeypatch, dotfiles / "settings.json")
    with pytest.raises(owner.RealSettingsWrite):
        owner._owned_settings_path()


def test_a_real_settings_file_that_is_a_link_is_still_refused(fake_home, tmp_path, monkeypatch):
    """``settings.json`` itself linked elsewhere: its target is the real file."""
    target = tmp_path / "dotfiles" / "settings.json"
    target.parent.mkdir()
    target.write_text("{}", encoding="utf-8")
    os.symlink(target, fake_home / "settings.json")
    _point_helper_at(monkeypatch, target)
    with pytest.raises(owner.RealSettingsWrite):
        owner._owned_settings_path()


def test_a_redirected_path_that_links_to_the_real_file_is_refused(fake_home, tmp_path, monkeypatch):
    (fake_home / "settings.json").write_text("{}", encoding="utf-8")
    link = tmp_path / "redirect" / "settings.json"
    link.parent.mkdir()
    os.symlink(fake_home / "settings.json", link)
    _point_helper_at(monkeypatch, link)
    with pytest.raises(owner.RealSettingsWrite):
        owner._owned_settings_path()


def test_a_hard_link_to_the_real_file_is_refused(fake_home, tmp_path, monkeypatch):
    """A hard link has no target to resolve; only file identity sees it."""
    (fake_home / "settings.json").write_text("{}", encoding="utf-8")
    link = tmp_path / "redirect" / "settings.json"
    link.parent.mkdir()
    os.link(fake_home / "settings.json", link)
    _point_helper_at(monkeypatch, link)
    with pytest.raises(owner.RealSettingsWrite):
        owner._owned_settings_path()


def test_another_spelling_of_the_real_folder_is_refused(fake_home, monkeypatch):
    """The extended-length prefix on Windows, a doubled separator elsewhere:
    each names the real folder by a spelling no path comparison matches."""
    (fake_home / "settings.json").write_text("{}", encoding="utf-8")
    spellings = [str(fake_home).replace(os.sep, os.sep * 2, 1) + os.sep + "settings.json"]
    if sys.platform == "win32":
        spellings.append("\\\\?\\" + str(fake_home) + "\\settings.json")
    for spelling in spellings:
        _point_helper_at(monkeypatch, Path(spelling))
        with pytest.raises(owner.RealSettingsWrite):
            owner._owned_settings_path()


def test_a_redirected_folder_that_links_into_the_real_one_is_refused(fake_home, tmp_path, monkeypatch):
    link = tmp_path / "redirect" / ".claude"
    link.parent.mkdir()
    os.symlink(fake_home, link, target_is_directory=True)
    _point_helper_at(monkeypatch, link / "settings.json")
    with pytest.raises(owner.RealSettingsWrite):
        owner._owned_settings_path()


def test_the_guard_holds_under_python_O(fake_home):
    """``python -O`` strips asserts. Run the guard in a child interpreter with
    -O against the fake home; it must still raise."""
    script = (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location('o', sys.argv[1])\n"
        "o = importlib.util.module_from_spec(spec); spec.loader.exec_module(o)\n"
        "o._REAL_CLAUDE = Path(sys.argv[2])\n"
        "o.init_mod._settings_json_path = lambda: Path(sys.argv[2]) / 'settings.json'\n"
        "try:\n"
        "    o._owned_settings_path()\n"
        "except o.RealSettingsWrite:\n"
        "    print('REFUSED')\n"
        "else:\n"
        "    print('ALLOWED')\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    out = subprocess.run(
        [sys.executable, "-O", "-c", script, str(OWNER_FILE), str(fake_home)],
        capture_output=True, text=True, env=env, timeout=120,
    )
    assert out.stdout.strip() == "REFUSED", (out.stdout, out.stderr)


def test_the_guard_uses_no_assert():
    tree = ast.parse(OWNER_FILE.read_text(encoding="utf-8"))
    guard = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == _GUARD)
    assert not [n for n in ast.walk(guard) if isinstance(n, ast.Assert)]


# -- the ratchet -------------------------------------------------------------


def _const_str(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _references(source: str, *, guard_allowed: bool = False) -> list[tuple[int, str]]:
    """Every way a module can reach a redirected helper, outside the guard:
    an attribute read, a bare name (after an import or an alias), a
    ``from ... import``, ``getattr``/``attrgetter`` with the name as a string,
    and a ``__dict__``/``vars()`` subscript. Assigning the attribute (a
    redirect) and ``monkeypatch.setattr`` with the name are not reads."""
    with warnings.catch_warnings():
        # Another test file's invalid escape is its business, not this scan's.
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
    allowed: set[int] = set()
    # Only the guard in OWNER_FILE may read the helper: a function of the same
    # name anywhere else is a copy that guards nothing.
    for node in ast.walk(tree) if guard_allowed else ():
        if isinstance(node, ast.FunctionDef) and node.name == _GUARD:
            allowed |= {id(n) for n in ast.walk(node)}
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if id(node) in allowed:
            continue
        if isinstance(node, ast.Attribute) and node.attr in _REDIRECTED and isinstance(node.ctx, ast.Load):
            out.append((node.lineno, node.attr))
        elif isinstance(node, ast.Name) and node.id in _REDIRECTED and isinstance(node.ctx, ast.Load):
            out.append((node.lineno, node.id))
        elif isinstance(node, ast.ImportFrom):
            out.extend((node.lineno, a.name) for a in node.names if a.name in _REDIRECTED)
        elif isinstance(node, ast.Call):
            fn = node.func
            fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
            if fname in {"getattr", "attrgetter"}:
                for arg in node.args:
                    if _const_str(arg) in _REDIRECTED:
                        out.append((node.lineno, _const_str(arg)))
        elif isinstance(node, ast.Subscript) and _const_str(node.slice) in _REDIRECTED:
            out.append((node.lineno, _const_str(node.slice)))
    return out


def _test_sources():
    for path in sorted(TESTS.rglob("*.py")):
        try:
            yield path, path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue


def test_no_test_reaches_a_redirected_path_helper_except_through_the_guard():
    offenders = []
    for path, source in _test_sources():
        try:
            refs = _references(source, guard_allowed=path.resolve() == OWNER_FILE)
        except SyntaxError:
            # Deliberately broken sample code under a fixtures folder is data.
            assert "fixtures" in path.relative_to(TESTS).parts, f"{path} does not parse"
            continue
        offenders.extend(f"{path.relative_to(TESTS)}:{line} reaches {name}" for line, name in refs)
    assert not offenders, (
        "a test reaches init._settings_json_path, which only conftest redirects; under a "
        "runner without tests/conftest.py it writes the developer's real file. Go through "
        f"{_GUARD}() in test_init_refuses_an_unparseable_config.py:\n" + "\n".join(offenders)
    )


@pytest.mark.parametrize(
    "snippet, expected",
    [
        ("path = init_mod._settings_json_path()\n", "_settings_json_path"),
        ("f = init_mod._settings_json_path\nf()\n", "_settings_json_path"),
        ("from jcodemunch_mcp.cli.init import _settings_json_path as p\np()\n", "_settings_json_path"),
        ("p = getattr(init_mod, '_settings_json_path')()\n", "_settings_json_path"),
        ("p = vars(init_mod)['_settings_json_path']()\n", "_settings_json_path"),
        ("p = init_mod.__dict__['_settings_json_path']()\n", "_settings_json_path"),
        ("from operator import attrgetter\np = attrgetter('_settings_json_path')(init_mod)()\n", "_settings_json_path"),
    ],
)
def test_the_ratchet_sees_every_spelling(snippet, expected):
    """Non-vacuity: each spelling of the L-443 shape is flagged."""
    assert expected in {name for _, name in _references(snippet)}


def test_the_ratchet_passes_the_guard_and_a_redirect():
    guarded = "def _owned_settings_path():\n    return init_mod._settings_json_path()\n"
    redirect = (
        "init_mod._settings_json_path = lambda: tmp\n"
        "monkeypatch.setattr(init_mod, '_settings_json_path', lambda: tmp)\n"
    )
    assert _references(guarded, guard_allowed=True) == []
    assert _references(redirect) == []


def test_a_copied_guard_outside_the_owner_file_is_flagged():
    """Non-vacuity for the allowance: a same-named no-op elsewhere guards nothing."""
    copied = "def _owned_settings_path():\n    return init_mod._settings_json_path()\n"
    assert _references(copied) == [(2, "_settings_json_path")]


def test_the_ratchet_reads_subfolders(tmp_path, monkeypatch):
    """A test file one folder down is scanned, not only tests/test_*.py."""
    sub = tmp_path / "integration"
    sub.mkdir()
    (sub / "test_deep.py").write_text("x = init_mod._settings_json_path()\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "TESTS", tmp_path)
    found = [p.relative_to(tmp_path).as_posix() for p, _ in _test_sources()]
    assert "integration/test_deep.py" in found
