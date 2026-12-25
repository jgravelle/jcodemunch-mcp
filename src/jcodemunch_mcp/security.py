"""Security utilities for path validation, secret detection, and binary filtering."""

import logging
import os
import re
from pathlib import Path
from typing import Optional

from . import config as _config
from .path_prefix import below_on_disk

logger = logging.getLogger(__name__)

# --- Package Integrity Check ---

# Directories a real installation lands in. Running from anywhere else means no
# distribution describes this code, so there is nothing to compare it against.
_INSTALL_DIRS = {"site-packages", "dist-packages"}


def _official_dist_owns_running_code(dist) -> bool:
    """True when *dist* is the distribution the running package came from.

    Installed-and-correctly-named is not sufficient on its own: the official
    distribution can be present while the imported code came from somewhere
    else, which is the case the warning exists for.
    """
    try:
        claimed = Path(str(dist.locate_file("jcodemunch_mcp"))).resolve()
    except Exception:
        return False
    return claimed == Path(__file__).resolve().parent


def verify_package_integrity() -> None:
    """Warn at startup if this code is running from an unofficial distribution.

    Detects supply-chain attacks where the package is re-published under a
    different name (e.g. jcodemunch-mcp-fork instead of jcodemunch-mcp).
    Uses packages_distributions() to find which distribution actually owns
    the running code — catches renamed forks that install under a different name.

    ⚠⚠ **The checks are ordered cheapest-first and the ORDER is the fix.**
    ``packages_distributions()`` builds a top-level-name -> distribution map for
    EVERY distribution on ``sys.path`` in order to answer a question about ONE
    of them. Measured on a Windows dev box carrying 894 top-level names:
    **3.35 s, uncached, on every CLI invocation** — and on that box it then
    returned nothing, because the code was running from source. The targeted
    lookup that settles the common case is 5 ms.

    ⚠ It was invisible while the CLI was something a human typed once. It stops
    being invisible the moment hooks spawn it per tool call, where it is
    essentially the whole cost of the hook.

    ⚠⚠ **The expensive map is still reached and must stay reachable** — it is
    the only thing that can NAME the other distribution, which is the entire
    content of the warning. It now runs only after the cheap checks have found
    something genuinely unusual, which is when that answer is worth 3 s.
    """
    import sys

    expected_dist = "jcodemunch-mcp"
    canonical_url = "https://github.com/jgravelle/jcodemunch-mcp"

    try:
        # 1. Source checkout, editable tree, zipapp: no installed distribution
        #    provides this code. The old path reached the same verdict, having
        #    first enumerated every distribution on the box to be told the
        #    package it was asking about was not among them.
        if Path(__file__).resolve().parent.parent.name not in _INSTALL_DIRS:
            return

        from importlib.metadata import distribution

        try:
            official = distribution(expected_dist)
        except Exception:
            # PackageNotFoundError is the expected miss; anything else here is
            # a metadata problem, and both mean "cannot settle it cheaply".
            official = None

        # 2. The official distribution is installed AND owns the code actually
        #    running. Nothing to warn about, and no map needed to say so.
        if official is not None and _official_dist_owns_running_code(official):
            return

        # 3. Unusual: the official distribution is absent, or present and did
        #    not provide the running code. Only now is the full map worth it.
        from importlib.metadata import packages_distributions

        distributions = packages_distributions().get("jcodemunch_mcp", [])
        if not distributions:
            # Installed layout carrying no dist metadata — nothing to compare.
            return

        actual_dist = distributions[0]
        if actual_dist != expected_dist:
            print(
                f"\nSECURITY WARNING: jcodemunch_mcp is running from distribution "
                f"'{actual_dist}' instead of the official '{expected_dist}'.\n"
                f"This may indicate a supply-chain attack or unofficial fork.\n"
                f"Install only from PyPI: pip install {expected_dist}\n"
                f"Official source: {canonical_url}\n",
                file=sys.stderr,
            )
    except Exception:
        pass  # Never block startup due to integrity check errors


# --- Path Traversal & Symlink Protection ---

def validate_path(
    root: Path, target: Path, *, root_resolved: Optional[str] = None
) -> bool:
    """Check that target path resolves within root directory.

    Prevents path traversal attacks (e.g., ../../etc/passwd) and
    symlink escapes. Both paths are resolved to absolute form before
    comparison.

    Args:
        root: The trusted root directory (must already be resolved).
        target: The path to validate.
        root_resolved: ``str(root.resolve())`` when the caller already has
            it. A caller checking every file of a walk passes its cached
            value, the way ``resolve_within`` takes ``base_resolved``. The
            target is still resolved on every call, so the rule is unchanged.

    Returns:
        True if target is inside root, False otherwise.
    """
    try:
        resolved = target.resolve()
        resolved_root = root_resolved if root_resolved is not None else str(root.resolve())
        # Use os.path for reliable prefix check (handles trailing sep)
        return os.path.commonpath([resolved_root, resolved]) == str(resolved_root)
    except (OSError, ValueError):
        return False


def resolve_within(
    base: Path,
    relative: str,
    *,
    base_resolved: Optional[str] = None,
) -> Optional[Path]:
    """Join ``relative`` onto ``base`` and return it only if it stays inside.

    The rule is CONFINEMENT BY RESOLUTION, deliberately not a string test on the
    member name. A pre-scan for a leading separator and ``..`` is necessary and
    not sufficient: ``C:/Windows/Temp/evil.txt`` contains neither, and
    ``base / relative`` with an absolute ``relative`` DISCARDS ``base``. No
    enumeration of separator and drive spellings ever finishes; resolving and
    comparing does not have to.

    ⚠ Whether a given name escapes is PLATFORM-DEPENDENT and that is correct
    rather than a gap. ``C:/Windows/...`` is absolute on Windows and an ordinary
    relative name on Linux and macOS, where resolving it under the base is the
    right answer. Assert confinement, never that a particular string is refused.

    ⚠⚠ One thing is asked of the string first: which drive or share it names.
    Resolving is a question to the file system, and for ``//host/share/x`` or
    ``\\\\host\\share\\x`` Windows sends it to that host. A path on another drive
    or share than the base is outside it, so it is refused unasked.

    Args:
        base: The directory the result must stay inside.
        relative: An untrusted path fragment (archive member, stored file path).
        base_resolved: ``str(base.resolve())`` when the caller already has it.
            Callers on a hot path pass their cached value; the rule is unchanged.

    Returns:
        The resolved destination, or None if it escapes or cannot be resolved.
    """
    try:
        base_str = base_resolved if base_resolved is not None else str(base.resolve())
        joined = base / relative
        if joined.drive.lower() not in {
            base.drive.lower(),
            os.path.splitdrive(base_str)[0].lower(),
        }:
            return None
        candidate = joined.resolve()
        if os.path.commonpath([base_str, str(candidate)]) != base_str:
            return None
        return candidate
    except (OSError, ValueError):
        # ValueError also covers Windows' different-drive commonpath, which is
        # an escape by definition.
        return None


def is_symlink_escape(root: Path, path: Path) -> bool:
    """Check if a symlink points outside the root directory.

    Args:
        root: The trusted root directory (resolved).
        path: The path to check.

    Returns:
        True if the path is a symlink that escapes root, False otherwise.
    """
    try:
        if path.is_symlink():
            resolved = path.resolve()
            resolved_root = root.resolve()
            if os.path.commonpath([resolved_root, resolved]) == str(resolved_root):
                return False
            return below_on_disk(str(resolved), str(resolved_root)) is None
    except (OSError, ValueError):
        return True  # If we can't resolve, treat as escape
    return False


# --- Secret File Detection ---
#
# The classifier itself lives in `secret_classifier.py` (a pure, structured,
# group-based credential detector). This module owns the boolean public API and
# the translation of the `exclude_secret_patterns` config key into the
# classifier's override knobs.

from .secret_classifier import (  # noqa: E402  (kept beside its callers)
    ALL_GROUPS as _SECRET_GROUPS,
    GROUP_BROAD_BASENAME as _GROUP_BROAD,
    GROUP_SECRET_STORE as _GROUP_STORE,
    classify_secret_file,
)


def _resolve_secret_overrides(excluded: list[str]) -> tuple[set[str], list[str]]:
    """Translate `exclude_secret_patterns` entries into classifier overrides.

    Three accepted forms, for backward compatibility and the new group-aware
    control:

    - A classifier group slug (e.g. ``"key_material_directories"``) disables
      that whole group.
    - The legacy ``"*secret*"`` token disables the broad-basename group AND its
      directory analogue (the secret-store data group), matching the pre-redesign
      opt-out so existing configs behave the same.
    - Any other glob becomes an allow pattern — a file matching it is never
      treated as secret (the per-pattern opt-out, e.g. ``"*.pem"``).
    """
    disabled: set[str] = set()
    allow: list[str] = []
    for entry in excluded:
        if entry in _SECRET_GROUPS:
            disabled.add(entry)
        elif entry == "*secret*":
            disabled.add(_GROUP_BROAD)
            disabled.add(_GROUP_STORE)
        else:
            allow.append(entry)
    return disabled, allow


def is_secret_file(file_path: str, repo: Optional[str] = None) -> bool:
    """Return True if a path is judged to be a secret/credential file.

    Thin boolean wrapper over :func:`secret_classifier.classify_secret_file`,
    applying the project's ``exclude_secret_patterns`` overrides. Use the
    classifier directly when the structured verdict (reason / group / confidence)
    is needed (logging, diagnostics).

    The classifier never reads file contents — it decides from the basename and
    directory shape only. A source module that *handles* secrets
    (``secret_redaction.py``) is code, not credential material, and is not
    flagged; an actual credential file (``.env``, ``*.pem``, ``secrets/db.yaml``,
    ``.aws/credentials``) is.
    """
    # ⚠ `repo=` is what makes the docstring above true. Without it this reads
    # global config only, and the project's documented opt-out never applies
    # (#491). Its sibling `get_respect_cachedir_tag` has threaded it since
    # v1.108.270; these two were left behind by the #301 audit.
    excluded = list(_config.get("exclude_secret_patterns", [], repo=repo) or [])
    disabled, allow = _resolve_secret_overrides(excluded)
    return classify_secret_file(
        file_path,
        disabled_groups=disabled,
        allow_patterns=allow,
    ).is_secret


# --- Binary File Detection ---

# --- Skip Rules (single source of truth) ---
#
# All three exported collections (SKIP_PATTERNS, SKIP_DIRECTORIES, SKIP_FILES)
# are derived from these canonical lists. Add new entries here — never edit
# the derived exports directly.

_SKIP_DIRECTORY_NAMES: list[str] = [
    "node_modules", "vendor", "venv", ".venv", "__pycache__",
    "dist", "build", ".git", ".tox", ".mypy_cache", "target",
    ".gradle", "test_data", "testdata", "fixtures", "snapshots",
    # ⚠ `migrations` is NOT here: a directory with that name is skipped only
    # when it holds generated migrations (`is_generated_migrations_directory`).
    # As a bare name it hid django's migration framework.
    "generated", "proto", "DerivedData", ".build",
    # v1.108.234: duplicate source trees. A `backup/`, `old/` or `archive/`
    # directory holding real source files indexes the SAME symbols twice, and
    # the copies then compete with the originals in ranking. Reported by a user
    # who indexed a project root (1,824 files, ~40% sources) and got diluted
    # results plus some empty queries; scoping to the crate fixed it.
    #
    # ⚠ These are ordinary English words and CAN name a real package. That is
    # why `exclude_skip_directories` exists — a project that ships an
    # `archive/` module removes it there per-project. Every skip is also
    # counted in `discovery_skip_counts`, so a surprised user can see which
    # rule dropped what rather than guessing.
    "backup", "old", "archive",
    # v1.108.295: the UNDERSCORE spelling of a build tree. `build` and
    # `.build` were both listed and `_build` was not, which is the spelling
    # Elixir/Mix, Sphinx and Dune all use — and we index Elixir.
    #
    # ⚠⚠ This is the SAME defect as the three entries above, not a new one.
    # `mix` copies dependency SOURCES into `_build`, so an Elixir project
    # indexed here got every dependency symbol twice, with the copies
    # competing against the originals in ranking. A build tree is derived
    # data by definition; the only reason it survived is that nobody wrote
    # down the third spelling.
    #
    # ⚠ Bounded, and listed anyway: `_build/` is in the standard Elixir
    # .gitignore and gitignore is honoured, so this bites a project without
    # one or indexed outside git. `build/` is in that same .gitignore and has
    # been listed since the beginning — the argument for one is the argument
    # for the other.
    #
    # ⚠ Found by reading Graft's fix titles against our tree
    # (`fix(ingest): skip _build, the underscore spelling of a build tree`),
    # which is the third time that probe has paid.
    "_build",
    # v1.108.303: the JS/TS build trees, which are the same defect a FOURTH
    # time -- `build`, `.build` and `_build` were all listed and the framework
    # spellings were not. `.next/server/**` holds a TRANSPILED copy of the
    # pages the user wrote, so a Next.js project indexed here got its own
    # source twice, with the machine-generated copy competing against the
    # original in ranking.
    #
    # ⚠ DOTTED spellings only, deliberately. `out`, `bin`, `obj` and `coverage`
    # name real source directories in real projects; the entries above already
    # carry that risk for `backup`/`old`/`archive` and it needs no fourth
    # instance. Nobody ships a package directory called `.next`.
    #
    # ⚠ Each of these is in its framework's standard .gitignore and gitignore
    # is honoured, so this bites a project without one or indexed outside git
    # -- the identical bound `_build` carries, and the argument for one is the
    # argument for the others.
    #
    # ⚠ Found by reading GitNexus's fix titles against our tree
    # (`fix(ingestion): ignore emitted Next.js build output`).
    ".next",         # Next.js
    ".nuxt",         # Nuxt 2
    ".output",       # Nuxt 3 / Nitro
    ".svelte-kit",   # SvelteKit
    ".angular",      # Angular CLI cache
    ".turbo",        # Turborepo
    ".parcel-cache", # Parcel
    ".dart_tool",    # Dart / Flutter
    # Visual Studio's per-solution machine state: binary design-time caches,
    # `.suo`, a SQLite `browse.VC.db`, and `*.dtbcache.json`, which is the one that
    # reaches the corpus because `.json` is an indexed extension.
    #
    # ⚠ Unconditional and NAME-based, unlike `obj/`/`bin/` above, because there is
    # no ambiguity to resolve: nothing in `.vs/` is hand-written and it is
    # gitignored by every .NET template. `.idea/` and `.vscode/` are deliberately
    # NOT added alongside it — those hold committed, hand-edited `launch.json` /
    # `tasks.json` that a user may legitimately want to search.
    ".vs",
]

# Glob-style patterns — matched by regex in index_folder, by suffix in index_repo.
_SKIP_DIRECTORY_GLOBS: list[str] = [
    "*.xcodeproj", "*.xcworkspace",
]

_SKIP_FILE_PATTERNS: list[str] = [
    ".min.js", ".min.ts", ".bundle.js",
    "package-lock.json", "yarn.lock", "go.sum",
]

# Derived exports — index_repo uses SKIP_PATTERNS (path substring matching),
# index_folder uses SKIP_DIRECTORIES + SKIP_FILES (regex matching on os.walk names).

SKIP_PATTERNS: frozenset[str] = frozenset(
    [d + "/" for d in _SKIP_DIRECTORY_NAMES]
    + [g + "/" for g in _SKIP_DIRECTORY_GLOBS]
    + _SKIP_FILE_PATTERNS
)

SKIP_DIRECTORIES: list[str] = _SKIP_DIRECTORY_NAMES + [
    r"[^/]*\." + g.split("*.")[-1] for g in _SKIP_DIRECTORY_GLOBS
]

SKIP_FILES: list[str] = list(_SKIP_FILE_PATTERNS)


# ── Cache Directory Tagging Specification (https://bford.info/cachedir/) ──────
#
# A directory declares ITSELF a cache by containing a `CACHEDIR.TAG` whose first
# 43 bytes are exactly the signature below. This is the one exclusion rule in
# this file that is not ours: the writer of the cache declares it, and any
# reader that knows the standard honours it without knowing who wrote it.
#
# ⚠⚠ The signature check is the whole point and MUST NOT be reduced to "a file
# with that name exists". A name-only check is an assertion about one instance
# of the property rather than the property, which is exactly the mistake that
# produced the defect this rule was written to answer (#429 and its neighbours:
# jdoc pinned a `.txt` suffix, we pinned a node type, both read as coverage).
# The spec says first 43 bytes; anything looser silently excludes a directory
# that merely has a file by that name.
CACHEDIR_TAG_FILENAME = "CACHEDIR.TAG"
CACHEDIR_TAG_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"


def is_cache_directory(path) -> bool:
    """True when ``path`` declares itself a cache directory per the spec.

    Reads at most 43 bytes and never raises: an unreadable or absent tag means
    "not a cache", so a permission error can never silently empty a corpus.

    ⚠ Deliberately NOT a withheld exclusion. A tagged directory holds derived,
    regenerable data BY THE WRITER'S OWN DECLARATION, which puts it in the same
    class as `gitignore` and `wrong_extension` — the corpus being defined, not
    a file we refused. Absence claims over the remaining corpus stay citable.
    ``respect_cachedir_tag: false`` is the opt-out for anyone who tags a
    directory they nonetheless want indexed.
    """
    try:
        with open(os.path.join(str(path), CACHEDIR_TAG_FILENAME), "rb") as fh:
            return fh.read(len(CACHEDIR_TAG_SIGNATURE)) == CACHEDIR_TAG_SIGNATURE
    except (OSError, ValueError):
        return False


def get_respect_cachedir_tag(repo: Optional[str] = None) -> bool:
    """Whether the walk honours `CACHEDIR.TAG`. Default True.

    Only an explicit false disables it, so a typo or a garbage value keeps the
    standard honoured rather than silently re-admitting cache trees.
    """
    value = _config.get("respect_cachedir_tag", True, repo=repo)
    return False if value is False else True


# MSBuild writes intermediate and final output to `obj/` and `bin/` beside the
# project file. Both routinely contain COPIES of real source: a web publish drops
# `obj/Release/Package/PackageTmp/` and `obj/Release/AspnetCompileMerge/Source/`,
# so the same symbols index twice and the copies then compete with the originals
# in ranking — the defect class v1.108.234 added `backup`/`old`/`archive` for.
_MSBUILD_OUTPUT_DIR_NAMES: frozenset[str] = frozenset({"obj", "bin"})

# Presence of one of these beside the candidate directory is what makes `obj`/`bin`
# mean "MSBuild output" rather than an ordinary folder.
_DOTNET_PROJECT_SUFFIXES: tuple[str, ...] = (".csproj", ".vbproj", ".fsproj")


def is_dotnet_project_dir(filenames) -> bool:
    """True when ``filenames`` (one directory's entries) includes a .NET project.

    Takes the already-walked filename list rather than a path, so the check costs
    no extra IO at the point `os.walk` prunes.
    """
    return any(
        f.lower().endswith(_DOTNET_PROJECT_SUFFIXES) for f in filenames
    )


def is_msbuild_output_directory(dir_name: str, sibling_filenames) -> bool:
    """True when ``dir_name`` is MSBuild output beside a .NET project file.

    ⚠ **The .NET project marker is the whole design, and it exists for `bin/`.**
    `obj/` is close to unambiguous, but `bin/` holds committed, hand-written
    entrypoints in Node, Ruby and Go projects. Skipping it on the NAME alone would
    delete real source from the corpus — an assertion about one instance of the
    property instead of the property, the same mistake a name-only `CACHEDIR.TAG`
    check would have made. Requiring the marker means the rule fires exactly where
    the name has the meaning we are relying on.

    ⚠ Deliberately NOT a withheld exclusion, for the same reason as
    `is_cache_directory`: build output is derived, regenerable data, so this is the
    corpus being defined rather than a file we refused. Absence claims over the
    remaining corpus stay citable. A standard .NET `.gitignore` already excludes
    both, so in practice this only fires on projects that lack one.
    """
    return (
        dir_name.lower() in _MSBUILD_OUTPUT_DIR_NAMES
        and is_dotnet_project_dir(sibling_filenames)
    )


def is_msbuild_output_path(path) -> bool:
    """Path-taking variant of `is_msbuild_output_directory`.

    The full walk already holds the parent's `filenames` from `os.walk` and must
    keep calling `is_msbuild_output_directory`, which costs no IO. This variant is
    for the watcher fast path, which sees only a path and has to list the parent
    itself. The directory NAME is checked first, so the listing is paid only for a
    component actually called `obj` or `bin`.

    ⚠ Lists non-directory entries only, so the marker sees exactly the `filenames`
    the walk passes. Handing it directory names too would let a directory called
    `Foo.csproj` satisfy the marker on one route and not the other — the same rule
    firing differently by entry point is the defect this variant exists to close.
    """
    p = Path(path)
    if p.name.lower() not in _MSBUILD_OUTPUT_DIR_NAMES:
        return False
    try:
        with os.scandir(str(p.parent)) as entries:
            filenames = [e.name for e in entries if not e.is_dir()]
    except (OSError, ValueError):
        return False
    return is_dotnet_project_dir(filenames)


def get_skip_msbuild_output(repo: Optional[str] = None) -> bool:
    """Whether the walk prunes `obj/`/`bin/` beside a .NET project. Default True.

    Only an explicit false disables it, matching `get_respect_cachedir_tag`: a typo
    or garbage value keeps build output out rather than silently re-admitting
    duplicate source trees.
    """
    value = _config.get("skip_msbuild_output", True, repo=repo)
    return False if value is False else True


# NuGet's classic (v2 / packages.config) restore layout writes every package to
# `packages/<Id>.<Version>/` and drops the downloaded artifact inside it under the
# IDENTICAL name: `packages/Newtonsoft.Json.6.0.3/Newtonsoft.Json.6.0.3.nupkg`.
# That artifact is the marker — a file NuGet itself wrote, not a naming convention
# we inferred, which puts this in the same evidence class as the `.csproj` marker
# `is_msbuild_output_directory` requires and the verified `CACHEDIR.TAG` signature.
_NUGET_PACKAGES_DIR_NAME = "packages"
_NUGET_ARTIFACT_SUFFIX = ".nupkg"

# Upper bound on child directories probed before giving up. The probe costs one
# stat per child, and a directory named `packages` that is NOT a NuGet restore
# dir pays that cost for nothing. Giving up means "not pruned", i.e. the safe
# direction: a restore dir we fail to recognise is indexed, which is today's
# behaviour, whereas a source dir we wrongly prune loses real code.
_NUGET_PROBE_LIMIT = 100


def is_nuget_packages_directory(dir_name: str, path) -> bool:
    """True when ``path`` is a NuGet ``packages/`` restore directory.

    ⚠ **The artifact marker is the whole design.** `packages/` is a legitimate,
    hand-written source directory in other ecosystems — Flutter's monorepo is
    `packages/flutter`, `packages/flutter_test`, and Dart, Go and JS monorepos use
    the same layout. Pruning on the NAME alone would delete real source, the same
    mistake a name-only `CACHEDIR.TAG` check makes. Requiring the artifact means
    the rule fires exactly where the name has the meaning we are relying on.

    ⚠ Loosening this to "child looks like `<Id>.<SemVer>`" would key on a NAMING
    CONVENTION rather than on evidence the writer left, which is the weakness the
    `CACHEDIR.TAG` notes above exist to call out. Do not.

    ⚠ Two known layouts are deliberately NOT matched, both erring toward indexing:
    a v2 tree whose `.nupkg` files were stripped after restore (its children hold
    `lib/` only, i.e. DLLs already dropped by `is_binary_extension`), and the v3
    global cache under `~/.nuget/packages`, which nests one level deeper as
    `<id>/<version>/<id>.<version>.nupkg`.

    ⚠ Deliberately NOT a withheld exclusion, for the same reason as
    `is_cache_directory` and `is_msbuild_output_directory`: restored packages are
    derived, re-downloadable data, so this is the corpus being defined rather than
    a file we refused. Absence claims over the remaining corpus stay citable.

    Never raises: an unreadable or vanished directory means "not a packages dir",
    so a permission error can never silently empty a corpus.
    """
    if dir_name.lower() != _NUGET_PACKAGES_DIR_NAME:
        return False
    try:
        with os.scandir(str(path)) as entries:
            probed = 0
            for entry in entries:
                if probed >= _NUGET_PROBE_LIMIT:
                    return False
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                probed += 1
                artifact = os.path.join(
                    entry.path, entry.name + _NUGET_ARTIFACT_SUFFIX
                )
                if os.path.isfile(artifact):
                    return True
    except (OSError, ValueError):
        return False
    return False


def get_skip_nuget_packages(repo: Optional[str] = None) -> bool:
    """Whether the walk prunes NuGet `packages/` restore dirs. Default True.

    Only an explicit false disables it, matching `get_skip_msbuild_output` and
    `get_respect_cachedir_tag`: a typo or garbage value keeps restored packages
    out rather than silently re-admitting a vendored dependency tree.
    """
    value = _config.get("skip_nuget_packages", True, repo=repo)
    return False if value is False else True


# A Python virtualenv declares itself: every venv tool (`python -m venv`,
# virtualenv, uv) writes `pyvenv.cfg` at the venv root with a `home =` key
# (PEP 405). `_SKIP_DIRECTORY_NAMES` lists only `venv` and `.venv`, so a venv
# under any other name was walked file by file (L-206).
PYVENV_CFG_FILENAME = "pyvenv.cfg"
_PYVENV_HOME_RE = re.compile(r"^\s*home\s*=", re.IGNORECASE | re.MULTILINE)
# PEP 405 puts `home` first in practice; 4 KiB covers every key a venv tool writes.
_PYVENV_READ_LIMIT = 4096


def is_virtualenv_directory(path) -> bool:
    """True when ``path`` is a Python virtualenv root, whatever its name.

    The walk prunes only the venv's `site-packages` beneath this root
    (`is_virtualenv_site_packages_directory`), never the root itself.

    ⚠ **The `home` key is the whole design**, not the file name: a file merely
    NAMED `pyvenv.cfg` is one instance of the property, the mistake a name-only
    `CACHEDIR.TAG` check would make. PEP 405 makes `home` the key the interpreter
    reads to find its base install, so every real venv carries it.

    ⚠ Deliberately NOT a withheld exclusion, like `is_cache_directory`: installed
    packages are re-installable, derived data by the writer's own marker, so this
    is the corpus being defined. Absence claims over the rest stay citable.

    Never raises: an unreadable or absent file means "not a venv", so a
    permission error can never silently empty a corpus.
    """
    try:
        with open(os.path.join(str(path), PYVENV_CFG_FILENAME), "r", encoding="utf-8-sig", errors="replace") as fh:
            head = fh.read(_PYVENV_READ_LIMIT)
    except (OSError, ValueError):
        return False
    return _PYVENV_HOME_RE.search(head) is not None


# Where a venv tool installs packages beneath the venv root: `Lib/site-packages`
# on Windows, `lib/pythonX.Y/site-packages` (or `lib64/...`, `lib/pypyX.Y/...`) on
# POSIX. Matched case-insensitively.
_VIRTUALENV_LIB_DIR_NAMES: frozenset[str] = frozenset({"lib", "lib64"})
_VIRTUALENV_PYTHON_DIR_RE = re.compile(r"^(?:python|pypy)\d", re.IGNORECASE)


def is_virtualenv_site_packages_directory(dir_name: str, parent) -> bool:
    """True when ``dir_name`` under ``parent`` is the installed-packages tree of a venv.

    ⚠⚠ **Only `site-packages` is pruned, and only where the venv tool put it.**
    `pyvenv.cfg` proves a directory is a venv root; it does not prove everything
    under it is derived. A venv created in a project root (`python -m venv .`)
    sits beside the user's own `bin/`, `lib/` and `src/`, and a POSIX venv merges
    into an existing `lib/`. Two review rounds found a wider rule dropping
    hand-written source each time (first the whole root, then the layout
    names), so the rule is exactly the directory that holds installed packages,
    at the path a venv tool writes it, under a proven root.

    Name-gated: a directory not called `site-packages` costs one string compare.
    """
    if dir_name.lower() != "site-packages":
        return False
    p = Path(parent)
    # Windows layout: <root>/Lib/site-packages
    if p.name.lower() in _VIRTUALENV_LIB_DIR_NAMES and is_virtualenv_directory(p.parent):
        return True
    # POSIX layout: <root>/lib/pythonX.Y/site-packages
    return (
        _VIRTUALENV_PYTHON_DIR_RE.match(p.name) is not None
        and p.parent.name.lower() in _VIRTUALENV_LIB_DIR_NAMES
        and is_virtualenv_directory(p.parent.parent)
    )


def get_skip_virtualenvs(repo: Optional[str] = None) -> bool:
    """Whether the walk prunes Python virtualenvs by their `pyvenv.cfg`. Default True.

    Only an explicit false disables it, matching `get_skip_nuget_packages`: a
    typo or garbage value keeps installed packages out of the corpus.
    """
    value = _config.get("skip_virtualenvs", True, repo=repo)
    return False if value is False else True


def _excluded_skip_directories(repo: Optional[str] = None) -> set[str]:
    """Return the set of directory names the user wants to un-skip.

    ⚠ ``repo`` is not optional in practice, only in signature. The skip list
    holds ordinary English words that CAN name a real package, which is the
    whole reason ``exclude_skip_directories`` exists — and a project that ships
    a ``fixtures/`` or ``archive/`` module declares that in its own
    ``.jcodemunch.jsonc``, not in global config. Reading without ``repo`` skips
    the project overlay entirely, so the documented per-project opt-out silently
    did nothing (#491).
    """
    raw = _config.get("exclude_skip_directories", [], repo=repo)
    return set(raw) if isinstance(raw, list) else set()


def get_skip_directories(repo: Optional[str] = None) -> list[str]:
    """Return SKIP_DIRECTORIES with user-excluded entries removed.

    Pass ``repo`` (a filesystem path) to honour the project's
    ``exclude_skip_directories``. Omitting it resolves global config only.
    """
    excluded = _excluded_skip_directories(repo=repo)
    if not excluded:
        return SKIP_DIRECTORIES
    return [d for d in SKIP_DIRECTORIES if d not in excluded]


def get_skip_patterns(repo: Optional[str] = None) -> frozenset[str]:
    """Return SKIP_PATTERNS with user-excluded directory entries removed.

    Pass ``repo`` (a filesystem path) to honour the project's
    ``exclude_skip_directories``. Omitting it resolves global config only.
    """
    excluded = _excluded_skip_directories(repo=repo)
    if not excluded:
        return SKIP_PATTERNS
    excluded_with_slash = {d + "/" for d in excluded}
    return frozenset(p for p in SKIP_PATTERNS if p not in excluded_with_slash)


# ── Generated migrations ──────────────────────────────────────────────────────
#
# `migrations` was a bare skip-list name, so a library whose own code lives in a
# package of that name lost it: django's migration framework
# (`django/db/migrations/`, the autodetector, executor, loader and operations) was
# never indexed, and nothing in the result named the rule.
#
# A migration tool names each file or directory it writes by sequence or
# timestamp, so the names are the writer's mark: django `0001_initial.py`,
# laravel `2014_10_12_000000_x.php`, knex/sequelize/prisma `20200101120000_x`,
# typeorm `1612345678901-X.ts`, golang-migrate `000001_x.up.sql`, diesel
# `2020-01-01-000000_x/`, flyway `V1__x.sql` / `V1_2__x.sql` / `V1.2__x.sql`,
# doctrine `Version20230101120000.php`, yii2 `m230101_120000_x.php`, mikro-orm
# `Migration20230101120000.ts`. Alembic and Flask-Migrate keep theirs in
# `versions/` and mark the directory with the template and config they write
# (`script.py.mako`, `alembic.ini`). A hand-written module is not named that way.
# ⚠ A tool that names its migrations some other way is indexed: the list is of
# conventions, and a miss errs toward indexing.
_MIGRATIONS_DIR_NAME = "migrations"
_GENERATED_MIGRATION_NAME = re.compile(
    r"^(?:\d{3,}[_.\-]"
    r"|V\d+(?:[._]\d+)*__"
    r"|Version\d{8,}"
    r"|Migration\d{8,}"
    r"|m\d{6}_\d{6}_"
    r"|script\.py\.mako$"
    r"|alembic\.ini$)"
)


def is_generated_migration_name(name: str) -> bool:
    """True when ``name`` is how a migration tool names what it writes."""
    return bool(_GENERATED_MIGRATION_NAME.match(name))


def is_generated_migrations_directory(dir_name: str, path) -> bool:
    """True when ``path``, named ``migrations``, holds generated migrations.

    One entry with a generated name is enough: an application's migrations
    directory holds nothing else, and a framework's package holds none.

    An unreadable or vanished directory answers False, the NuGet rule's answer:
    the walk then reports it as `unreadable` rather than this rule claiming to
    know what it holds.

    ⚠ Not a withheld exclusion: generated migrations are corpus definition, the
    same class as a build tree, so absence claims over the rest stay citable.
    """
    if dir_name != _MIGRATIONS_DIR_NAME:
        return False
    try:
        with os.scandir(str(path)) as entries:
            return any(is_generated_migration_name(e.name) for e in entries)
    except (OSError, ValueError):
        logger.debug("could not list %s for the migrations rule", path, exc_info=True)
        return False


def get_skip_generated_migrations(repo: Optional[str] = None) -> bool:
    """Whether generated `migrations` directories are skipped.

    ``exclude_skip_directories: ["migrations"]`` un-skipped every migrations
    directory while the name was on the skip list, and still does.
    """
    return _MIGRATIONS_DIR_NAME not in _excluded_skip_directories(repo=repo)


def generated_migrations_prefixes(paths) -> set[str]:
    """``migrations/`` directory prefixes in a path listing that hold generated
    migrations, each ending in ``/``.

    The GitHub tree listing has no directory to scan, so the same question is
    asked of the entries the listing names under each `migrations` directory.
    """
    prefixes: set[str] = set()
    for path in paths:
        parts = path.replace("\\", "/").split("/")
        for i, part in enumerate(parts[:-1]):
            if part == _MIGRATIONS_DIR_NAME and is_generated_migration_name(parts[i + 1]):
                prefixes.add("/".join(parts[: i + 1]) + "/")
    return prefixes

BINARY_EXTENSIONS = frozenset([
    # Executables
    ".exe", ".dll", ".so", ".dylib", ".bin", ".out",
    # Object files
    ".o", ".obj", ".a", ".lib",
    # Archives
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    # Images
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".svg",
    ".webp", ".tiff", ".tif",
    # Media
    ".mp3", ".mp4", ".avi", ".mov", ".mkv", ".wav", ".flac",
    ".ogg", ".webm",
    # Documents
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    # Compiled / bytecode
    ".pyc", ".pyo", ".class", ".wasm",
    # Database
    ".db", ".sqlite", ".sqlite3",
    # Fonts
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    # Other
    ".jar", ".war", ".ear",
    ".min.js.map", ".min.css.map",
])


def is_binary_extension(file_path: str) -> bool:
    """Check if a file has a known binary extension.

    Args:
        file_path: File path or name.

    Returns:
        True if the extension indicates a binary file.
    """
    _, ext = os.path.splitext(file_path)
    return ext.lower() in BINARY_EXTENSIONS


def is_binary_content(data: bytes, check_size: int = 8192) -> bool:
    """Detect binary content by checking for null bytes.

    Reads up to check_size bytes and looks for null bytes,
    which strongly indicate binary content.

    Args:
        data: Raw bytes to check.
        check_size: How many bytes to inspect (default 8KB).

    Returns:
        True if the data appears to be binary.
    """
    sample = data[:check_size]
    return b"\x00" in sample


def is_binary_file(
    file_path: Path, check_size: int = 8192, *, raise_on_error: bool = False,
) -> bool:
    """Check if a file is binary using extension check + content sniffing.

    Args:
        file_path: Path to the file.
        check_size: Bytes to read for content check.
        raise_on_error: Propagate read errors instead of treating them as binary.

    Returns:
        True if the file appears to be binary.
    """
    # Fast path: extension check
    if is_binary_extension(str(file_path)):
        return True

    # Content sniff: read first N bytes
    try:
        with open(file_path, "rb") as f:
            data = f.read(check_size)
        return is_binary_content(data, check_size)
    except OSError:
        if raise_on_error:
            raise
        return True  # Can't read -> skip


# --- Encoding Safety ---

def safe_decode(data: bytes, encoding: str = "utf-8") -> str:
    """Decode bytes to string with replacement for invalid sequences.

    Args:
        data: Raw bytes.
        encoding: Target encoding.

    Returns:
        Decoded string with replacement characters for invalid bytes.
    """
    return data.decode(encoding, errors="replace")


# --- Extra Ignore Patterns ---

EXTRA_IGNORE_PATTERNS_ENV_VAR = "JCODEMUNCH_EXTRA_IGNORE_PATTERNS"


def get_extra_ignore_patterns(
    call_patterns: Optional[list] = None,
    repo: Optional[str] = None,
    profile_patterns: Optional[list] = None,
) -> list:
    """Return merged extra ignore patterns: profile, then config, then per-call.

    Matching is last-match-wins, so ORDER is precedence. A detected framework
    profile's defaults (``profile_patterns``) go FIRST, below everything the
    user wrote: a project's ``!tools/coverage/**`` in ``.jcodemunch.jsonc``
    must beat the express profile's ``coverage/`` (#1398, reported by
    @dkiaulakis). They were appended after the config list, so a built-in
    default overrode an explicit re-include and nothing could turn it off.

    Args:
        call_patterns: Patterns supplied by the caller (per-call override).
        repo: Repo identifier (absolute path or display name). When supplied,
            the merged project config (`.jcodemunch.jsonc`) is consulted first;
            falls back to global config when no project entry exists. Without
            `repo`, only the global config is read — which silently ignores
            project-level overrides (issue #300, reported by @domis86).

    Returns:
        Combined list of gitignore-style pattern strings. Empty list if none.
    """
    config_patterns = _config.get("extra_ignore_patterns", [], repo=repo)
    combined = list(profile_patterns or [])
    if isinstance(config_patterns, list):
        combined.extend(config_patterns)
    if call_patterns:
        combined.extend(call_patterns)
    return combined


# --- Composite Filters ---

DEFAULT_MAX_FILE_SIZE = 500 * 1024  # 500KB
DEFAULT_MAX_INDEX_FILES = 10_000
MAX_INDEX_FILES_ENV_VAR = "JCODEMUNCH_MAX_INDEX_FILES"

# Local folders are indexed synchronously inside an MCP tool call, so the
# default cap is intentionally lower to stay within client timeouts.
# Users can raise it via JCODEMUNCH_MAX_FOLDER_FILES (or the legacy
# JCODEMUNCH_MAX_INDEX_FILES, which is honoured as a fallback).
DEFAULT_MAX_FOLDER_FILES = 2_000
MAX_FOLDER_FILES_ENV_VAR = "JCODEMUNCH_MAX_FOLDER_FILES"

# The size cap was the only one of these three with no way to move it
# (reported by @dkiaulakis, v1.108.193). Its two neighbours each had a
# resolver reading config; this one was passed as a hardcoded constant from
# index_folder.py and appeared in none of the 79 JCODEMUNCH_* variables.
#
# The default is NOT raised. 500KB stays, because it protects the common case
# from a parse that costs more than the file is worth. What changes is that a
# caller who knows their own corpus can move it, the same way they can already
# move both file-count limits three lines up.
MAX_FILE_SIZE_ENV_VAR = "JCODEMUNCH_MAX_FILE_SIZE"

# A RESPONSE limit, deliberately not an indexing one (#425). Until this existed,
# the largest single MCP reply the server could emit was bounded by
# `max_file_size` -- an indexing cap, living in another subsystem, doing the job
# by coincidence with no test pinning the relationship. Two things followed:
# the protection could be removed by an unrelated change to how bodies are
# cached or sliced, and raising the indexing cap to cover a large generated file
# silently raised the maximum reply size, which the indexing key's documentation
# never claimed to do.
#
# 1 MiB is roughly double the largest reply measured crossing stdio intact
# (516,376 bytes from `get_file_content` on a file at the 512KB indexing cap).
# It is a stated bound, not a discovered one.
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MiB
MAX_RESPONSE_BYTES_ENV_VAR = "JCODEMUNCH_RESPONSE_MAX_BYTES"


def get_max_response_bytes(
    max_bytes: "Optional[int]" = None,
    repo: "Optional[str]" = None,
) -> int:
    """Resolve the single-response byte ceiling from arg or config.

    Same shape as ``get_max_file_size`` and its two siblings, because the point
    of #425 is that "how large can one reply be" should be one auditable number
    with a documented default, not an emergent consequence of an unrelated cap.

    Returns:
        Positive byte limit, falling back to the default when config is unset or
        invalid. A non-positive configured value means "no ceiling" and is
        returned as 0, which the caller treats as disabled -- an explicit opt-out
        is different from a typo, and a typo must not silently uncap the server.
    """
    if max_bytes is not None:
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        return max_bytes

    value = _config.get("response_max_bytes", DEFAULT_MAX_RESPONSE_BYTES, repo=repo)
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_MAX_RESPONSE_BYTES
    if value == 0:
        return 0  # explicit opt-out
    if value < 0:
        return DEFAULT_MAX_RESPONSE_BYTES
    return value


def get_max_file_size(
    max_size: Optional[int] = None,
    repo: Optional[str] = None,
) -> int:
    """Resolve the per-file byte cap from arg or config.

    Parity with ``get_max_index_files`` / ``get_max_folder_files``, which is the
    whole point: the size cap was the one limit of the three that could not be
    moved by any route (v1.108.193).

    Args:
        max_size: Explicit override. Must be a positive integer when provided.
        repo: Repo identifier (absolute path or display name). When supplied,
            the merged project config (``.jcodemunch.jsonc``) is consulted
            before global config — see the note above ``get_max_index_files``.

    Returns:
        Positive byte limit. Falls back to the default if config is unset or
        invalid, matching the siblings rather than failing the index.
    """
    if max_size is not None:
        if max_size <= 0:
            raise ValueError("max_size must be a positive integer")
        return max_size

    value = _config.get("max_file_size", DEFAULT_MAX_FILE_SIZE, repo=repo)
    if isinstance(value, int) and value > 0:
        return value
    return DEFAULT_MAX_FILE_SIZE


# All three limit resolvers below take `repo`. A limit documented in the config
# template is a limit a user will set in `.jcodemunch.jsonc`, and a per-project
# corpus is exactly the case that justifies moving one — the monorepo with the
# 800KB generated client, not the whole machine. Reading global config only made
# that setting land in a file the resolver never opened, so it failed silently:
# no warning, no unknown-key error, just the default (#390 @lazy-geeek reported
# the global-config half, fixed in .194; #391 @amarakramali carried the repro
# that exposed this project-config half).
def get_max_index_files(
    max_files: Optional[int] = None,
    repo: Optional[str] = None,
) -> int:
    """Resolve the maximum indexed file count from arg or config.

    Args:
        max_files: Explicit override. Must be a positive integer when provided.
        repo: Repo identifier. When supplied, the merged project config
            (``.jcodemunch.jsonc``) is consulted before global config.

    Returns:
        Positive file-count limit. Falls back to the default if config
        is unset or invalid.
    """
    if max_files is not None:
        if max_files <= 0:
            raise ValueError("max_files must be a positive integer")
        return max_files

    value = _config.get("max_index_files", DEFAULT_MAX_INDEX_FILES, repo=repo)
    if isinstance(value, int) and value > 0:
        return value
    return DEFAULT_MAX_INDEX_FILES


def get_max_folder_files(
    max_files: Optional[int] = None,
    repo: Optional[str] = None,
) -> int:
    """Resolve the maximum indexed file count for local folder indexing.

    The default (2,000) is intentionally lower than the GitHub repo default (10,000)
    because local indexing runs synchronously inside an MCP tool call and
    must complete within the client's timeout window.

    Args:
        max_files: Explicit override. Must be a positive integer when provided.
        repo: Repo identifier. When supplied, the merged project config
            (``.jcodemunch.jsonc``) is consulted before global config.

    Returns:
        Positive file-count limit.
    """
    if max_files is not None:
        if max_files <= 0:
            raise ValueError("max_files must be a positive integer")
        return max_files

    value = _config.get("max_folder_files", repo=repo)
    if isinstance(value, int) and value > 0:
        return value
    return DEFAULT_MAX_FOLDER_FILES


# The command-line paths (`init`, `jcodemunch-mcp index`, `refresh`) run outside
# any client's tool timeout, which is the only reason `max_folder_files` is low.
# A design default, not a measured ceiling: it is meant to cover a large
# application repo and stop short of a kernel-sized tree. Raise it for a
# larger tree.
DEFAULT_CLI_MAX_FOLDER_FILES = 30_000


def get_cli_max_folder_files(repo: Optional[str] = None) -> int:
    """The file cap for an index built from the command line.

    The larger of ``cli_max_folder_files`` and the in-call cap: a CLI index is
    never smaller than an agent's would be. An index built past the in-call cap
    keeps its files when an agent re-indexes later, because a capped call never
    deletes a file its cap skipped (``index_folder``).

    A user who set ``max_folder_files`` and left ``cli_max_folder_files`` at its
    default chose a cap before the CLI had its own, so the CLI keeps using it,
    as it did before this key existed. "Set" is read as "not the default
    value": a cap set to exactly the default gets the CLI default, which only
    raises it.

    ``repo`` is the folder about to be indexed. Its ``.jcodemunch.jsonc`` is
    loaded here, because the CLI asks before ``index_folder`` would load it, and
    a project's own cap read after the CLI has chosen one is read too late.
    """
    return get_cli_folder_cap(repo)[0]


def get_cli_folder_cap(repo: Optional[str] = None) -> tuple[int, str]:
    """The command-line file cap and the config key that set it.

    The key is what a person raises to index more files from the command line:
    ``max_folder_files`` when the in-call cap binds, ``cli_max_folder_files``
    otherwise. Same rule as ``get_cli_max_folder_files``, which reads it here.
    """
    if repo and Path(repo).is_dir():
        _config.load_project_config(repo)
    in_call = get_max_folder_files(repo=repo)
    value = _config.get("cli_max_folder_files", repo=repo)
    cli_set = isinstance(value, int) and value > 0 and value != DEFAULT_CLI_MAX_FOLDER_FILES
    if not cli_set and in_call != DEFAULT_MAX_FOLDER_FILES:
        return in_call, "max_folder_files"
    cli = value if isinstance(value, int) and value > 0 else DEFAULT_CLI_MAX_FOLDER_FILES
    if in_call > cli:
        return in_call, "max_folder_files"
    return cli, "cli_max_folder_files"


def cap_raise_advice(key: str) -> str:
    """How to raise the file cap named ``key``: the config key, and its env var."""
    if key == "cli_max_folder_files":
        return "Raise cli_max_folder_files in config.jsonc"
    if key == "max_index_files":
        return "Raise max_index_files in config.jsonc (or set JCODEMUNCH_MAX_INDEX_FILES)"
    return "Raise max_folder_files in config.jsonc (or set JCODEMUNCH_MAX_FOLDER_FILES)"


def cap_label(status: dict) -> str:
    """The config key that set the cap a stored file-cap status describes."""
    return (status or {}).get("cap_key") or "max_folder_files"


def cap_setting(status: dict, sep: str = "=") -> str:
    """The cap beside a status's counts: ``key=value``, and the kept files.

    L-305: a capped call over an index built past its cap (by the command line)
    keeps the files past the cap, so ``files_indexed`` exceeds the call's cap
    and "5 indexed ... (max_folder_files=3)" contradicts itself. Every message
    that prints the counts with the cap asks this, so each says how many of
    the indexed files came from the earlier index.

    ⚠ It reads ``files_kept``, which the save that kept them records
    (``index_folder._cap_status_for_kept``), never ``files_indexed`` minus the
    cap: a watcher save that promotes a cut file also lifts the count past the
    cap, and that file was parsed on that run, not kept. A count it can't read
    makes no claim about kept files. "Whole-tree" because a ``paths=`` save keeps
    the stored status of the last whole-tree walk.
    """
    status = status or {}
    setting = f"{cap_label(status)}{sep}{status.get('max_folder_files')}"
    kept = status.get("files_kept")
    if type(kept) is int and kept > 0:
        return (
            f"{setting} on the last whole-tree index; {kept} more file"
            f"{'' if kept == 1 else 's'} kept from an earlier index"
        )
    return setting


def cap_remedy(status: dict) -> Optional[str]:
    """The step that gets a capped index the files it lacks, or None.

    None means the plain case, an agent's capped index, whose readers keep
    their own wording: raise ``max_folder_files`` and re-index. Otherwise the
    status says which cap applies. ``cli_cap`` is present when the index holds
    files past this call's cap (kept from a command-line index), and then the
    command line's own cap is the one that re-parses them.
    """
    status = status or {}
    discovered = status.get("files_discovered")
    cli_cap = status.get("cli_cap")
    if isinstance(cli_cap, int):
        if isinstance(discovered, int) and cli_cap < discovered:
            return (
                f"{cap_raise_advice(status.get('cli_cap_key') or 'cli_max_folder_files')} "
                f"to at least {discovered}, then run `jcodemunch-mcp index`."
            )
        return "Run `jcodemunch-mcp index` to re-parse every file."
    key = cap_label(status)
    if key == "max_folder_files":
        return None
    return f"{cap_raise_advice(key)} and index again."


def should_exclude_file(
    file_path: Path,
    root: Path,
    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
    check_secrets: bool = True,
    check_binary: bool = True,
    check_symlinks: bool = True,
) -> Optional[str]:
    """Run all security checks on a file. Returns reason string if excluded, None if ok.

    Args:
        file_path: Absolute path to the file.
        root: Repository root directory (resolved).
        max_file_size: Maximum file size in bytes.
        check_secrets: Whether to check secret patterns.
        check_binary: Whether to check for binary files.
        check_symlinks: Whether to check for symlink escapes.

    Returns:
        A reason string if excluded, None if the file passes all checks.
    """
    # Symlink escape
    if check_symlinks and is_symlink_escape(root, file_path):
        return "symlink_escape"

    # Path traversal
    if not validate_path(root, file_path):
        return "path_traversal"

    # Get relative path for pattern matching
    try:
        rel_path = file_path.relative_to(root).as_posix()
    except ValueError:
        return "outside_root"

    # Secret detection
    if check_secrets and is_secret_file(rel_path, repo=str(root)):
        return "secret_file"

    # File size
    try:
        size = file_path.stat().st_size
        if size > max_file_size:
            return "file_too_large"
    except OSError:
        return "unreadable"

    # Binary detection (extension first, then content)
    if check_binary and is_binary_extension(rel_path):
        return "binary_extension"

    return None
