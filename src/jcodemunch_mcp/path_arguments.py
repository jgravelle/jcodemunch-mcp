"""One place that turns the path a caller wrote into the path the index holds.

The index names a file by one text: relative to the project, `/` between the
parts. `./pkg/gen.py`, `pkg/x/../gen.py`, `pkg\\gen.py` and the file's full path
name the same file, and each tool compared the text as it came: some said "not
found", `find_importers` said nothing imports it (#1807).

The dispatcher calls `respell` for every tool before the tool runs, so a tool
added later needs nothing but a parameter name listed here.
`tests/test_path_arguments.py` reads the published schemas and fails on a path
parameter that is in no list.

⚠⚠ What the caller wrote wins. A path is changed only when nothing in the index
answers to it as written and something answers to the other form: on Linux
`a\\b.py` can be a file's real name.
⚠ Text only. Nothing here asks the disk or follows a link, so a path that names
another computer is never opened to find out what it is.
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable, Iterable, Optional

#: Parameters that name one indexed file, or a list of them. `target` may also
#: be a symbol id (`get_churn_rate`); one is never an indexed file, so it stays.
FILES = frozenset({"file_path", "file_paths", "file", "module_path", "target"})
#: Parameters that name a folder; `scope` may also be a glob (`_answers`).
FOLDERS = frozenset({"path_prefix", "scope_path", "source_path", "target_path", "scope"})
#: Parameters that are a glob and never a folder's name.
PATTERNS = frozenset({"file_pattern"})
#: Parameters that name a file the call is about to create.
NEW_FILES = frozenset({"new_file"})
#: The parameter that names the project a path belongs to, where it is not `repo`.
_REPO_OF = {"source_path": "source_repo", "target_path": "target_repo"}
#: Tools that take paths on disk under one of the names above.
#: `register_edit` hands them to `index_file`, and finds the indexed form itself;
#: `get_project_intel` reads the folder, which may hold no indexed file.
ON_DISK = frozenset({"register_edit", "get_project_intel"})

#: Tools whose own answer says that the pattern matched no file.
_SAYS_SO_ITSELF = frozenset({"search_text"})

_DRIVE = re.compile(r"[A-Za-z]:")
#: What Windows puts before a full path to lift its length limit.
_LONG_PATH = re.compile(r"//[?.]/(?=[A-Za-z]:)")


def in_project(path: str, root: str = "") -> Optional[str]:
    """*path* relative to the project, or None where the text leaves it.

    ``""`` is the project folder itself. A full path counts when it starts with
    *root*, compared as this system compares names.
    """
    text = _LONG_PATH.sub("", path.replace("\\", "/"), count=1)
    # A doubled separator is one; two at the start name another computer.
    text = text[:1] + re.sub("//+", "/", text[1:])
    if text.startswith("/") or _DRIVE.match(text):
        base = root.replace("\\", "/").rstrip("/")
        if not base or os.path.normcase(text[: len(base) + 1].rstrip("/")) != os.path.normcase(base):
            return None
        if len(text) > len(base) and text[len(base)] != "/":
            return None
        text = text[len(base) :]
    parts: list[str] = []
    for part in text.split("/"):
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part not in ("", "."):
            parts.append(part)
    return "/".join(parts)


def _answers(files: Iterable[str], key: str, text: str) -> bool:
    """Whether the tools find a file with *text* in *key*: each kind of parameter by the tools' own rule."""
    from .path_glob import any_match, in_scope

    if key in PATTERNS:
        return any_match(files, text)
    if key == "scope":
        return any(in_scope(f, text) for f in files)
    if key == "path_prefix":  # any start of a path, `pk` as well
        return any(f.startswith(text) for f in files)
    folder = text.rstrip("/")
    return any(f == folder or f.startswith(folder + "/") for f in files)


def _holds(index: Any, path: str) -> bool:
    """Whether the index has something to say about *path*: it holds it, or left it out for its size."""
    from .retrieval.verdict import WITHHELD_FILES_KEY

    left_out = (getattr(index, "coverage", None) or {}).get(WITHHELD_FILES_KEY)
    return index.has_source_file(path) or (isinstance(left_out, dict) and path in left_out)


def _written(arguments: dict) -> list[tuple[str, str]]:
    """Each (parameter, path) in *arguments* that this module may change."""
    out = []
    for key in (FILES | FOLDERS | PATTERNS | NEW_FILES) & arguments.keys():
        value = arguments[key]
        out += [(key, v) for v in (value if isinstance(value, list) else [value]) if isinstance(v, str) and v]
    return out


def respell(tool: str, arguments: dict, index_of: Callable[[str], Any]) -> dict:
    """*arguments* with each path as the index holds it. The caller's dict is not changed.

    *index_of* loads a project's index, or gives None. An ordinary path is
    settled by its text, and no index is loaded for it.
    """
    if tool in ON_DISK:
        return arguments
    changed: dict[tuple[str, str], str] = {}
    for key, path in _written(arguments):
        if in_project(path) == (path.removesuffix("/") if key in FOLDERS else path):
            continue
        repo = arguments.get(_REPO_OF.get(key, "repo"))
        index = index_of(repo) if isinstance(repo, str) and repo else None
        if index is None:
            continue
        form = in_project(path, getattr(index, "source_root", "") or "")
        if form is None or form == path:
            continue
        if key in PATTERNS:
            # Nothing under the project matches a full path or a `..`, so the
            # other form is right whether or not it matches a file.
            # ⚠ Not a name alone: `path_glob` reads `gen.py` as "in any folder",
            # and the caller named the one at the top.
            # A `..` inside braces belongs to one alternative, so it is not resolved.
            if "/" not in form or re.search(r"\{[^}]*\.\.", path):
                continue
        elif key in FOLDERS:
            # `.` is the project folder, also where a file's name starts with a dot.
            files = index.source_files
            if form and (_answers(files, key, path) or not _answers(files, key, form)):
                continue
            if key == "scope" and form and "/" not in form and not any(f.startswith(form + "/") for f in files):
                continue  # no folder has this name: a file at the top, or a pattern, as above
            if form and path[-1] in "/\\":
                form += "/"  # `pkg/` is not `pkg2/`, and `get_file_tree` reads only the start
        elif _holds(index, path) or not form or not (key in NEW_FILES or _holds(index, form)):
            continue
        changed[key, path] = form
    if not changed:
        return arguments
    out = dict(arguments)
    for key in {k for k, _ in changed}:
        value = arguments[key]
        out[key] = (
            [changed.get((key, v), v) if isinstance(v, str) else v for v in value]
            if isinstance(value, list)
            else changed[key, value]
        )
    return out


def folders_not_found(tool: str, arguments: dict, index_of: Callable[[str], Any]) -> list[str]:
    """One sentence for each folder or pattern in *arguments* that no indexed file answers to."""
    out = []
    for key, path in _written(arguments) if tool not in ON_DISK else ():
        if key not in FOLDERS and (key not in PATTERNS or tool in _SAYS_SO_ITSELF):
            continue
        repo = arguments.get(_REPO_OF.get(key, "repo"))
        index = index_of(repo) if isinstance(repo, str) and repo else None
        if index is not None and index.source_files and not _answers(index.source_files, key, path):
            said = f"No indexed file {'matches' if key in PATTERNS else 'is under'} {key} {path!r}."
            if key in (*PATTERNS, "scope") and in_project(path) != path.removesuffix("/"):
                said += " Write it relative to the project."
            out.append(said)
    return sorted(out)
