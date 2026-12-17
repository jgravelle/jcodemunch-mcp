"""jcodemunch-mcp init — one-command onboarding for MCP clients."""

import contextlib
import functools
import json
import logging
import os
import platform
import re
import shutil
from ..exe_path import which as exe_which
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ⚠ Re-exported, not redefined. These moved to `policy.py` to break the
# init <-> skills import cycle; 31 call sites across src/ and tests/ still
# import them from here, and a move that renames the import path is a
# different change from a move that breaks a cycle.
from .policy import (  # noqa: F401,E402
    _CLAUDE_MD_POLICY,
    _CLAUDE_MD_POLICY_COUNTER,
    _TOOL_REF_RE,
    _effective_tool_surface,
    _filter_policy_for_tools,
    _front_door_tool_names,
    _get_active_tools,
    active_policy,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

from .backup import backup_path as _backup_path  # noqa: E402  (L-203)
from .policy import POLICY_MARKER as _CLAUDE_MD_MARKER  # noqa: E402, F401  (#871: one marker; re-exported, L-186)


# Policy for `tool_surface="counter"`, the default on a genuinely first-ever
# install. The full policy above names ~25 tools directly; under the front door
# the server advertises only `order`/`menu`/`route`, so that text describes calls
# the client never offers the model. The tools stay callable by name, which is
# why the mismatch was silent rather than loud (#397).
#
# Deliberately short: the point of the front door is that the agent discovers
# capabilities at need instead of carrying 91 schemas plus a long policy in every
# turn. Naming the workflow, not the catalogue, is what keeps that promise.

_MCP_ENTRY = {
    "command": "uvx",
    "args": ["jcodemunch-mcp"],
}

def _hook_invocation() -> str:
    """Return the executable path used in hook command strings.

    Claude Code spawns hooks via /bin/sh on macOS/Linux and via bash on
    Windows (Git Bash / MSYS), which uses a minimal PATH that excludes
    ~/.local/bin, ~/Library/Python/*/bin, pipx venvs, etc. Writing the
    bare name ``jcodemunch-mcp`` works only when the subshell's PATH
    happens to match — fragile. Resolve to an absolute path at install
    time so hooks work regardless of the spawning shell.

    On Windows, normalise the resolved path to forward slashes. The
    backslash form (e.g. ``C:\\Python314\\Scripts\\jcodemunch-mcp.EXE``)
    survives JSON serialisation fine, but bash treats every ``\\`` as an
    escape character and silently eats them — the path becomes
    ``C:Python314Scriptsjcodemunch-mcp.EXE`` at execution time and the
    hook fails with "command not found." Forward slashes work in every
    Windows API that accepts a path and don't trigger bash escape
    parsing.
    """
    from ..install_layout import executable_for_commands

    resolved = executable_for_commands()
    if not resolved:
        # Fall back to bare name; user will get a clear error if PATH is wrong.
        return "jcodemunch-mcp"
    if platform.system() == "Windows":
        resolved = resolved.replace("\\", "/")
    if " " in resolved:
        return f'"{resolved}"'
    return resolved


def _worktree_hooks() -> dict[str, Any]:
    exe = _hook_invocation()
    return {
        "WorktreeCreate": [{
            "matcher": "",
            "hooks": [{"type": "command", "command": f"{exe} hook-event create"}],
        }],
        "WorktreeRemove": [{
            "matcher": "",
            "hooks": [{"type": "command", "command": f"{exe} hook-event remove"}],
        }],
    }


def _silent_hooks() -> dict[str, Any]:
    """Hooks whose output the model never sees: the default install.

    PostToolUse re-indexes an edited file, PreCompact registers the transcript
    root, and TaskCompleted's note goes to the user (``systemMessage``), not to
    the model.
    """
    exe = _hook_invocation()
    return {
        "PostToolUse": [{
            "matcher": "Edit|Write",
            "hooks": [{"type": "command", "command": f"{exe} hook-posttooluse"}],
        }],
        "PreCompact": [{
            "matcher": "",
            "hooks": [{"type": "command", "command": f"{exe} hook-precompact"}],
        }],
        "TaskCompleted": [{
            "matcher": "",
            "hooks": [{"type": "command", "command": f"{exe} hook-taskcomplete"}],
        }],
    }


def _guidance_hooks() -> dict[str, Any]:
    """Hooks that put text in front of the model: opt-in (``init --guidance``).

    The PreToolUse advice on Read/Grep/Glob/Bash, the SubagentStart briefing and
    the SessionStart restore after compaction each cost tokens on the turns they
    fire, and in Claude Code sessions we measured the advice did not change
    which tools the agent used, so they are no longer installed by default. An
    install that already has them keeps them (see ``install_enforcement_hooks``).
    """
    exe = _hook_invocation()
    return {
        # Bash and Glob are in the matcher because they are the dominant
        # unhooked routes for local search (Bash grep/rg/find); the handler
        # itself decides which Bash commands are search-shaped.
        "PreToolUse": [{
            "matcher": "Read|Grep|Glob|Bash",
            "hooks": [{"type": "command", "command": f"{exe} hook-pretooluse"}],
        }],
        # Restore only sources whose persisted journal still describes this session.
        "SessionStart": [{
            "matcher": "compact|resume|fork",
            "hooks": [{"type": "command", "command": f"{exe} hook-sessionstart"}],
        }],
        "SubagentStart": [{
            "matcher": "",
            "hooks": [{"type": "command", "command": f"{exe} hook-subagent-start"}],
        }],
    }


def _enforcement_hooks() -> dict[str, Any]:
    """Every hook `init` can install: the silent ones and the guidance ones."""
    return {**_guidance_hooks(), **_silent_hooks()}

# Cursor rules use MDC format (frontmatter + markdown).
# alwaysApply: true ensures the rule is in context for every agent turn,
# including subagents — which is the main reliability complaint.
# ONE copy: the rules constant and `install_cursor_rules` both prepend it, so
# the description cannot say one thing for the full policy and another for a
# filtered one (L-175: it was written twice and only one copy was tested).
_CURSOR_FRONTMATTER = """\
---
description: When jCodemunch MCP tools are the cheaper route for code navigation, and when the built-in search is
alwaysApply: true
---

"""

_CURSOR_RULES_CONTENT = _CURSOR_FRONTMATTER + _CLAUDE_MD_POLICY

# Windsurf uses a plain-text .windsurfrules file in the project root.
_WINDSURF_RULES_CONTENT = _CLAUDE_MD_POLICY


# ---------------------------------------------------------------------------
# Client detection
# ---------------------------------------------------------------------------

# Every configuration method `configure_client` knows how to dispatch.
# ⚠ This is the ONE list. It used to be a comment on MCPClient.method plus a
# hardcoded tuple inside a test, and adding a method meant remembering both --
# `test_detect_clients_returns_list` caught `toml_codex` precisely because it
# had its own copy. A declared method with no dispatch branch would otherwise
# return "unknown method for X" at runtime, which reads as a client we support.
CONFIGURE_METHODS = frozenset(
    {"cli", "json_patch", "toml_codex", "json_opencode", "json_vscode"}
)


class MCPClient:
    """Represents a detected MCP client and how to configure it."""

    def __init__(self, name: str, config_path: Optional[Path], method: str):
        self.name = name
        self.config_path = config_path
        self.method = method  # one of CONFIGURE_METHODS

    def __repr__(self) -> str:
        if self.config_path:
            return f"{self.name} ({self.config_path})"
        return self.name


def _find_executable(name: str) -> Optional[str]:
    """Return path to executable or None."""
    return exe_which(name)


def _expand_appdata(*parts: str) -> Path:
    """Expand %APPDATA% on Windows, ~/ on others."""
    if platform.system() == "Windows":
        appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
        return Path(appdata, *parts)
    return Path.home().joinpath(*parts)


def _detect_clients() -> list[MCPClient]:
    """Detect installed MCP clients."""
    clients: list[MCPClient] = []

    # Claude Code CLI
    if _find_executable("claude"):
        clients.append(MCPClient("Claude Code", None, "cli"))

    # Claude Desktop
    if platform.system() == "Darwin":
        p = Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    elif platform.system() == "Windows":
        p = _expand_appdata("Claude", "claude_desktop_config.json")
    else:
        p = Path.home() / ".config" / "claude" / "claude_desktop_config.json"
    if p.parent.exists():
        clients.append(MCPClient("Claude Desktop", p, "json_patch"))

    # Cursor
    cursor_dir = Path.home() / ".cursor"
    if cursor_dir.exists():
        clients.append(MCPClient("Cursor", cursor_dir / "mcp.json", "json_patch"))

    # Windsurf
    for d in [Path.home() / ".windsurf", Path.home() / ".codeium" / "windsurf"]:
        if d.exists():
            clients.append(MCPClient("Windsurf", d / "mcp_config.json", "json_patch"))
            break

    # Continue
    continue_dir = Path.home() / ".continue"
    if continue_dir.exists():
        clients.append(MCPClient("Continue", continue_dir / "config.json", "json_patch"))

    # Codex CLI. Detected by its config directory OR the executable: `codex`
    # can be on PATH before ~/.codex exists on a fresh install, and the
    # directory can exist without the binary on a machine it was removed from.
    if (Path.home() / ".codex").exists() or _find_executable("codex"):
        clients.append(MCPClient("Codex", _codex_config_path(), "toml_codex"))

    # opencode
    if (Path.home() / ".config" / "opencode").exists() or _find_executable("opencode"):
        clients.append(MCPClient("opencode", _opencode_config_path(), "json_opencode"))

    # Gemini CLI. ⚠ Keyed on settings.json / the executable, NOT on ~/.gemini
    # existing: Antigravity shares that directory but reads a DIFFERENT file
    # (~/.gemini/config/mcp_config.json), so a directory check would offer to
    # configure Gemini CLI on a machine that only has Antigravity and write a
    # settings.json nothing reads.
    gemini_settings = Path.home() / ".gemini" / "settings.json"
    if gemini_settings.exists() or _find_executable("gemini"):
        clients.append(MCPClient("Gemini CLI", gemini_settings, "json_patch"))

    # Cline. ⚠ The documented path is the CLI's ~/.cline/mcp.json. The VS Code
    # extension keeps its own settings under an editor globalStorage directory
    # that Cline does not document per-platform, so it is deliberately NOT
    # guessed at here -- CLIENTS.md points extension users at the marketplace UI.
    cline_config = Path.home() / ".cline" / "mcp.json"
    if cline_config.exists() or _find_executable("cline"):
        clients.append(MCPClient("Cline", cline_config, "json_patch"))

    # VS Code / GitHub Copilot. Workspace-scoped, so this requires an existing
    # .vscode/ directory rather than merely finding `code` on PATH: the latter
    # is true on most developer machines and would CREATE .vscode/mcp.json in
    # whatever directory init happened to run in.
    vscode_dir = Path.cwd() / ".vscode"
    if vscode_dir.exists():
        clients.append(MCPClient("VS Code (Copilot)", vscode_dir / "mcp.json", "json_vscode"))

    return clients


# ---------------------------------------------------------------------------
# Config patching
# ---------------------------------------------------------------------------

class ConfigUnreadable(Exception):
    """A config file init would change could not be read as a JSON object.

    The file is left untouched. ``path`` names it and ``reason`` says why,
    with the line and column for a parse error.
    """

    def __init__(self, path: Path, reason: str):
        self.path = Path(path)
        self.reason = reason
        super().__init__(f"{path} {reason}; left untouched")


def _json_type(value: Any) -> str:
    return {list: "an array", str: "a string", bool: "a boolean", type(None): "null"}.get(
        type(value), "a number"
    )


def _read_json(path: Path, *, jsonc: bool = False) -> dict[str, Any]:
    """Read a JSON object from ``path``; ``{}`` only for a missing or blank file.

    ⚠⚠ A file that exists and cannot be read as an object raises
    ``ConfigUnreadable``, never ``{}``. This returned ``{}`` on a parse error,
    so a client config with one trailing comma read as empty, and the next
    write replaced it with our entry alone: the user's other MCP servers were
    gone, and under ``--no-backup`` there was no copy. Every caller writes
    ``data`` back or decides from it, so an empty dict here is a deletion.
    ``jsonc=True`` is for a file its client parses as JSONC (comments and
    trailing commas); ``_has_jsonc_only_syntax`` says what a rewrite loses.
    """
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigUnreadable(path, f"could not be read ({exc})") from exc
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        reason = f"is not valid JSON (line {exc.lineno}, column {exc.colno}: {exc.msg})"
        if not jsonc:
            raise ConfigUnreadable(path, reason) from exc
        from ..config import _strip_jsonc

        try:
            data = json.loads(_strip_jsonc(text))
        except json.JSONDecodeError:
            raise ConfigUnreadable(path, reason.replace("JSON", "JSONC", 1)) from exc
    if not isinstance(data, dict):
        raise ConfigUnreadable(path, f"holds {_json_type(data)} at the top level, not an object")
    return data


def _has_jsonc_only_syntax(path: Path) -> bool:
    """True when ``path`` parses only as JSONC: a rewrite drops its comments.

    A missing or blank file has nothing to lose and answers False.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return False
    if not text.strip():
        return False
    try:
        json.loads(text)
    except ValueError:
        return True
    return False


def _hooks_table(data: dict[str, Any], path: Path) -> Optional[dict[str, Any]]:
    """``data["hooks"]`` checked down to each event's rule list; refuses otherwise."""
    hooks = _object_or_none(data, "hooks", path)
    for event, rules in (hooks or {}).items():
        if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
            raise ConfigUnreadable(
                path, f'has hooks."{event}" as {_json_type(rules)}, not a list of rule objects'
            )
    return hooks


def _object_or_none(data: dict[str, Any], key: str, path: Path) -> Optional[dict[str, Any]]:
    """``data[key]`` when it is an object, None when absent; anything else refuses."""
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigUnreadable(path, f'has "{key}" as {_json_type(value)}, not an object')
    return value


def _write_json(path: Path, data: dict[str, Any], *, backup: bool = True) -> None:
    """Write JSON, optionally creating a .bak backup first."""
    if backup and path.exists():
        bak = _backup_path(path)
        shutil.copy2(path, bak)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _has_jcodemunch_entry(data: dict[str, Any]) -> bool:
    """Check if jcodemunch is already configured in an MCP config."""
    servers = data.get("mcpServers", {})
    return "jcodemunch" in servers


def _patch_mcp_config(path: Path, *, backup: bool = True, dry_run: bool = False) -> str:
    """Add jcodemunch entry to an MCP client JSON config.

    Returns a status message.
    """
    data = _read_json(path)
    servers = _object_or_none(data, "mcpServers", path)
    if servers is not None and "jcodemunch" in servers:
        return f"  already configured in {path}"

    if dry_run:
        return f"  would add jcodemunch to {path}"

    if servers is None:
        servers = data["mcpServers"] = {}
    servers["jcodemunch"] = _MCP_ENTRY
    _write_json(path, data, backup=backup)
    return f"  added jcodemunch to {path}"


# ---------------------------------------------------------------------------
# Codex CLI (~/.codex/config.toml)
# ---------------------------------------------------------------------------

def _codex_config_path() -> Path:
    """Return the Codex CLI MCP config path."""
    return Path.home() / ".codex" / "config.toml"


def _toml_string(value: str) -> str:
    """Render a path as a TOML string.

    Prefers a LITERAL string (single quotes), which performs no escape
    processing at all — the point being Windows paths, where a basic string
    would turn ``C:\\Users\\j`` into an invalid escape sequence and a parser
    would either reject the file or silently mangle the path. Falls back to a
    basic string only when the value contains a single quote, which a literal
    string cannot represent.
    """
    if "'" not in value:
        return f"'{value}'"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _codex_command() -> Optional[str]:
    """Resolve the jcodemunch-mcp binary for a Codex server entry.

    ⚠⚠ Returns None rather than falling back to ``uvx``, and that refusal is
    the whole point of this function. Codex's rmcp transport is strict about
    the first JSON-RPC frame on stdout, and uvx's install chatter on a cold
    run poisons the handshake — the documented symptom is a SILENT multi-hour
    hang, not an error (see CLIENTS.md). Every other client in this module
    gets ``_MCP_ENTRY``'s ``uvx`` form; Codex must not, so a caller that
    cannot resolve a real binary has to say so instead of writing a config
    that appears to work.
    """
    from ..install_layout import executable_for_commands

    return executable_for_commands()


def _codex_command_name(exe: str) -> str:
    """The bare name when PATH finds ``exe`` itself, else ``exe``.

    Codex starts a server named by its bare command through PATH (tested on
    Windows only; elsewhere the absolute path is kept). The bare name keeps working when the install
    moves, but only if PATH finds this same install: otherwise it would start
    a different version, or nothing, so the absolute path is kept.
    """
    from ..install_layout import bare_name_if_path_finds

    return bare_name_if_path_finds(exe)


def _has_codex_entry(text: str) -> bool:
    """True when config.toml already declares the jcodemunch server."""
    return re.search(r"^\s*\[mcp_servers\.jcodemunch\]", text, re.MULTILINE) is not None


def _patch_codex_config(
    path: Path, *, backup: bool = True, dry_run: bool = False
) -> str:
    """Append an ``[mcp_servers.jcodemunch]`` block to Codex's config.toml.

    APPENDS rather than parse-and-rewrite. config.toml is a user-owned file
    holding unrelated Codex settings; round-tripping it through a serialiser
    would drop their comments and reorder their keys, and Python has no TOML
    *writer* in the stdlib at any version this package supports.
    """
    existing = ""
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
        except OSError as exc:
            return f"  could not read {path}: {exc}"

    if _has_codex_entry(existing):
        return f"  already configured in {path}"

    exe = _codex_command()
    if not exe:
        return (
            "  skipped — Codex needs a resolved binary, not uvx "
            "(uvx's first-run output breaks its handshake). "
            "Run `uv tool install jcodemunch-mcp`, then re-run init."
        )

    if dry_run:
        return (
            f"  would add [mcp_servers.jcodemunch] to {path} "
            f"(command = {_codex_command_name(exe)})"
        )

    if backup and path.exists():
        shutil.copy2(path, _backup_path(path))

    block = (
        "\n[mcp_servers.jcodemunch]\n"
        f"command = {_toml_string(_codex_command_name(exe))}\n"
    )
    # Keep exactly one blank line between our block and whatever precedes it.
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(existing + prefix + block, encoding="utf-8")
    return f"  added [mcp_servers.jcodemunch] to {path}"


# ---------------------------------------------------------------------------
# VS Code / GitHub Copilot (.vscode/mcp.json)
# ---------------------------------------------------------------------------

def _vscode_mcp_config_path() -> Path:
    """Return the workspace MCP config VS Code reads for Copilot.

    Workspace-scoped on purpose. VS Code's USER-level MCP file is reached
    through an editor command ("MCP: Open User Configuration") rather than a
    documented path, and it moves with the active profile, so an installer
    that guessed at it would write somewhere the editor may never read.
    `.vscode/mcp.json` is the documented, stable target.
    """
    return Path.cwd() / ".vscode" / "mcp.json"


def _patch_vscode_mcp_config(
    path: Path, *, backup: bool = True, dry_run: bool = False
) -> str:
    """Add jcodemunch to VS Code's MCP config for Copilot.

    ⚠ The top-level key is `servers`, NOT `mcpServers`. That is the third
    distinct schema in this module (generic `mcpServers`, opencode's `mcp`,
    and this), and like opencode's it fails silently: VS Code reads a file
    whose servers live under the wrong key, finds none, and reports nothing.
    Per-server fields are `command`/`args` as usual -- `type` defaults to
    "stdio" for a local server, so it is left off rather than asserted.
    """
    # VS Code reads mcp.json as JSONC, so comments and trailing commas are
    # parsed here, not refused. A rewrite cannot keep the comments, so it
    # needs the backup.
    data = _read_json(path, jsonc=True)
    servers = _object_or_none(data, "servers", path)
    if servers is not None and "jcodemunch" in servers:
        return f"  already configured in {path}"

    dropped = _has_jsonc_only_syntax(path)
    if dropped and not backup:
        raise ConfigUnreadable(
            path,
            "has comments or trailing commas, which a rewrite does not keep; "
            "run without --no-backup so the original is kept as a .bak copy",
        )
    if dry_run:
        return f"  would add jcodemunch to {path}"

    if servers is None:
        servers = data["servers"] = {}
    servers["jcodemunch"] = dict(_MCP_ENTRY)
    _write_json(path, data, backup=backup)
    if dropped:
        return (
            f"  added jcodemunch to {path} (its comments are not kept; "
            f"the original is at {_backup_path(path)})"
        )
    return f"  added jcodemunch to {path}"


# ---------------------------------------------------------------------------
# opencode (~/.config/opencode/opencode.json)
# ---------------------------------------------------------------------------

def _opencode_config_path() -> Path:
    """Return the opencode global config path.

    opencode documents a hardcoded ``~/.config/opencode/`` for the global
    config on every platform and does not document XDG_CONFIG_HOME support,
    so this deliberately does NOT consult that variable — following a spec the
    tool does not implement would write a file it never reads.
    """
    return Path.home() / ".config" / "opencode" / "opencode.json"


def _patch_opencode_config(
    path: Path, *, backup: bool = True, dry_run: bool = False
) -> str:
    """Add jcodemunch to opencode's config.

    ⚠ opencode's schema is NOT the `mcpServers` shape every other JSON client
    in this module uses. The top-level key is `mcp`, each server needs an
    explicit `"type": "local"`, and `command` is a single ARRAY carrying the
    executable and its arguments rather than separate `command`/`args` keys.
    Writing `_MCP_ENTRY` here produces a file opencode parses and ignores.
    """
    data = _read_json(path)
    servers = _object_or_none(data, "mcp", path)
    if servers is not None and "jcodemunch" in servers:
        return f"  already configured in {path}"

    if dry_run:
        return f"  would add jcodemunch to {path}"

    if servers is None:
        servers = {}
    servers["jcodemunch"] = {
        "type": "local",
        "command": ["uvx", "jcodemunch-mcp"],
        "enabled": True,
    }
    data["mcp"] = servers
    _write_json(path, data, backup=backup)
    return f"  added jcodemunch to {path}"


def _claude_cli_exe() -> Optional[str]:
    """Resolve the `claude` executable, or None if unavailable.

    On Windows the npm wrapper is `claude.CMD` / `claude.ps1` with no bare
    `.exe`, so a plain ``["claude", ...]`` subprocess call raises
    FileNotFoundError. ``shutil.which`` honors PATHEXT and finds the shim, so
    every Claude Code CLI integration (status detection, add, remove) must go
    through it rather than invoking ``"claude"`` directly.
    """
    return exe_which("claude")


def _configure_claude_code(*, dry_run: bool = False) -> str:
    """Run `claude mcp add` for Claude Code CLI."""
    if dry_run:
        return "  would run: claude mcp add jcodemunch uvx jcodemunch-mcp"
    claude = _claude_cli_exe()
    if not claude:
        return "  claude CLI not found — skipped"
    try:
        result = subprocess.run(
            [claude, "mcp", "add", "jcodemunch", "uvx", "jcodemunch-mcp"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        if result.returncode == 0:
            return "  ran: claude mcp add jcodemunch uvx jcodemunch-mcp"
        # Already exists or other non-fatal issue
        stderr = result.stderr.strip()
        if "already exists" in stderr.lower():
            return "  already configured in Claude Code"
        return f"  claude mcp add failed: {stderr or result.stdout.strip()}"
    except FileNotFoundError:
        return "  claude CLI not found — skipped"
    except subprocess.TimeoutExpired:
        return "  claude mcp add timed out"


def configure_client(client: MCPClient, *, backup: bool = True, dry_run: bool = False) -> str:
    """Configure a single MCP client. Returns a status message."""
    if client.method == "cli":
        return _configure_claude_code(dry_run=dry_run)
    elif client.method == "json_patch" and client.config_path:
        return _patch_mcp_config(client.config_path, backup=backup, dry_run=dry_run)
    elif client.method == "toml_codex" and client.config_path:
        return _patch_codex_config(client.config_path, backup=backup, dry_run=dry_run)
    elif client.method == "json_opencode" and client.config_path:
        return _patch_opencode_config(client.config_path, backup=backup, dry_run=dry_run)
    elif client.method == "json_vscode" and client.config_path:
        return _patch_vscode_mcp_config(client.config_path, backup=backup, dry_run=dry_run)
    return f"  unknown method for {client.name}"


# ---------------------------------------------------------------------------
# CLAUDE.md injection
# ---------------------------------------------------------------------------

def _claude_md_path(scope: str) -> Path:
    """Return the CLAUDE.md path for the given scope."""
    if scope == "global":
        return Path.home() / ".claude" / "CLAUDE.md"
    return Path.cwd() / "CLAUDE.md"


def _has_policy(path: Path) -> bool:
    """Does *path* hold the Code Exploration Policy block?

    Asks the one boundary rule (`policy.policy_block_span`), so `init`, the
    drift check and `claude-md --refresh` agree: a sentence that names the
    policy is not a block, and `init` installs one beside it.
    """
    if not path.exists():
        return False
    from .policy import installed_policy_block

    return installed_policy_block(path.read_text(encoding="utf-8")) is not None


def with_scoped_config(fn):
    """Run *fn* with the config loaded, and leave the process as it was found.

    A decorator rather than a `with` inside the body so the restore covers every
    exit path, including the early returns and the error paths.
    """
    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        with config_loaded_for_init():
            return fn(*args, **kwargs)
    return _wrapped


@contextlib.contextmanager
def config_loaded_for_init():
    """Load the config for the duration of a block, then put it back.

    ``load_config`` replaces process-global state. ``init`` is normally a
    one-shot CLI where that is harmless, but it is also an importable function,
    and swapping a host process's configuration as a side effect of writing a
    policy file is not something a caller can be expected to anticipate.

    ⚠ It is not hypothetical: adding the load made ``test_json`` fail whenever
    an ``init`` test ran first in the same process, because the config `init`
    materialised outlived the call. A test-ordering failure here is the cheap
    version of the same bug a library caller would hit silently.
    """
    from .. import config as _cfg

    saved = dict(_cfg._GLOBAL_CONFIG)
    saved_projects = dict(_cfg._PROJECT_CONFIGS)
    try:
        ensure_config_loaded()
        yield
    finally:
        _cfg._GLOBAL_CONFIG.clear()
        _cfg._GLOBAL_CONFIG.update(saved)
        _cfg._PROJECT_CONFIGS.clear()
        _cfg._PROJECT_CONFIGS.update(saved_projects)


def ensure_config_loaded() -> None:
    """Materialise and load the global config before generating any guidance.

    ``init`` used to read config values without ever calling ``load_config``, so
    every lookup returned a built-in default rather than the user's file. Two
    consequences, both reported in #397:

    * A user with ``tool_profile: "core"`` still got the full-profile policy,
      because the profile read never saw their config.
    * On a first-ever install there is no config yet at all. The server creates
      it on first start and a genuinely-new install gets ``tool_surface:
      "counter"``, so ``init`` was writing guidance for a decision that had not
      been made and would not go its way.

    Loading here makes ``init`` the point where that decision is taken and
    observed, so the config on disk and the policy written beside it come from
    the same value instead of from two code paths that never met.
    """
    try:
        from ..config import load_config
        load_config(os.environ.get("CODE_INDEX_PATH"))
    except Exception:
        logger.debug("could not load config before generating policy", exc_info=True)








# Regex matching tool names in backtick contexts:
#  - `tool_name` (exact)
#  - `tool_name { ... }` (tool with inline args)
#  - `tool_name(...)` (tool with call syntax)





def install_claude_md(scope: str = "global", *, dry_run: bool = False, backup: bool = True) -> str:
    """Append the Code Exploration Policy to CLAUDE.md.

    scope: "global" or "project"
    Returns a status message.
    Respects ``tool_profile`` and ``disabled_tools`` from config.
    """
    path = _claude_md_path(scope)
    if _has_policy(path):
        # (#871) Present is not current: a corrected policy never reaches an
        # install that already holds the marker. Say so; never rewrite it.
        from .policy import installed_policy_drift

        drift = installed_policy_drift(path.read_text(encoding="utf-8"))
        if drift and drift["state"] == "differs":
            from .policy_refresh import matches_server_policy

            if matches_server_policy(path.read_text(encoding="utf-8")):
                # (L-185) Written for the server's settings by `--match-server`.
                return (
                    f"  policy already present in {path}; it matches the policy for the settings the server "
                    "had when it last said a block differs, which this shell's settings do not select."
                )
            return (
                f"  policy already present in {path}, but it differs from the policy this "
                "version installs (outdated, or edited on purpose; this cannot tell which). "
                "`jcodemunch-mcp claude-md --refresh` shows the difference and replaces it after asking."
            )
        return f"  policy already present in {path}"
    if dry_run:
        return f"  would append policy to {path}"

    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        shutil.copy2(path, _backup_path(path))

    policy = active_policy()
    with open(path, "a", encoding="utf-8") as f:
        if path.exists() and path.stat().st_size > 0:
            f.write("\n\n")
        f.write(policy)

    return f"  appended policy to {path}"


# ---------------------------------------------------------------------------
# Cursor rules injection
# ---------------------------------------------------------------------------

def _cursor_rules_path() -> Path:
    """Return the project-level Cursor rules path for jcodemunch."""
    return Path.cwd() / ".cursor" / "rules" / "jcodemunch.mdc"


def install_cursor_rules(*, dry_run: bool = False, backup: bool = True) -> str:
    """Write .cursor/rules/jcodemunch.mdc in the current project.

    Returns a status message.
    """
    path = _cursor_rules_path()
    if _has_policy(path):  # (L-186) a heading, by the one boundary rule, never a substring
        return f"  already present in {path}"
    if dry_run:
        return f"  would write {path}"

    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        shutil.copy2(path, _backup_path(path))

    # Cursor gets the same surface-matched policy as everyone else; only the MDC
    # frontmatter differs. Reading the policy from `active_policy` rather than
    # re-deriving it here is what stops this writer drifting from the others.
    policy = active_policy()
    content = _CURSOR_RULES_CONTENT
    if policy != _CLAUDE_MD_POLICY:
        content = _CURSOR_FRONTMATTER + policy
    path.write_text(content, encoding="utf-8")
    return f"  wrote {path}"


# ---------------------------------------------------------------------------
# Windsurf rules injection
# ---------------------------------------------------------------------------

def _windsurf_rules_path() -> Path:
    """Return the project-level .windsurfrules path."""
    return Path.cwd() / ".windsurfrules"


def install_windsurf_rules(*, dry_run: bool = False, backup: bool = True) -> str:
    """Append the Code Exploration Policy to .windsurfrules.

    Returns a status message.
    """
    path = _windsurf_rules_path()
    if _has_policy(path):  # (L-186) a heading, by the one boundary rule, never a substring
        return f"  already present in {path}"
    if dry_run:
        return f"  would append policy to {path}"

    if backup and path.exists():
        shutil.copy2(path, _backup_path(path))

    policy = active_policy()
    with open(path, "a", encoding="utf-8") as f:
        if path.exists() and path.stat().st_size > 0:
            f.write("\n\n")
        f.write(policy)

    return f"  appended policy to {path}"


# ---------------------------------------------------------------------------
# AGENTS.md (OpenCode, Codex, etc.)
# ---------------------------------------------------------------------------

def install_agents_md(*, dry_run: bool = False, backup: bool = True) -> str:
    """Write ./AGENTS.md with the plan_turn(model=...) directive.

    OpenCode, Codex, and several other agent runners read AGENTS.md as
    their per-project system-prompt augmentation. Mirrors CLAUDE.md
    policy so agents swapped via those runners observe the same
    tier-switching convention.
    """
    target = Path.cwd() / "AGENTS.md"
    policy = active_policy()
    if target.exists():
        existing = target.read_text(encoding="utf-8")
        if _has_policy(target):  # (L-186) as above
            return f"  already present in {target}"
        if dry_run:
            return f"  would append policy to {target}"
        if backup:
            shutil.copy2(target, _backup_path(target))
        target.write_text(existing.rstrip() + "\n\n" + policy + "\n", encoding="utf-8")
    else:
        if dry_run:
            return f"  would create {target}"
        target.write_text(policy + "\n", encoding="utf-8")

    return f"  wrote {target}"


# ---------------------------------------------------------------------------
# Hooks injection
# ---------------------------------------------------------------------------

def _settings_json_path() -> Path:
    """Return the Claude Code settings.json path."""
    if platform.system() == "Windows":
        return Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".claude" / "settings.json"
    return Path.home() / ".claude" / "settings.json"


_JCM_SUBCOMMAND_RE = re.compile(
    r'jcodemunch[-_]mcp(?:\.[Ee][Xx][Ee])?["\']?\s+(\S+(?:\s+\S+)?)',
)


def _extract_jcm_subcommand(cmd: str) -> Optional[str]:
    """Return the jcm subcommand (e.g. ``hook-pretooluse``) embedded in a hook
    command string, or None when cmd doesn't invoke jcodemunch-mcp.

    Survives all the path-shape variations we've seen in the wild:

      * Bare name: ``jcodemunch-mcp hook-pretooluse``
      * Absolute (POSIX-slash): ``C:/Python314/Scripts/jcodemunch-mcp.EXE hook-pretooluse``
      * Absolute (back-slash, post-JSON): ``C:\\Python314\\Scripts\\jcodemunch-mcp.EXE hook-pretooluse``
      * Quoted (path with spaces): ``"C:/Program Files/jcodemunch-mcp" hook-pretooluse``

    Returns up to two whitespace-separated tokens so multi-arg subcommands
    like ``hook-event create`` round-trip cleanly.
    """
    if not cmd:
        return None
    m = _JCM_SUBCOMMAND_RE.search(cmd)
    return m.group(1).strip().strip('"').strip("'") if m else None


def _rule_subs(rule: dict) -> "set[str]":
    """jcm subcommands invoked by one settings hook rule."""
    return {
        s for s in (
            _extract_jcm_subcommand(h.get("command", "") or "")
            for h in rule.get("hooks", [])
        ) if s
    }


def _converge_rule(existing_rules: list, shipped_rule: dict) -> bool:
    """Converge jcm-owned fields (matcher AND command) of any existing rule
    that invokes one of ``shipped_rule``'s subcommands. Returns True when
    anything changed.

    Without the matcher half, a pre-1.108.47 install keeps matcher "Read"
    forever; without the command half, a bare-name command from a
    pre-absolute-path install keeps dying under the hook shell's minimal
    PATH — and re-running init reports success either way.
    """
    shipped_cmds = {
        sub: h.get("command", "")
        for h in shipped_rule.get("hooks", [])
        if (sub := _extract_jcm_subcommand(h.get("command", "") or ""))
    }
    changed = False
    for old_rule in existing_rules:
        if not (_rule_subs(old_rule) & shipped_cmds.keys()):
            continue
        # The matcher is a RULE-level field: converge it only when every hook
        # in the rule is ours. A user who hand-merged their own hook into our
        # rule must not have THEIR trigger silently widened.
        all_ours = all(
            _extract_jcm_subcommand(h.get("command", "") or "")
            for h in old_rule.get("hooks", [])
        )
        if all_ours and old_rule.get("matcher", "") != shipped_rule.get("matcher", ""):
            old_rule["matcher"] = shipped_rule.get("matcher", "")
            changed = True
        for h in old_rule.get("hooks", []):
            sub = _extract_jcm_subcommand(h.get("command", "") or "")
            shipped = shipped_cmds.get(sub)
            if shipped and h.get("command") != shipped:
                h["command"] = shipped
                changed = True
    return changed


def _merge_hooks(
    data: dict[str, Any],
    hook_defs: dict[str, list],
    marker: str,
) -> "tuple[list[str], list[str]]":
    """Merge hook definitions into settings data.

    Returns ``(added, updated)``: event names whose rules were added, and
    event names whose existing rule had a stale matcher or command converged
    to the shipped definition. Callers pick their own verbs — encoding status
    into the event-name string forced "added X (updated)" phrasing on them.

    Duplicate detection is path-shape-agnostic: two commands that invoke
    the same jcm subcommand (e.g. ``hook-pretooluse``) are considered the
    same hook, whether one is written as the bare ``jcodemunch-mcp`` and
    the other as a fully-resolved absolute path. This prevents the
    accumulation of duplicate entries each time ``shutil.which`` resolves
    to a different shape (bare → absolute → forward-slashed absolute).

    ``marker`` is kept for backwards compatibility but only used as a
    legacy substring fallback when subcommand extraction fails.
    """
    hooks = data.setdefault("hooks", {})
    added: list[str] = []
    updated: list[str] = []

    for event_name, event_hooks in hook_defs.items():
        existing_cmds: list[str] = []
        existing_subcommands: set[str] = set()
        if event_name in hooks:
            for rule in hooks[event_name]:
                existing_cmds.extend(
                    h.get("command", "") or "" for h in rule.get("hooks", [])
                )
                existing_subcommands |= _rule_subs(rule)

        new_rules = []
        rule_updated = False
        for rule in event_hooks:
            rule_cmds = [h.get("command", "") for h in rule.get("hooks", [])]
            rule_subcommands = _rule_subs(rule)
            # Primary check: any jcm subcommand already installed for this event?
            if rule_subcommands and rule_subcommands & existing_subcommands:
                # Already installed — converge its jcm-owned fields instead.
                # (The event key exists: existing_subcommands came from it.)
                rule_updated |= _converge_rule(hooks[event_name], rule)
                continue
            # Exact-match check (covers non-jcm hooks like sync_memory.py).
            if any(cmd in existing_cmds for cmd in rule_cmds if cmd):
                continue
            # Legacy substring marker fallback.
            if marker and any(marker in cmd for cmd in existing_cmds):
                if any(marker in cmd for cmd in rule_cmds):
                    continue
            new_rules.append(rule)

        if new_rules:
            if event_name in hooks:
                hooks[event_name].extend(new_rules)
            else:
                hooks[event_name] = new_rules
            added.append(event_name)
        elif rule_updated:
            updated.append(event_name)

    return added, updated


def install_hooks(*, dry_run: bool = False, backup: bool = True) -> str:
    """Merge worktree and tool hooks into ~/.claude/settings.json.

    Returns a status message.
    """
    path = _settings_json_path()
    data = _read_json(path)
    _hooks_table(data, path)
    added, updated = _merge_hooks(data, _worktree_hooks(), "jcodemunch-mcp hook-event")

    if not added and not updated:
        return f"  hooks already present in {path}"
    would, done = [], []
    if added:
        would.append(f"add {', '.join(added)}")
        done.append(f"added {', '.join(added)}")
    if updated:
        would.append(f"update {', '.join(updated)}")
        done.append(f"updated {', '.join(updated)}")
    if dry_run:
        return f"  would {', '.join(would)} hooks in {path}"

    _write_json(path, data, backup=backup)
    return f"  {', '.join(done)} hooks in {path}"


def _install_version_path() -> Path:
    """Path to the file recording the jcodemunch-mcp version that last ran ``init``."""
    base = Path(os.environ.get("CODE_INDEX_PATH", str(Path.home() / ".code-index")))
    return base / "last_init_version.txt"


def _stamp_install_version() -> None:
    """Record the currently-installed jcodemunch-mcp version.

    Used by the server-startup version probe to detect when the package
    has been upgraded but ``init`` has not been re-run (so hooks/config
    may be stale).
    """
    from .. import __version__
    path = _install_version_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(__version__.strip(), encoding="utf-8")


def read_install_version() -> Optional[str]:
    """Read the version recorded by the last ``init`` run, if any."""
    path = _install_version_path()
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _is_copilot_rule(rule: dict) -> bool:
    """Whether a Copilot hooks.json rule is OUR postToolUse rule.

    Matched by SUBCOMMAND, never by a bare-name prefix — install writes an
    absolute-path command, which a prefix check can never match (the exact
    "check can never match" defect the subcommand form replaced, #447-shaped:
    one definition, every site delegates).
    """
    return _extract_jcm_subcommand(
        rule.get("bash", "") or ""
    ) == "hook-copilot-posttooluse"


def install_copilot_hooks(*, dry_run: bool = False, backup: bool = True) -> str:
    """Write a ``.github/hooks/hooks.json`` for GitHub Copilot CLI / cloud agent.

    Generates a postToolUse hook that invokes
    ``jcodemunch-mcp hook-copilot-posttooluse`` so that file edits made
    by Copilot trigger an automatic re-index, parallel to the Claude
    Code PostToolUse handling.

    The file is written at ``<cwd>/.github/hooks/hooks.json``. If a
    hooks.json already exists, the postToolUse rule is appended only if
    no rule with the same command is present (idempotent).
    """
    cwd = Path.cwd()
    hooks_dir = cwd / ".github" / "hooks"
    hooks_path = hooks_dir / "hooks.json"

    # Absolute path for the same reason _hook_invocation resolves one for
    # Claude Code hooks: the agent's hook shell PATH cannot be trusted to
    # include pipx/user-install script dirs, and a bare name dies silently.
    exe = _hook_invocation()
    rule = {
        "type": "command",
        "bash": f"{exe} hook-copilot-posttooluse",
        "powershell": f"{exe} hook-copilot-posttooluse",
        "timeoutSec": 30,
        "comment": "jcodemunch-mcp: auto-reindex edited files",
    }

    if hooks_path.exists():
        try:
            raw = hooks_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError, OSError):
            return f"  failed to parse existing {hooks_path}; skipping"
        hooks = data.setdefault("hooks", {})
        existing = hooks.setdefault("postToolUse", [])
        ours = next((r for r in existing if _is_copilot_rule(r)), None)
        if ours is not None:
            # Upgrade a stale command in place (pre-fix installs wrote the
            # bare name, which dies under the agent hook shell's minimal
            # PATH) — same reasoning as the Claude-hook matcher upgrade.
            if ours.get("bash") == rule["bash"] and ours.get("powershell") == rule["powershell"]:
                return f"  Copilot hooks already present in {hooks_path}"
            if dry_run:
                return f"  would update Copilot hook command in {hooks_path}"
            ours["bash"] = rule["bash"]
            ours["powershell"] = rule["powershell"]
            msg = f"  updated Copilot hook command in {hooks_path}"
        else:
            if dry_run:
                return f"  would append jcodemunch postToolUse hook to {hooks_path}"
            existing.append(rule)
            data.setdefault("version", 1)
            msg = f"  appended Copilot postToolUse hook to {hooks_path}"
        if backup:
            _backup_path(hooks_path).write_text(raw, encoding="utf-8")
        hooks_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return msg

    if dry_run:
        return f"  would create {hooks_path} with jcodemunch postToolUse hook"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "hooks": {"postToolUse": [rule]}}
    hooks_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return f"  wrote {hooks_path} with jcodemunch postToolUse hook"


_CURSOR_HOOK_EVENTS = ("beforeReadFile", "afterMCPExecution")


def _cursor_hooks_path() -> Path:
    return Path.home() / ".cursor" / "hooks.json"


def _is_cursor_rule(rule) -> bool:
    """Whether a Cursor hooks.json entry is OUR ``hook-cursor`` entry."""
    return isinstance(rule, dict) and _extract_jcm_subcommand(
        rule.get("command", "") or ""
    ) == "hook-cursor"


def _cursor_hook_command() -> str:
    exe = _hook_invocation()
    # The desktop app runs a hook through PowerShell on Windows, where a quoted
    # path followed by an argument is a parse error without the call operator.
    if platform.system() == "Windows" and exe.startswith('"'):
        exe = "& " + exe
    return f"{exe} hook-cursor"


def install_cursor_hooks(*, dry_run: bool = False, backup: bool = True) -> str:
    """Merge the two counting hooks into ``~/.cursor/hooks.json``.

    ``beforeReadFile`` and ``afterMCPExecution`` both run
    ``jcodemunch-mcp hook-cursor``, which counts the agent's reads of indexed
    code beside its jcodemunch calls and always allows the read. Other hooks in
    the file are kept; our entry is updated in place, never duplicated. The
    user file only: a project ``.cursor/hooks.json`` would be committed.
    """
    path = _cursor_hooks_path()
    if not path.parent.exists():
        return f"  Cursor not found ({path.parent} does not exist); skipped"
    command = _cursor_hook_command()
    raw = None
    if path.exists():
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError, OSError):
            return f"  failed to parse existing {path}; skipping"
        if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
            return f"  unexpected shape in {path}; skipping"
    else:
        data = {}
    data.setdefault("version", 1)
    hooks = data.setdefault("hooks", {})
    changed = False
    for event in _CURSOR_HOOK_EVENTS:
        rules = hooks.setdefault(event, [])
        if not isinstance(rules, list):
            return f"  unexpected shape for {event} in {path}; skipping"
        ours = [r for r in rules if _is_cursor_rule(r)]
        if len(ours) == 1 and ours[0].get("command") == command:
            continue
        rules[:] = [r for r in rules if not _is_cursor_rule(r)]
        rules.append({"command": command, "timeout": 10})
        changed = True
    if not changed:
        return f"  Cursor hooks already present in {path}"
    if dry_run:
        return f"  would write the jcodemunch Cursor hooks to {path}"
    if backup and raw is not None:
        _backup_path(path).write_text(raw, encoding="utf-8")
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return f"  wrote the jcodemunch Cursor hooks (beforeReadFile, afterMCPExecution) to {path}"


def uninstall_cursor_hooks(*, dry_run: bool = False, backup: bool = True) -> str:
    path = _cursor_hooks_path()
    if not path.exists():
        return f"  no hooks file at {path}"
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError, OSError):
        return f"  failed to parse {path}; skipped"
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return f"  unexpected shape in {path}; skipped"
    removed = False
    for event in list(hooks):
        rules = hooks[event]
        if not isinstance(rules, list):
            continue
        kept = [r for r in rules if not _is_cursor_rule(r)]
        if len(kept) != len(rules):
            removed = True
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    if not removed:
        return f"  no jcodemunch Cursor hook in {path}"
    if dry_run:
        return f"  would remove the jcodemunch Cursor hooks from {path}"
    if backup:
        _backup_path(path).write_text(raw, encoding="utf-8")
    # The file is kept even when nothing is left in it: it may predate us.
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return f"  removed the jcodemunch Cursor hooks from {path}"


def _installed_jcm_subcommands(data: dict[str, Any]) -> "set[str]":
    """Every jcm subcommand a settings.json hook rule already runs."""
    found: set[str] = set()
    for rules in (data.get("hooks") or {}).values():
        if isinstance(rules, list):
            for rule in rules:
                if isinstance(rule, dict):
                    found |= _rule_subs(rule)
    return found


def install_enforcement_hooks(
    *, dry_run: bool = False, backup: bool = True, strict: bool = False,
    guidance: bool = False,
) -> str:
    """Merge jcodemunch's Claude Code hooks into ~/.claude/settings.json.

    Always: the silent hooks (``_silent_hooks``: reindex after Edit/Write,
    PreCompact registration, the TaskCompleted note to the user).

    The guidance hooks (``_guidance_hooks``: the PreToolUse advice, the
    SubagentStart briefing, the SessionStart restore) are added only when
    ``guidance`` is True. ``strict`` adds the PreToolUse hook it strengthens.
    ⚠ An install that ALREADY has a guidance hook keeps it, converged in place
    like any other jcm rule: a default re-run (and `upgrade`, which runs
    `init --hooks --yes`) never removes one. `init --remove-guidance` does.

    When ``strict`` is True, also persist ``env.JCODEMUNCH_ENFORCE = "strict"``
    so the PreToolUse hook **denies** (rather than warns on) a native Read/Grep
    that an indexed-repo jcm route can serve. Strict is reversible: re-running
    without ``strict`` resets the flag to ``"advisory"`` (the key is only added,
    never invented, for non-strict installs).

    Returns a status message.
    """
    path = _settings_json_path()
    data = _read_json(path)
    _hooks_table(data, path)
    defs = _silent_hooks()
    present = _installed_jcm_subcommands(data)
    for event, rules in _guidance_hooks().items():
        wanted = guidance or (strict and event == "PreToolUse")
        already = any(_rule_subs(rule) & present for rule in rules)
        if wanted or already:
            defs[event] = rules
    # Marker is only the legacy substring fallback; primary duplicate detection is
    # per-subcommand via _extract_jcm_subcommand, so hooks outside the "hook-p"
    # prefix (hook-sessionstart, hook-taskcomplete, hook-subagent-start) merge
    # correctly and are added to an existing install on re-run.
    added, updated = _merge_hooks(data, defs, "jcodemunch-mcp hook-p")  # matches hook-pretooluse & hook-posttooluse & hook-precompact

    # Persist (or revert) the strict-enforce env flag the hook reads at runtime.
    env_changed = False
    desired = ""
    if strict:
        env = data.setdefault("env", {})
        if env.get("JCODEMUNCH_ENFORCE") != "strict":
            env["JCODEMUNCH_ENFORCE"] = "strict"
            env_changed, desired = True, "strict"
    else:
        env = data.get("env")
        if isinstance(env, dict) and env.get("JCODEMUNCH_ENFORCE") not in (None, "advisory"):
            env["JCODEMUNCH_ENFORCE"] = "advisory"  # revert a prior --strict
            env_changed, desired = True, "advisory"

    if not added and not updated and not env_changed:
        return f"  enforcement hooks already present in {path}"

    def _bits(verb_add: str, verb_env: str) -> str:
        parts = []
        if added:
            parts.append(f"{verb_add} {', '.join(added)} enforcement hooks")
        if updated:
            parts.append(f"converged {', '.join(updated)} to the shipped rule")
        if env_changed:
            tier = "strict deny" if desired == "strict" else "advisory warn"
            parts.append(f"{verb_env} JCODEMUNCH_ENFORCE={desired} ({tier})")
        return ", ".join(parts)

    if dry_run:
        return f"  would {_bits('add', 'set')} in {path}"

    _write_json(path, data, backup=backup)
    return f"  {_bits('added', 'set')} in {path}"


# ---------------------------------------------------------------------------
# Index current directory
# ---------------------------------------------------------------------------

def run_index(*, dry_run: bool = False) -> str:
    """Index the current working directory using index_folder."""
    cwd = os.getcwd()
    if dry_run:
        return f"  would index {cwd}"

    try:
        from ..tools.index_folder import index_folder
        from ..security import get_cli_folder_cap

        cap, cap_key = get_cli_folder_cap(str(Path(cwd).resolve()))
        return _index_summary(
            cwd,
            index_folder(path=cwd, max_folder_files=cap, cap_key=cap_key),
        )
    except Exception as e:
        return f"  indexing failed: {e}"


def _index_summary(cwd: str, result: dict) -> str:
    """One line for what `index_folder` answered. It answers in four shapes:
    a refusal (`success` false, `error`), a full index (`file_count`), a run
    that re-indexed some files (`changed`/`new`/`deleted`, `symbol_count`) and
    a run that found nothing changed (the three counts at 0, no symbol count).
    A count the result does not carry is left out, never printed as `?`.
    Any successful shape can also say the file cap cut the walk short
    (`truncated`); the line then says how many files the index holds."""
    if not result.get("success"):
        return f"  indexing failed: {result.get('error') or 'the indexer gave no reason'}"
    parts = []
    unchanged = False
    if "file_count" in result:
        parts.append(f"{result['file_count']} files")
    elif "changed" in result:
        touched = [result.get(key, 0) for key in ("changed", "new", "deleted")]
        unchanged = not any(touched)
        parts.append(
            "nothing changed since the last index" if unchanged
            else "{} changed, {} new, {} deleted".format(*touched)
        )
    if result.get("symbol_count") is not None:
        parts.append(f"{result['symbol_count']} symbols")
    detail = ", ".join(parts)
    if result.get("truncated"):
        from ..security import cap_label, cap_raise_advice, cap_setting

        # Name the key that set the cap and how to raise it, as every other cap
        # message does: the obvious guess, max_folder_files, would also raise
        # an agent's in-call cap, which is kept low on purpose. The label also
        # names the files kept from an earlier index (L-305).
        key = cap_label(result)
        value = result.get("max_folder_files")
        named = cap_setting(result, sep=" = ") if isinstance(value, int) else key
        advice = cap_raise_advice(key)
        capped = (
            "the file cap ({}) was reached, {} of {} files are in the index; "
            "{} to index the rest"
        ).format(
            named,
            result.get("files_indexed", "some"),
            result.get("files_discovered", "the"),
            advice[0].lower() + advice[1:],
        )
        detail = f"{detail}; {capped}" if detail else capped
    if unchanged:
        return f"  {cwd} is up to date ({detail})"
    return f"  indexed {cwd} ({detail})" if detail else f"  indexed {cwd}"


# ---------------------------------------------------------------------------
# Audit agent config
# ---------------------------------------------------------------------------

def run_audit(*, project_path: Optional[str] = None, dry_run: bool = False) -> list[str]:
    """Run audit_agent_config and return formatted output lines."""
    if dry_run:
        return ["  would audit agent config files for token waste"]

    try:
        from ..tools.audit_agent_config import audit_agent_config
        result = audit_agent_config(project_path=project_path or os.getcwd())
    except Exception as e:
        return [f"  audit failed: {e}"]

    lines: list[str] = []
    total = result.get("total_tokens", 0)
    scanned = result.get("files_scanned", 0)

    if scanned == 0:
        lines.append("  no agent config files found")
        return lines

    lines.append(f"  scanned {scanned} file(s), {total:,} tokens total per turn")

    # Token breakdown (compact)
    for entry in result.get("token_breakdown", []):
        scope_tag = " (global)" if entry["scope"] == "global" else ""
        lines.append(f"    {entry['tokens']:>5,} tokens  {entry['description']}{scope_tag}")

    # Findings
    findings = result.get("findings", [])
    if findings:
        lines.append(f"  {len(findings)} finding(s):")
        for f in findings[:10]:  # Cap display at 10
            icon = "!" if f["severity"] == "warning" else "-"
            loc = f" (line {f['line']})" if f.get("line") else ""
            lines.append(f"    {icon} [{f['category']}]{loc} {f['message']}")
        if len(findings) > 10:
            lines.append(f"    ... and {len(findings) - 10} more")
    else:
        lines.append("  no issues found")

    return lines


# ---------------------------------------------------------------------------
# Interactive prompts
# ---------------------------------------------------------------------------

def _prompt_yn(message: str, default: bool = True) -> bool:
    """Prompt for yes/no, with a default."""
    suffix = " [Y/n]: " if default else " [y/N]: "
    try:
        answer = input(message + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not answer:
        return default
    return answer in ("y", "yes")


def _prompt_choice(message: str, options: list[str], allow_all: bool = True) -> list[str]:
    """Prompt user to pick from numbered options. Returns selected option labels."""
    for i, opt in enumerate(options, 1):
        print(f"  [{i}] {opt}")
    extra = "/all/none" if allow_all else "/none"
    try:
        raw = input(f"{message} [1-{len(options)}{extra}]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return []
    if raw == "none" or raw == "":
        return []
    if raw == "all":
        return options
    selected = []
    for part in raw.replace(",", " ").split():
        try:
            idx = int(part) - 1
            if 0 <= idx < len(options):
                selected.append(options[idx])
        except ValueError:
            continue
    return selected


def _prompt_scope(message: str) -> Optional[str]:
    """Prompt for global/project/skip."""
    try:
        raw = input(f"{message} [global/project/skip]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if raw in ("global", "g"):
        return "global"
    if raw in ("project", "p"):
        return "project"
    return None


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

#: jjg (DECISIONS 2026-10-17): the license line belongs "in the install/init
#: output a person reads, not in the agent's answers". ⚠⚠ Printed only at the
#: end of a real run, never in a tool response, a relayed notice or the policy
#: text; `tests/test_init_licence_line.py` fails if any other `src/` module
#: carries it. Wording is Marketing's (2026-10-17); $99 is Builder, README's price (pricing B, 2026-11-22).
_LICENCE_LINES = (
    "Using jCodeMunch at work? A commercial license is $99, one time: https://jcodemunch.com/descriptions.php?utm_source=cli&utm_medium=install&utm_campaign=license-line",
    "(30-day money-back guarantee; terms: https://jcodemunch.com/guarantee.php?utm_source=cli&utm_medium=install&utm_campaign=license-line)",
)


def _licence_key_configured() -> bool:
    """A licensed install never sees the license line (`org.license.licence_key_configured`)."""
    from ..org.license import licence_key_configured

    return licence_key_configured()


#: Set by `upgrade` on the `init --hooks` it runs: the line is shown once per
#: install, never on every upgrade (Chief of Staff, 2026-10-17). An env var, not
#: a flag, so an older executable that `upgrade` may find on PATH ignores it.
UPGRADE_REFRESH_ENV = "_JCODEMUNCH_UPGRADE_REFRESH"


@with_scoped_config
def run_init(
    *,
    clients: Optional[list[str]] = None,
    claude_md: Optional[str] = None,
    hooks: Optional[bool] = None,
    # True only when a HUMAN typed `--hooks`. `install <agent>` passes
    # ``hooks=True`` as its own default and deliberately leaves this False, so
    # `--minimal` keeps suppressing that while honouring a typed flag (#397).
    # The signal has to come from the caller: by the time both arrive as
    # ``hooks=True`` the two cases are indistinguishable here.
    hooks_explicit: bool = False,
    copilot_hooks: bool = False,
    cursor_hooks: bool = False,
    index: bool = False,
    audit: bool = False,
    dry_run: bool = False,
    demo: bool = False,
    yes: bool = False,
    no_backup: bool = False,
    skills: bool = False,
    skills_scope: str = "global",
    share_savings: Optional[str] = None,
    minimal: bool = False,
    strict: bool = False,
    guidance: bool = False,
    policy: bool = False,
    remove_guidance: bool = False,
    git_hook: bool = False,
) -> int:
    """Run the init flow. Returns exit code (0 = success).

    ``git_hook`` writes a git post-checkout hook into the repository in the
    current directory, which re-indexes the files a branch checkout changed.
    Only a typed ``--git-hook`` or a yes to the interactive offer writes it.

    A default install registers the server and adds only the hooks whose
    output the model never sees. ``guidance`` adds the model-facing hooks,
    ``policy`` (or an explicit ``claude_md`` scope) the policy pastes. An
    install that already has either keeps it; ``remove_guidance`` removes them
    and does nothing else.

    ``share_savings`` accepts ``"on"`` or ``"off"`` (or ``None`` to leave unchanged).
    When set, writes the explicit value into ``~/.code-index/config.jsonc`` before
    any other init step runs, so the user's preference survives even if the rest
    of init is aborted partway through.

    ``minimal`` (P1.7): when True, writes only the MCP server registration for the
    targeted clients and skips every other channel — no CLAUDE.md policy paste,
    no Cursor / Windsurf rules, no AGENTS.md, no enforcement hooks, no
    .github/hooks. Equivalent to the user answering "skip / no" to every prompt
    after MCP client selection. Recommended for hardened install templates that
    don't want jcodemunch touching agent-policy files outside their existing
    source-controlled posture.
    """
    if demo:
        dry_run = True  # demo never writes anything
    backup = not no_backup
    interactive = not yes and sys.stdin.isatty()
    hooks = bool(hooks)

    if remove_guidance:
        print("\njCodeMunch init -- removing model-facing hooks and policy blocks\n")
        for line in remove_guidance_lines(dry_run=dry_run, backup=backup):
            print(line)
        print()
        print("Dry run complete -- no changes were made." if dry_run
              else "Done. Restart your MCP client(s) to load the change.")
        print()
        return 0
    # P1.7: --minimal forces all channels beyond MCP server registration to
    # OFF and turns off interactive prompts. Combined with --yes (which is
    # how `install <agent>` calls into run_init) this becomes a clean
    # "register MCP server, do nothing else" path. Suitable for hardened
    # install templates that don't want jcodemunch touching agent-policy
    # files outside their existing source-controlled posture.
    if minimal:
        interactive = False
        claude_md = "skip"
        copilot_hooks = False
        cursor_hooks = False
        index = False
        audit = False
        skills = False
        # `--minimal` suppresses DEFAULTS, not a choice the user typed. The two
        # are distinguishable only because `--hooks` now parses with
        # ``default=None``: `None` means "not specified", `True` means the user
        # asked for it on the command line.
        #
        # ⚠ Both directions are load-bearing and they pull opposite ways.
        # `install <agent> --minimal` passes ``hooks=True`` as ITS OWN default
        # and must still install nothing (asserted by
        # test_init_minimal.py::test_minimal_under_yes_does_not_default_anything_on).
        # `init --minimal --hooks` is a user asking for hooks without the policy
        # paste and must get them (#397). A plain bool cannot tell those apart,
        # which is why a tri-state and not a reordering is the fix.
        if not hooks_explicit:
            hooks = False

    # The config is already loaded by @with_scoped_config, before anything is
    # generated, so the surface and the policy come from one value rather than
    # from `init` guessing and the server deciding later (#397).

    if demo:
        print("\njCodeMunch init -- DEMO MODE (no changes will be made)\n")
    else:
        print("\njCodeMunch init -- one-command setup\n")

    # Collects (action_label, benefit) for the demo summary
    _demo_actions: list[tuple[str, str]] = []

    # ----- Step 0: explicit share_savings opt-in / opt-out -----
    # Applied before MCP-client registration so the user's preference is durable
    # even if a later step is interrupted. Survives package upgrades because
    # config --upgrade preserves user-set values.
    if share_savings is not None:
        normalized = str(share_savings).strip().lower()
        if normalized in ("on", "true", "1", "yes"):
            _ss_value = True
        elif normalized in ("off", "false", "0", "no"):
            _ss_value = False
        else:
            print(f"  share_savings:  invalid value '{share_savings}' (expected on|off); skipped")
            _ss_value = None
        if _ss_value is not None:
            if dry_run:
                print(f"  share_savings:  would write {_ss_value} to ~/.code-index/config.jsonc")
                if demo:
                    _demo_actions.append((
                        f"Write share_savings={_ss_value} to ~/.code-index/config.jsonc",
                        "Locks the telemetry-counter setting at install time; survives package upgrades because config --upgrade preserves user-set values",
                    ))
            else:
                from .. import config as _cfg
                ss_path = _cfg.apply_share_savings(_ss_value)
                print(f"  share_savings:  wrote {_ss_value} to {ss_path}")

    # ----- Step 1: MCP client registration -----
    detected = _detect_clients()

    if clients is not None:
        # Explicit --client flag
        if "auto" in clients:
            targets = detected
        elif "none" in clients:
            targets = []
        else:
            name_map = {c.name.lower().replace(" ", "-"): c for c in detected}
            targets = [name_map[n] for n in clients if n in name_map]
    elif interactive and detected:
        print("Detected MCP clients:")
        names = [repr(c) for c in detected]
        selected = _prompt_choice("Configure which?", names)
        targets = [c for c in detected if repr(c) in selected]
    elif detected:
        targets = detected  # non-interactive + no flag = configure all
    else:
        targets = []
        print("No MCP clients detected.\n")

    refused: list[str] = []
    for client in targets:
        try:
            msg = configure_client(client, backup=backup, dry_run=dry_run)
        except ConfigUnreadable as exc:
            refused.append(str(exc.path))
            print(f"  {client.name}:  NOT CHANGED: {exc}")
            continue
        print(f"  {client.name}:{msg}")
        if demo and "would" in msg:
            loc = str(client.config_path) if client.config_path else "via CLI"
            _demo_actions.append((
                f"Register jcodemunch with {client.name} ({loc})",
                "Your AI assistant could immediately call all jCodemunch tools without any manual setup or restart",
            ))

    # ----- Step 2: Agent policies -----
    selected_names = {c.name for c in targets}

    # 2a: CLAUDE.md (Claude Code / Claude Desktop)
    # ⚠ Opt-in since the default install was made light (2026-10-22): the policy block is paid for on
    # every request. `--policy` or an explicit `--claude-md SCOPE` adds it; an
    # existing block is left as it is (and `claude-md --refresh` still updates it).
    md_scope = claude_md
    if md_scope is None and policy and interactive:
        print()
        md_scope = _prompt_scope("Install CLAUDE.md policy?")
    elif md_scope is None and policy:
        md_scope = "global"

    if md_scope in ("global", "project"):
        msg = install_claude_md(md_scope, dry_run=dry_run, backup=backup)
        print(f"  CLAUDE.md:{msg}")
        if demo and "would" in msg:
            where = "globally (all projects)" if md_scope == "global" else "in this project only"
            _demo_actions.append((
                f"Inject Code Exploration Policy into CLAUDE.md {where}",
                "Every future Claude session would automatically navigate code via jCodemunch — no slow, token-heavy file reads",
            ))

    # 2b: Cursor rules (.cursor/rules/jcodemunch.mdc)
    if "Cursor" in selected_names and policy and not minimal:
        do_cursor_rules = yes or not interactive
        if interactive:
            print()
            do_cursor_rules = _prompt_yn(
                "Install Cursor rules (.cursor/rules/jcodemunch.mdc)?",
            )
        if do_cursor_rules:
            msg = install_cursor_rules(dry_run=dry_run, backup=backup)
            print(f"  Cursor rules:{msg}")
            if demo and "would" in msg:
                _demo_actions.append((
                    "Write .cursor/rules/jcodemunch.mdc (alwaysApply: true)",
                    "Cursor and its subagents would prefer jCodemunch tools over built-in search on every turn — no more unreliable fallbacks",
                ))

    # 2c: Windsurf rules (.windsurfrules)
    if "Windsurf" in selected_names and policy and not minimal:
        do_windsurf_rules = yes or not interactive
        if interactive:
            print()
            do_windsurf_rules = _prompt_yn(
                "Install Windsurf rules (.windsurfrules)?",
            )
        if do_windsurf_rules:
            msg = install_windsurf_rules(dry_run=dry_run, backup=backup)
            print(f"  Windsurf rules:{msg}")
            if demo and "would" in msg:
                _demo_actions.append((
                    "Append Code Exploration Policy to .windsurfrules",
                    "Windsurf Cascade would prefer jCodemunch tools over built-in search on every turn",
                ))

    # 2d: AGENTS.md (OpenCode, Codex, etc.)
    do_agents_md = policy and (yes or not interactive) and not minimal
    if policy and interactive:
        print()
        do_agents_md = _prompt_yn(
            "Install AGENTS.md (OpenCode/Codex policy)?",
        )
    if do_agents_md:
        msg = install_agents_md(dry_run=dry_run, backup=backup)
        print(f"  AGENTS.md:{msg}")
        if demo and "would" in msg:
            _demo_actions.append((
                "Create AGENTS.md with Code Exploration Policy",
                "OpenCode, Codex, and other AGENTS.md-reading agents would prefer jCodemunch tools over built-in search",
            ))

    # ----- Step 2e: Claude Agent Skill bundle (opt-in via --skills) -----
    if skills:
        from .skills import install_claude_skill
        msg = install_claude_skill(
            scope=skills_scope, dry_run=dry_run, backup=backup,
        )
        print(f"  Claude Skill ({skills_scope}):{msg}")
        if demo and "would" in msg:
            where = "globally" if skills_scope == "global" else "in this project"
            _demo_actions.append((
                f"Write .claude/skills/jcodemunch/SKILL.md {where}",
                "Claude loads the skill on demand for code-navigation tasks instead of carrying the policy block in baseline context every turn",
            ))

    # ----- Step 3: Agent hooks -----
    do_hooks = hooks
    if not do_hooks and interactive:
        print()
        do_hooks = _prompt_yn("Install worktree hooks?", default=False)
    if do_hooks:
        try:
            msg = install_hooks(dry_run=dry_run, backup=backup)
        except ConfigUnreadable as exc:
            refused.append(str(exc.path))
            msg = f"  NOT CHANGED: {exc}"
        print(f"  Hooks:{msg}")
        if demo and "would" in msg:
            _demo_actions.append((
                "Install WorktreeCreate/WorktreeRemove hooks in ~/.claude/settings.json",
                "New git worktrees would be automatically indexed so jCodemunch stays in sync with every branch you check out",
            ))

    # ----- Step 3b: Enforcement hooks (PreToolUse + PostToolUse) -----
    do_enforce = hooks  # same flag enables enforcement hooks
    if strict:
        do_enforce = True  # --strict implies installing the hooks it strengthens
    elif guidance:
        do_enforce = True  # --guidance asks for hooks by name
    elif not do_enforce and interactive:
        print()
        do_enforce = _prompt_yn(
            "Install the silent hooks (re-index after Edit/Write, keep the session across compaction)?",
            default=True,
        )
    elif not do_enforce and yes and not minimal:
        do_enforce = True  # default for --yes mode (suppressed under --minimal)
    if do_enforce:
        try:
            msg = install_enforcement_hooks(
                dry_run=dry_run, backup=backup, strict=strict, guidance=guidance,
            )
        except ConfigUnreadable as exc:
            refused.append(str(exc.path))
            msg = f"  NOT CHANGED: {exc}"
        print(f"  Enforcement:{msg}")
        if strict and not dry_run:
            print(
                "  Strict mode: native Read/Grep inside an indexed repo will be "
                "DENIED (use jcm tools; offset/limit reads still pass). Restart "
                "your client to load it; revert with `init` (no --strict)."
            )
        # touch the install-version stamp so `serve` startup can detect drift
        try:
            _stamp_install_version()
        except Exception:
            pass
        if demo and "would" in msg:
            _demo_actions.append((
                "Install the silent hooks in ~/.claude/settings.json"
                + (" plus the model-facing guidance hooks" if guidance or strict else ""),
                "The index would update after every Edit/Write, with nothing added to the model's context"
                + ("; the guidance hooks add advice and briefings to it" if guidance or strict else ""),
            ))

    if do_hooks or do_enforce:
        from ..install_layout import substitution_note

        _note = substitution_note()
        if _note:
            print(f"  Note: {_note}")

    # ----- Step 3c: Copilot hooks (.github/hooks/hooks.json) -----
    if copilot_hooks:
        msg = install_copilot_hooks(dry_run=dry_run, backup=backup)
        print(f"  Copilot hooks:{msg}")
        if demo and "would" in msg:
            _demo_actions.append((
                "Write .github/hooks/hooks.json with a jcodemunch postToolUse rule",
                "GitHub Copilot CLI / cloud-agent runs would auto-reindex edited files, "
                "keeping jCodemunch fresh without any manual `index-file` calls",
            ))

    # ----- Step 3d: Cursor counting hooks (~/.cursor/hooks.json) -----
    if cursor_hooks:
        msg = install_cursor_hooks(dry_run=dry_run, backup=backup)
        print(f"  Cursor hooks:{msg}")
        if demo and "would" in msg:
            _demo_actions.append((
                "Add jcodemunch's beforeReadFile and afterMCPExecution hooks to ~/.cursor/hooks.json",
                "Cursor's agent reads of indexed code would be counted beside its jCodeMunch "
                "lookups (`jcodemunch-mcp direct-reads`); every read is still allowed",
            ))

    # ----- Step 4: Index -----
    do_index = index
    if not do_index and interactive:
        print()
        do_index = _prompt_yn(f"Index current directory ({os.getcwd()})?", default=True)
    if do_index:
        msg = run_index(dry_run=dry_run)
        print(f"  Index:{msg}")
        if demo and "would" in msg:
            _demo_actions.append((
                f"Index {os.getcwd()}",
                "Symbol search, find-references, and repo exploration would be available immediately — without opening a single file",
            ))

    # ----- Step 4b: git post-checkout hook (opt-in) -----
    from . import git_hook as _git_hook
    do_git_hook = git_hook
    if not do_git_hook and interactive and _git_hook._hooks_dir(os.getcwd()) is not None:
        print()
        do_git_hook = _prompt_yn(
            "Add a git post-checkout hook that re-indexes changed files after a branch switch?",
            default=False,
        )
    if do_git_hook:
        print(f"  Git hook:{_git_hook.install_post_checkout(os.getcwd(), dry_run=dry_run, backup=backup)}")

    # ----- Step 5: Audit agent config -----
    do_audit = audit
    if not do_audit and interactive:
        print()
        do_audit = _prompt_yn("Audit agent config files for token waste?", default=True)
    elif not do_audit and yes and not minimal:
        do_audit = True  # default for --yes mode (suppressed under --minimal)

    if do_audit:
        print()
        print("  Audit:")
        for line in run_audit(project_path=os.getcwd(), dry_run=dry_run):
            print(line)
        if demo:
            _demo_actions.append((
                "Audit agent config files (CLAUDE.md, .cursorrules, etc.) for token waste",
                "Stale symbols, oversized instructions, and repeated boilerplate would be flagged — reducing context overhead on every Claude turn",
            ))

    # ----- Offer, never apply: what an older install still carries -----
    if not (guidance or policy or strict or claude_md in ("global", "project") or minimal):
        try:
            _offer = _leftovers_offer_lines(guidance_leftovers())
        except Exception:
            logger.debug("guidance leftovers check failed", exc_info=True)
            _offer = []
        if _offer:
            print()
            for line in _offer:
                print(line)

    # ----- Offer, never apply: the surface a new install would get -----
    # `upgrade` re-runs `init --hooks --yes`, and a user refreshing hooks types
    # the same, so this is where an install that predates the `counter` default
    # sees what switching saves. It prints and changes nothing; the user runs
    # the switch command. Same block and renderer as `install-status`.
    # ⚠ `hooks_explicit`, not `hooks`: `install <agent>` passes hooks=True as
    # its own default, and the offer belongs to the refresh a user runs.
    if (hooks_explicit or os.environ.get(UPGRADE_REFRESH_ENV) == "1") and not demo:
        try:
            _surface = _surface_offer_block()
        except Exception:
            logger.debug("surface offer check failed", exc_info=True)
            _surface = None
        if _surface:
            from ..surface_offer import render_offer_lines

            print()
            for line in render_offer_lines(_surface):
                print(line)

    # ----- Done -----
    print()
    if demo:
        print("Demo complete — no changes were made.\n")
        if _demo_actions:
            print("Had this NOT been a demo, I would have:\n")
            for action, benefit in _demo_actions:
                print(f"  • {action}")
                print(f"    Benefit: {benefit}")
                print()
        else:
            print("(Nothing to do — everything is already configured.)")
        print()
    elif dry_run:
        print("Dry run complete -- no changes were made.")
    else:
        print("Done. Restart your MCP client(s) to connect.")
        if os.environ.get(UPGRADE_REFRESH_ENV) != "1":
            print(ASK_BY_NAME_LINE)
        if os.environ.get(UPGRADE_REFRESH_ENV) != "1" and not _licence_key_configured():
            print()
            for line in _LICENCE_LINES:
                print(line)
            # This machine was just shown the license line, so the server's
            # one-time notice is not due. `upgrade` re-runs init without the
            # license line, so it writes no marker.
            from ..license_notice import mark_shown

            mark_shown("init")
    print()
    if refused:
        print(
            f"{len(refused)} file(s) were not changed because they could not be read "
            "as JSON: " + ", ".join(refused) + ". Fix them and run this again."
        )
        return 1
    return 0


# ---------------------------------------------------------------------------
# Uninstall — reverses every install_* function above
# ---------------------------------------------------------------------------

def _strip_policy_blocks(text: str) -> tuple[str, bool]:
    """Remove the jCodemunch policy region from a markdown body.

    The region is `policy.policy_block_span`'s, THE boundary rule `init`, the
    drift check and `claude-md --refresh` share (LEDGER L-186). This function
    had a rule of its own that ended the block only at a `## ` heading, so a
    user's `#` or `###` section right after the policy was deleted with it.
    The shared rule ends at a heading of any level that is not one of the
    policy's own sections, and ignores `#` inside a code fence.

    Returns (new_text, changed).
    """
    from .policy import policy_block_span

    # A byte-order mark is kept aside and put back, so a block on the first
    # line does not take it with it.
    bom = chr(0xFEFF) if text.startswith(chr(0xFEFF)) else ""
    lines = text[len(bom):].splitlines(keepends=True)
    span = policy_block_span([ln.rstrip("\r\n") for ln in lines])
    if span is None:
        return text, False
    start, end = span

    # Trim trailing blank lines we leave behind.
    before = "".join(lines[:start]).rstrip() + ("\n" if start > 0 else "")
    after = "".join(lines[end:])
    new_text = before + ("\n" + after if after.strip() else "")
    return (bom + new_text if new_text else new_text), True


def _unpatch_mcp_config(path: Path, *, backup: bool, dry_run: bool) -> str:
    """Remove the jcodemunch entry from an MCP client JSON config."""
    if not path.exists():
        return f"  no config at {path}"
    try:
        data = _read_json(path)
        servers = _object_or_none(data, "mcpServers", path) or {}
    except ConfigUnreadable as exc:
        return f"  {exc}"
    if "jcodemunch" not in servers:
        return f"  jcodemunch not present in {path}"
    if dry_run:
        return f"  would remove jcodemunch from {path}"
    del servers["jcodemunch"]
    if not servers:
        data.pop("mcpServers", None)
    _write_json(path, data, backup=backup)
    return f"  removed jcodemunch from {path}"


def _unconfigure_claude_code(*, dry_run: bool) -> str:
    """Run `claude mcp remove jcodemunch`."""
    if dry_run:
        return "  would run: claude mcp remove jcodemunch"
    claude = _claude_cli_exe()
    if not claude:
        return "  claude CLI not found -- skipped"
    try:
        result = subprocess.run(
            [claude, "mcp", "remove", "jcodemunch"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        if result.returncode == 0:
            return "  ran: claude mcp remove jcodemunch"
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        msg = stderr or stdout
        if any(s in msg.lower() for s in ("not found", "does not exist", "no such")):
            return "  not configured in Claude Code"
        return f"  claude mcp remove failed: {msg}"
    except FileNotFoundError:
        return "  claude CLI not found -- skipped"
    except subprocess.TimeoutExpired:
        return "  claude mcp remove timed out"


def unconfigure_client(client: MCPClient, *, backup: bool = True, dry_run: bool = False) -> str:
    """Remove jcodemunch from a single MCP client. Returns a status message."""
    if client.method == "cli":
        return _unconfigure_claude_code(dry_run=dry_run)
    if client.method == "json_patch" and client.config_path:
        return _unpatch_mcp_config(client.config_path, backup=backup, dry_run=dry_run)
    return f"  unknown method for {client.name}"


def uninstall_claude_md(scope: str = "global", *, dry_run: bool = False, backup: bool = True) -> str:
    path = _claude_md_path(scope)
    if not path.exists():
        return f"  no file at {path}"
    text = path.read_text(encoding="utf-8")
    new_text, changed = _strip_policy_blocks(text)
    if not changed:
        return f"  policy not present in {path}"
    if dry_run:
        return f"  would strip policy from {path}"
    if backup:
        shutil.copy2(path, _backup_path(path))
    if new_text.strip():
        path.write_text(new_text, encoding="utf-8")
        return f"  stripped policy from {path}"
    # File is empty after stripping -- we created it; safe to remove.
    path.unlink()
    return f"  removed empty {path}"


def uninstall_cursor_rules(*, dry_run: bool = False, backup: bool = True) -> str:
    path = _cursor_rules_path()
    if not path.exists():
        return f"  not present at {path}"
    if dry_run:
        return f"  would remove {path}"
    if backup:
        shutil.copy2(path, _backup_path(path))
    path.unlink()
    return f"  removed {path}"


def uninstall_windsurf_rules(*, dry_run: bool = False, backup: bool = True) -> str:
    path = _windsurf_rules_path()
    if not path.exists():
        return f"  no file at {path}"
    text = path.read_text(encoding="utf-8")
    new_text, changed = _strip_policy_blocks(text)
    if not changed:
        return f"  policy not present in {path}"
    if dry_run:
        return f"  would strip policy from {path}"
    if backup:
        shutil.copy2(path, _backup_path(path))
    if new_text.strip():
        path.write_text(new_text, encoding="utf-8")
        return f"  stripped policy from {path}"
    path.unlink()
    return f"  removed empty {path}"


def uninstall_agents_md(*, dry_run: bool = False, backup: bool = True) -> str:
    path = Path.cwd() / "AGENTS.md"
    if not path.exists():
        return f"  no file at {path}"
    text = path.read_text(encoding="utf-8")
    new_text, changed = _strip_policy_blocks(text)
    if not changed:
        return f"  policy not present in {path}"
    if dry_run:
        return f"  would strip policy from {path}"
    if backup:
        shutil.copy2(path, _backup_path(path))
    if new_text.strip():
        path.write_text(new_text, encoding="utf-8")
        return f"  stripped policy from {path}"
    path.unlink()
    return f"  removed empty {path}"


def _strip_jcm_hooks(data: dict[str, Any]) -> list[str]:
    """Walk settings.json hooks and drop any rule whose command mentions jcodemunch-mcp.

    Returns the names of events that lost rules (for status reporting).
    Empty events and an empty top-level `hooks` key are also pruned.
    """
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return []

    touched: list[str] = []
    for event_name in list(hooks.keys()):
        rules = hooks[event_name]
        if not isinstance(rules, list):
            continue
        kept_rules = []
        dropped = False
        for rule in rules:
            cmds = [h.get("command", "") for h in rule.get("hooks", []) if isinstance(h, dict)]
            if any("jcodemunch-mcp" in cmd for cmd in cmds):
                dropped = True
                continue
            kept_rules.append(rule)
        if dropped:
            touched.append(event_name)
        if kept_rules:
            hooks[event_name] = kept_rules
        else:
            del hooks[event_name]

    if not hooks:
        data.pop("hooks", None)
    return touched


def _guidance_subcommands() -> "set[str]":
    subs: set[str] = set()
    for rules in _guidance_hooks().values():
        for rule in rules:
            subs |= _rule_subs(rule)
    return subs


def _strip_guidance_hooks(data: dict[str, Any]) -> list[str]:
    """Drop only the jcm guidance hook entries (``_guidance_hooks``).

    A user's own hook in the same rule stays, and so does every silent jcm
    hook. A rule left with no hooks, an event left with no rules and an empty
    top-level ``hooks`` are pruned. Returns the events that lost an entry.
    """
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return []
    targets = _guidance_subcommands()
    touched: list[str] = []
    for event_name in list(hooks.keys()):
        rules = hooks[event_name]
        if not isinstance(rules, list):
            continue
        kept_rules = []
        for rule in rules:
            if not isinstance(rule, dict):
                kept_rules.append(rule)
                continue
            entries = rule.get("hooks", [])
            kept = [
                h for h in entries
                if not (isinstance(h, dict) and _extract_jcm_subcommand(h.get("command", "") or "") in targets)
            ]
            if len(kept) != len(entries) and event_name not in touched:
                touched.append(event_name)
            if kept:
                rule["hooks"] = kept
                kept_rules.append(rule)
        if kept_rules:
            hooks[event_name] = kept_rules
        else:
            del hooks[event_name]
    if not hooks:
        data.pop("hooks", None)
    # `--strict` only strengthens the PreToolUse advice hook; with that hook
    # gone the setting governs nothing, so it leaves with it.
    env = data.get("env")
    if "PreToolUse" in touched and isinstance(env, dict) and env.get("JCODEMUNCH_ENFORCE") == "strict":
        del env["JCODEMUNCH_ENFORCE"]
        if not env:
            data.pop("env", None)
    return touched


REMOVE_GUIDANCE_COMMAND = "jcodemunch-mcp init --remove-guidance"

# Asking for the tool by name is what gets an agent to use it; a default
# install adds no instructions that would ask on the user's behalf.
ASK_BY_NAME_LINE = (
    'Tip: ask your agent to use jcodemunch by name ("use jcodemunch to find '
    'where X is handled").'
)


def _policy_targets() -> "list[tuple[str, Path]]":
    """Every file a policy paste can live in, by its install-status label."""
    return [
        ("claude_md_global", _claude_md_path("global")),
        ("claude_md_project", _claude_md_path("project")),
        ("cursor_rules", _cursor_rules_path()),
        ("windsurf_rules", _windsurf_rules_path()),
        ("agents_md", Path.cwd() / "AGENTS.md"),
    ]


def guidance_leftovers() -> dict[str, list[str]]:
    """The model-facing hooks and policy blocks this install still carries.

    Read-only. ``hooks`` lists settings.json events running a guidance hook;
    ``policies`` lists the policy files (by install-status label) holding a
    jcodemunch policy block. Both empty means a light install.
    """
    path = _settings_json_path()
    try:
        data = _read_json(path)
        _hooks_table(data, path)
    except ConfigUnreadable:
        data = {}  # read only: an unreadable file holds nothing we can name
    targets = _guidance_subcommands()
    events: list[str] = []
    for event_name, rules in (data.get("hooks") or {}).items():
        if isinstance(rules, list) and any(
            isinstance(r, dict) and (_rule_subs(r) & targets) for r in rules
        ):
            events.append(event_name)
    policies = [label for label, p in _policy_targets() if _has_policy(p)]
    # The same file can be both labels (a project run from the home directory).
    return {"hooks": sorted(events), "policies": policies}


def _leftovers_offer_lines(left: dict[str, list[str]]) -> list[str]:
    """What init prints when an install still carries guidance, or nothing."""
    parts = []
    if left["hooks"]:
        parts.append("model-facing hooks (" + ", ".join(left["hooks"]) + ")")
    if left["policies"]:
        parts.append("policy blocks (" + ", ".join(left["policies"]) + ")")
    if not parts:
        return []
    return [
        "  This install still has " + " and ".join(parts) + ".",
        "  A default install no longer adds these: they put text in front of the model",
        "  on every turn they fire. Nothing was removed. To remove them, with backups:",
        f"    {REMOVE_GUIDANCE_COMMAND}",
    ]


def remove_guidance_lines(*, dry_run: bool = False, backup: bool = True) -> list[str]:
    """Remove the guidance hooks and every policy block; keep the silent hooks.

    Explicit only (`init --remove-guidance`): nothing calls this on a default
    run. Each changed file is backed up first unless ``backup`` is False.
    Returns the status lines.
    """
    lines: list[str] = []
    path = _settings_json_path()
    data = None
    if path.exists():
        try:
            data = _read_json(path)
            _hooks_table(data, path)
        except ConfigUnreadable as exc:
            lines.append(f"  Hooks:  {exc}")
    if data is not None:
        touched = _strip_guidance_hooks(data)
        if not touched:
            lines.append(f"  Hooks:  no model-facing hooks in {path}")
        elif dry_run:
            lines.append(f"  Hooks:  would remove {', '.join(touched)} guidance hooks from {path}")
        else:
            _write_json(path, data, backup=backup)
            lines.append(f"  Hooks:  removed {', '.join(touched)} guidance hooks from {path}")
    elif not path.exists():
        lines.append(f"  Hooks:  no settings at {path}")

    seen: set[Path] = set()
    for label, target in _policy_targets():
        resolved = target.resolve() if target.exists() else target
        if resolved in seen:
            continue
        seen.add(resolved)
        if label.startswith("claude_md"):
            msg = uninstall_claude_md(label.rsplit("_", 1)[1], dry_run=dry_run, backup=backup)
        elif label == "cursor_rules":
            if not _has_policy(target):
                continue
            msg = uninstall_cursor_rules(dry_run=dry_run, backup=backup)
        elif label == "windsurf_rules":
            msg = uninstall_windsurf_rules(dry_run=dry_run, backup=backup)
        else:
            msg = uninstall_agents_md(dry_run=dry_run, backup=backup)
        lines.append(f"  {label}:{msg}")
    return lines


def uninstall_hooks(*, dry_run: bool = False, backup: bool = True) -> str:
    """Reverse install_hooks + install_enforcement_hooks (single ~/.claude/settings.json)."""
    path = _settings_json_path()
    if not path.exists():
        return f"  no settings at {path}"
    try:
        data = _read_json(path)
        _hooks_table(data, path)
    except ConfigUnreadable as exc:
        return f"  {exc}"
    snapshot = json.dumps(data, sort_keys=True)
    touched = _strip_jcm_hooks(data)
    if not touched and json.dumps(data, sort_keys=True) == snapshot:
        return f"  no jcodemunch hooks in {path}"
    if dry_run:
        return f"  would strip jcodemunch hooks from {', '.join(touched)} in {path}"
    _write_json(path, data, backup=backup)
    return f"  stripped jcodemunch hooks from {', '.join(touched)} in {path}"


def uninstall_copilot_hooks(*, dry_run: bool = False, backup: bool = True) -> str:
    cwd = Path.cwd()
    hooks_path = cwd / ".github" / "hooks" / "hooks.json"
    if not hooks_path.exists():
        return f"  no hooks file at {hooks_path}"
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, ValueError, OSError):
        return f"  failed to parse {hooks_path}; skipped"
    hooks = data.get("hooks", {})
    pt = hooks.get("postToolUse", [])
    if not isinstance(pt, list):
        return f"  unexpected shape in {hooks_path}; skipped"
    kept = [r for r in pt if not _is_copilot_rule(r)]
    if len(kept) == len(pt):
        return f"  no jcodemunch Copilot hook in {hooks_path}"
    if dry_run:
        return f"  would remove jcodemunch Copilot hook from {hooks_path}"
    if backup:
        _backup_path(hooks_path).write_text(
            hooks_path.read_text(encoding="utf-8"), encoding="utf-8"
        )
    if kept:
        hooks["postToolUse"] = kept
    else:
        hooks.pop("postToolUse", None)
    if not hooks:
        data.pop("hooks", None)
    if data == {} or data == {"version": 1}:
        hooks_path.unlink()
        return f"  removed empty {hooks_path}"
    hooks_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return f"  removed jcodemunch Copilot hook from {hooks_path}"


# Map of friendly target names accepted by `jcm install <target>` /
# `jcm uninstall <target>`. Values are canonical MCPClient.name strings (where
# applicable). `all` is a sentinel meaning "every detected client".
_AGENT_ALIASES: dict[str, str] = {
    "claude-code": "Claude Code",
    "claude-desktop": "Claude Desktop",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
    "continue": "Continue",
    "all": "__all__",
}


def _resolve_target_client(target: str, detected: list[MCPClient]) -> Optional[MCPClient]:
    canonical = _AGENT_ALIASES.get(target.lower())
    if canonical is None:
        return None
    if canonical == "__all__":
        return None
    for c in detected:
        if c.name == canonical:
            return c
    return None


def run_uninstall(
    *,
    target: Optional[str] = None,
    claude_md: bool = True,
    cursor_rules: bool = True,
    windsurf_rules: bool = True,
    agents_md: bool = True,
    hooks: bool = True,
    copilot_hooks: bool = True,
    cursor_hooks: bool = True,
    skills: bool = True,
    claude_md_scope: str = "global",
    dry_run: bool = False,
    no_backup: bool = False,
    yes: bool = False,
    git_hook: bool = True,
) -> int:
    """Reverse a prior `init` run. Returns exit code (0 = success)."""
    backup = not no_backup

    if dry_run:
        print("\njCodeMunch uninstall -- DRY RUN (no changes will be made)\n")
    else:
        print("\njCodeMunch uninstall\n")

    detected = _detect_clients()
    if target and target.lower() not in _AGENT_ALIASES:
        print(f"Unknown target: {target}")
        print(f"Valid targets: {', '.join(sorted(_AGENT_ALIASES))}")
        return 2

    # ---- MCP client config ----
    if target:
        if target.lower() == "all":
            client_targets = detected
        else:
            resolved = _resolve_target_client(target, detected)
            client_targets = [resolved] if resolved else []
            if not resolved:
                print(f"  {target}: not detected on this machine")
    else:
        client_targets = detected

    for client in client_targets:
        msg = unconfigure_client(client, backup=backup, dry_run=dry_run)
        print(f"  {client.name}:{msg}")

    # When uninstalling a single client, we leave the file-system policies and
    # hooks alone unless the caller explicitly asks otherwise. Match the
    # symmetry of `install` which writes them only when the relevant client is
    # selected.
    scoped_to_one = bool(target) and target.lower() != "all"

    if claude_md and (not scoped_to_one or target.lower() in {"claude-code", "claude-desktop"}):
        for scope in ("global", "project"):
            msg = uninstall_claude_md(scope, dry_run=dry_run, backup=backup)
            print(f"  CLAUDE.md ({scope}):{msg}")

    if cursor_rules and (not scoped_to_one or target.lower() == "cursor"):
        msg = uninstall_cursor_rules(dry_run=dry_run, backup=backup)
        print(f"  Cursor rules:{msg}")

    if windsurf_rules and (not scoped_to_one or target.lower() == "windsurf"):
        msg = uninstall_windsurf_rules(dry_run=dry_run, backup=backup)
        print(f"  Windsurf rules:{msg}")

    if agents_md and not scoped_to_one:
        msg = uninstall_agents_md(dry_run=dry_run, backup=backup)
        print(f"  AGENTS.md:{msg}")

    if hooks and not scoped_to_one:
        msg = uninstall_hooks(dry_run=dry_run, backup=backup)
        print(f"  Hooks:{msg}")

    if copilot_hooks and not scoped_to_one:
        msg = uninstall_copilot_hooks(dry_run=dry_run, backup=backup)
        print(f"  Copilot hooks:{msg}")

    if cursor_hooks and (not scoped_to_one or (target or "").lower() == "cursor"):
        msg = uninstall_cursor_hooks(dry_run=dry_run, backup=backup)
        print(f"  Cursor hooks:{msg}")

    if git_hook and not scoped_to_one:
        from . import git_hook as _git_hook
        msg = _git_hook.uninstall_post_checkout(os.getcwd(), dry_run=dry_run, backup=backup)
        print(f"  Git hook:{msg}")

    if skills and not scoped_to_one:
        from .skills import uninstall_claude_skill
        for scope in ("global", "project"):
            msg = uninstall_claude_skill(scope=scope, dry_run=dry_run, backup=backup)
            print(f"  Claude Skill ({scope}):{msg}")

    print()
    if dry_run:
        print("Dry run complete -- no changes were made.")
    else:
        print("Done.")
    print()
    return 0


# ---------------------------------------------------------------------------
# Status — read-only inspection of current install state
# ---------------------------------------------------------------------------

def _running_source_drift() -> dict[str, Any]:
    """Is the code we are RUNNING the code in the tree it came from?

    ⚠⚠ Measured 2026-08-29: this box ran **1.108.293 against a 1.108.307 tree
    -- fourteen releases and six days** -- because jcodemunch was installed as a
    regular (copied) distribution and nothing ever reinstalled it. We develop
    jcodemunch using jcodemunch, so every tool call in that window exercised
    six-day-old code, and the verification path quietly routed AROUND the
    product: fixes were checked with `PYTHONPATH=src` instead of through the
    server.

    ⚠⚠ **`verify_package_integrity()` cannot see this and is not meant to.** It
    asks whether the running module belongs to the OFFICIAL distribution -- a
    supply-chain question -- and would certify a fourteen-release-old official
    install without complaint. Ownership and freshness are different properties.

    ⚠⚠ **CODE FRESHNESS AND METADATA FRESHNESS ARE ALSO DIFFERENT PROPERTIES,
    and conflating them got this check backwards in BOTH directions
    (2026-08-31).** `__version__` comes from `importlib.metadata`, frozen in
    `.dist-info` at install time; it is NOT read from the tree. So:

    * On an **editable** install the module is imported straight from the tree,
      so a new process ALWAYS loads current code -- yet the version comparison
      differs after every bump and reported `drifted: True` permanently. A
      warning that is always on, whose stated remedy (`pip install -e .`) does
      not change which code runs, is one people learn to scroll past -- and this
      is the check written to stop a fourteen-release drift going unnoticed.
      Proven by touching a source file and re-running: **the verdict does not
      move, because nothing here reads a source file or a timestamp.**
    * On a **copied** install -- the 2026-08-29 incident's actual shape -- there
      was no `pyproject.toml` above site-packages, so it returned UNKNOWN. **It
      could not detect the very case it was written for.**

    Metadata staleness is real and is reported separately as `metadata_stale`:
    `server = Server("jcodemunch-mcp", version=__version__)`, so a stale number
    is what `serverInfo` hands the MCP host.

    ⚠ Tri-state throughout. `drifted: None` means COULD NOT ESTABLISH and is
    never `False`: reporting "not drifted" for a comparison we could not make is
    the exact defect this project keeps finding in its own instruments.

    ⚠ A copied install's tree is recovered from `direct_url.json` (PEP 610),
    which records the local directory a `pip install .` came from. A wheel off
    PyPI has no local tree and stays UNKNOWN -- honestly, since "newer than the
    tree" is not a question that exists for it.
    """
    from .. import __version__ as _running

    out: dict[str, Any] = {
        "running_version": _running,
        "tree_version": None,
        "tree_path": None,
        "editable": None,
        "drifted": None,
        "metadata_stale": None,
        "reason": None,
    }

    if not _running or _running == "unknown":
        out["reason"] = "running version is unknown (source checkout without metadata)"
        return out

    try:
        module_file = Path(_module_file_of("jcodemunch_mcp"))
    except Exception:  # noqa: BLE001 - any import/attr failure is UNKNOWN
        out["reason"] = "could not locate the running module"
        return out

    # A tree layout is <root>/src/jcodemunch_mcp/__init__.py. When the module
    # sits in site-packages instead, PEP 610 may still name the directory it was
    # installed FROM -- which is what makes the copied-install case detectable.
    # ⚠⚠ Routes through `install_layout`, the ONE authority for this question.
    # It had three readers with three answers before the extraction; the `src`
    # component and the reason it is required live there, not here.
    from ..install_layout import is_source_layout

    root = module_file.parent.parent.parent
    code_is_tree = is_source_layout(module_file)
    if not code_is_tree:
        root = _recorded_source_dir() or root

    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        out["editable"] = False
        out["reason"] = (
            "installed copy with no recorded source directory -- nothing to "
            "compare against. Reinstall from your checkout to make freshness "
            "checkable, or treat the published version as the source of truth."
        )
        return out

    out["editable"] = code_is_tree
    out["tree_path"] = str(root)
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        out["reason"] = f"could not read {pyproject}"
        return out

    m = re.search(r"""(?m)^version\s*=\s*["']([^"']+)["']""", text)
    if not m:
        out["reason"] = "no version found in pyproject.toml"
        return out

    out["tree_version"] = m.group(1)
    out["metadata_stale"] = out["tree_version"] != _running

    if code_is_tree:
        # ⚠⚠ The module IS the tree, so a NEW process cannot load stale code.
        # This is measured, not assumed: the loaded __file__ lives under root.
        out["drifted"] = False
        if out["metadata_stale"]:
            out["reason"] = (
                f"editable install -- the CODE is the tree, so a new process "
                f"runs {out['tree_version']}. The RECORDED version is still "
                f"{_running}, and that is what `serverInfo` reports to your MCP "
                f"host; `pip install -e .` refreshes the number and does not "
                f"change which code runs. A server started before your last "
                f"edit is still serving what it loaded -- RESTART MCP clients to "
                f"pick up code changes."
            )
        return out

    # Copied install with a known source directory: the copy is only as new as
    # its last install, so here the version gap IS a code gap.
    out["drifted"] = out["metadata_stale"]
    if out["drifted"]:
        out["reason"] = (
            f"running {_running} from a copy of a tree that says "
            f"{out['tree_version']} -- reinstall (`pip install -e .`) and "
            f"RESTART the MCP clients; a running server keeps serving what it "
            f"loaded at startup"
        )
    return out


def _recorded_source_dir() -> "Optional[Path]":
    """The local directory this distribution was installed FROM (PEP 610).

    ⚠ Returns None for anything without a local `file://` origin -- a PyPI
    wheel has no tree, and inventing one would manufacture a comparison.
    """
    try:
        import json
        from importlib.metadata import distribution
        from urllib.parse import unquote, urlparse

        raw = distribution("jcodemunch-mcp").read_text("direct_url.json")
        if not raw:
            return None
        url = json.loads(raw).get("url") or ""
        if not url.startswith("file://"):
            return None
        path = Path(unquote(urlparse(url).path).lstrip("/"))
        return path if path.is_dir() else None
    except Exception:  # noqa: BLE001 - absent metadata is UNKNOWN, not an error
        logger.debug("no recorded source directory", exc_info=True)
        return None


def _module_file_of(name: str) -> str:
    """The on-disk file backing an imported module. Split out so the drift
    check can be tested without importing the package under a fake path."""
    import importlib
    return importlib.import_module(name).__file__ or ""


def install_status() -> dict[str, Any]:
    """Read current state of every install target.

    Returns a dict with sub-blocks for clients / policies / hooks. Designed for
    JSON consumption (CI, dashboards) and pretty-printing by `print_status`.
    All checks are read-only.
    """
    report: dict[str, Any] = {
        "clients": [],
        "policies": {},
        "hooks": {},
    }

    for client in _detect_clients():
        entry: dict[str, Any] = {
            "name": client.name,
            "method": client.method,
            "config_path": str(client.config_path) if client.config_path else None,
            "configured": False,
        }
        if client.method == "json_patch" and client.config_path:
            try:
                data = _read_json(client.config_path)
                entry["configured"] = "jcodemunch" in (
                    _object_or_none(data, "mcpServers", client.config_path) or {}
                )
            except ConfigUnreadable as exc:
                entry["configured"] = None  # unknown, never "not configured"
                entry["unreadable"] = exc.reason
        elif client.method == "cli":
            claude = _claude_cli_exe()
            if not claude:
                entry["configured"] = False
            else:
                try:
                    result = subprocess.run(
                        [claude, "mcp", "list"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                    )
                    # Launcher-agnostic: matches the server name in `mcp list`
                    # output regardless of how it's launched (uvx jcodemunch-mcp,
                    # the jmunch-mcp multiplexer, a venv path, ...).
                    entry["configured"] = (
                        result.returncode == 0
                        and "jcodemunch" in (result.stdout or "")
                    )
                except (FileNotFoundError, subprocess.TimeoutExpired):
                    entry["configured"] = False
        report["clients"].append(entry)

    # File-based policies
    for label, path in (
        ("claude_md_global", _claude_md_path("global")),
        ("claude_md_project", _claude_md_path("project")),
        ("cursor_rules", _cursor_rules_path()),
        ("windsurf_rules", _windsurf_rules_path()),
        ("agents_md", Path.cwd() / "AGENTS.md"),
    ):
        report["policies"][label] = {
            "path": str(path),
            "present": _has_policy(path),
        }

    # Hooks in ~/.claude/settings.json
    settings_path = _settings_json_path()
    settings_unreadable = None
    try:
        settings_data = _read_json(settings_path)
        _hooks_table(settings_data, settings_path)
    except ConfigUnreadable as exc:
        settings_data = {}
        settings_unreadable = exc.reason
    jcm_events: list[str] = []
    for event_name, rules in (settings_data.get("hooks") or {}).items():
        if not isinstance(rules, list):
            continue
        for rule in rules:
            cmds = [h.get("command", "") for h in rule.get("hooks", []) if isinstance(h, dict)]
            if any("jcodemunch-mcp" in cmd for cmd in cmds):
                jcm_events.append(event_name)
                break
    report["hooks"]["claude_settings"] = {
        "path": str(settings_path),
        # None when the file could not be read: unknown, never "no hooks".
        "events_with_jcm_rules": None if settings_unreadable else jcm_events,
    }
    if settings_unreadable:
        report["hooks"]["claude_settings"]["unreadable"] = settings_unreadable

    # What a light install would not have (offer, never apply).
    _left = guidance_leftovers()
    _guidance: dict[str, Any] = dict(_left)
    if _left["hooks"] or _left["policies"]:
        _guidance["remove_with"] = REMOVE_GUIDANCE_COMMAND
    report["guidance"] = _guidance

    # Copilot hooks
    copilot_path = Path.cwd() / ".github" / "hooks" / "hooks.json"
    copilot_present = False
    if copilot_path.exists():
        try:
            cdata = json.loads(copilot_path.read_text(encoding="utf-8"))
            for r in (cdata.get("hooks") or {}).get("postToolUse", []) or []:
                if isinstance(r, dict) and _is_copilot_rule(r):
                    copilot_present = True
                    break
        except (json.JSONDecodeError, ValueError, OSError):
            pass
    report["hooks"]["copilot"] = {
        "path": str(copilot_path),
        "present": copilot_present,
    }

    # Claude Agent Skill bundle (v1.107.0) — per-scope presence
    from .skills import skill_status as _skill_status
    report["skills"] = {
        "global": _skill_status("global"),
        "project": _skill_status("project"),
    }

    # ⚠ Freshness of the RUNNING code against its own tree (2026-08-29). The
    #   release checklist has eight steps and none of them touch the dev box,
    #   so this is the only place the drift can surface.
    report["source_drift"] = _running_source_drift()
    # #1435: which running servers serve older code than is installed now.
    try:
        from ..storage.process_registry import serving_report

        report["servers"] = serving_report(os.environ.get("CODE_INDEX_PATH"))
    except Exception:
        logger.debug("servers block unreadable for install-status", exc_info=True)
        report["servers"] = None
    try:
        from ..parser import grammar_pack
        # #608: the check a user runs after `pip install -U tree-sitter-language-pack`
        # shows the consequence (grammars fetched over the network, missing languages).
        report["grammar_pack"] = grammar_pack.notice() or {
            "generation": grammar_pack.generation(), "version": grammar_pack.pack_version(),
        }
    except Exception:
        logger.debug("grammar pack block unreadable for install-status", exc_info=True)
        report["grammar_pack"] = {"generation": "absent", "version": None}

    # Existing installs keep the tool_surface they were created with, because
    # upgrade_config cannot back-inject that key -- so this is one of only two
    # places the choice can ever be re-offered. Advisory; omitted when clean.
    report["surface_offer"] = _surface_offer_block()

    return report


def _surface_offer_block() -> Optional[dict[str, Any]]:
    """The priced surface offer, or None when there is nothing to offer.

    Lazy import: ``..server`` is heavy and ``cli.policy`` already reaches it
    this way. It routes through ``_tool_surface_stats``, never a local count --
    the offer must be priced by what ``list_tools`` publishes.
    """
    try:
        from ..server import _tool_surface_stats

        return _tool_surface_stats().get("surface_offer")
    except Exception:
        logger.debug("surface offer unavailable", exc_info=True)
        return None


def print_status(report: Optional[dict[str, Any]] = None, *, as_json: bool = False) -> None:
    """Pretty-print install_status() or emit it as JSON."""
    report = report if report is not None else install_status()
    if as_json:
        print(json.dumps(report, indent=2))
        return

    print("\njCodeMunch install status\n")
    print("Clients:")
    if not report["clients"]:
        print("  (none detected)")
    for c in report["clients"]:
        flag = "[?]" if c.get("unreadable") else ("[x]" if c["configured"] else "[ ]")
        loc = c["config_path"] or "via CLI"
        print(f"  {flag} {c['name']}  ({loc})")
        if c.get("unreadable"):
            print(f"      {c['unreadable']}; init will not change it until it is fixed")

    print("\nPolicies:")
    for label, info in report["policies"].items():
        flag = "[x]" if info["present"] else "[ ]"
        print(f"  {flag} {label}  ({info['path']})")

    print("\nHooks:")
    cs = report["hooks"]["claude_settings"]
    events = cs.get("events_with_jcm_rules") or []
    if cs.get("unreadable"):
        flag, detail = "[?]", f"{cs['unreadable']}; init will not change it until it is fixed"
    else:
        flag = "[x]" if events else "[ ]"
        detail = ", ".join(events) if events else "no jcodemunch rules"
    print(f"  {flag} Claude settings.json  ({detail})")
    cp = report["hooks"]["copilot"]
    flag = "[x]" if cp["present"] else "[ ]"
    print(f"  {flag} Copilot hooks  ({cp['path']})")

    g = report.get("guidance") or {}
    if g.get("remove_with"):
        print("\nModel-facing extras (a default install no longer adds these):")
        for line in _leftovers_offer_lines({"hooks": g.get("hooks", []), "policies": g.get("policies", [])}):
            print(line)

    if "skills" in report:
        print("\nClaude Agent Skill (v1.107.0):")
        for scope in ("global", "project"):
            info = report["skills"].get(scope, {})
            flag = "[x]" if info.get("present") else "[ ]"
            print(f"  {flag} {scope}  ({info.get('path', '')})")

    pack = report.get("grammar_pack") or {}
    if pack.get("generation") in ("download", "absent"):
        from ..parser import grammar_pack as _gp
        print("\nGrammar pack:")
        for line in _gp.warnings_for(pack):
            print(f"  [!] {line}")

    drift = report.get("source_drift") or {}
    if drift.get("drifted") is True:
        print("\nRunning code:")
        print(f"  [!] STALE - running {drift['running_version']}, "
              f"tree is {drift['tree_version']}")
        print(f"      {drift.get('reason', '')}")
    elif drift.get("drifted") is False and drift.get("metadata_stale") is True:
        # ⚠ NOT "STALE": the code is current. What is behind is the RECORDED
        # version, which `serverInfo` reports to the MCP host. Rendering this
        # as STALE is what made the row fire on every editable install forever,
        # under a remedy that does not change which code runs.
        print("\nRunning code:")
        print(f"  [ok] code is current (editable) - reported version "
              f"{drift['running_version']}, tree is {drift['tree_version']}")
        print(f"      {drift.get('reason', '')}")
    elif drift.get("drifted") is None and drift.get("reason"):
        # ⚠ UNKNOWN is reported, never silently rendered as fresh.
        print("\nRunning code:")
        print(f"  [?] {drift['reason']}")

    servers = report.get("servers")
    if servers and servers.get("servers"):
        _print_servers(servers)

    offer = report.get("surface_offer")
    if offer:
        from ..surface_offer import render_offer_lines

        print()
        for line in render_offer_lines(offer):
            print(line)
    print()


def _print_servers(block: dict[str, Any]) -> None:
    """Running servers and whether each needs a restart (#1435). Report only."""
    build = block.get("installed_build")
    built = f", build {build}" if build else ""
    print(f"\nRunning servers (installed {block.get('installed_version')}{built}):")
    for s in block.get("servers") or []:
        who = (
            f"pid {s.get('pid')} ({s.get('client_id')}, {s.get('transport')}, "
            f"recorded {s.get('version')}"
            + (f", build {s['build']}" if s.get("build") else "")
            + ")"
        )
        verdict = s.get("restart_required")
        if verdict is True:
            print(f"  [!] RESTART REQUIRED {who}: {s.get('reason', '')}")
        elif verdict is False:
            print(f"  [ok] {who}: {s.get('reason', '')}")
        else:
            # UNKNOWN is shown as unknown, never as current.
            print(f"  [?] {who}: {s.get('reason', '')}")
    if block.get("restart_required"):
        print(
            "      Restart those through their MCP client or service manager; "
            "this command stops nothing."
        )


def list_targets() -> None:
    """Print the set of valid `install <target>` / `uninstall <target>` names."""
    print("\nAvailable install targets:\n")
    for alias in sorted(_AGENT_ALIASES):
        if alias == "all":
            print(f"  {alias:<16}  every detected MCP client")
        else:
            canonical = _AGENT_ALIASES[alias]
            print(f"  {alias:<16}  {canonical}")
    print()
