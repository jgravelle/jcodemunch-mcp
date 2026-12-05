"""The `semantic` and `all` extras admit no filelock with a published advisory, except one disclosed pin on Python 3.10.

filelock reaches an install only through `sentence-transformers` (torch and
huggingface-hub depend on it, with no useful floor). pip resolves without our
lock, so before this file the extras let pip take whatever filelock was newest
for the interpreter. The advisories (Dependabot, 2026-12-05) leave one clean
range:

- 4.3.0 and later. Every release below 4.3.0 is inside at least one advisory
  range: below 3.20.1 GHSA-w853-jp5j-5j7f, below 3.20.3 GHSA-qmgc-5h2g-mvrw,
  up to 4.2.0 GHSA-69hj-f68j-2879 and GHSA-8mx5-7m5m-r77g (3.20.3 included),
  3.20.4 to 4.2.0 GHSA-v4x8-3wr5-3wq8 and GHSA-9vhv-jxww-xfm5, 4.2.1 to
  4.2.12 GHSA-jcf5-mpj4-xfg8, and everything below 4.3.0 the 2026-12
  advisories led by GHSA-22wc-j8c9-7gxg. 4.3.0 needs Python 3.11.

So no clean filelock installs on Python 3.10; the newest it can install is
4.1.0 (4.1.1 and later need 3.11, PyPI `requires_python`). On 3.10 the extras
pin 3.20.3, the newest release 3.10 can install outside every high-severity
range, and the residual
advisories on it are a disclosed exception (SECURITY.md, "Python 3.10
advisory exceptions"). A plain floor (`>=3.20.3`) would admit 4.1.0 there,
which carries the high-severity GHSA-v4x8-3wr5-3wq8. A floor at 4.3.0 without
a marker is wrong the other way: nothing satisfies it on 3.10, so the extra
cannot be installed there at all. The 3.10 requirement is an exact pin; 3.11
and later get a floor at the fix.

Each extra is evaluated for each interpreter the project supports, with the
markers applied, so a requirement that is right for one Python and wrong for
another fails here. The exception is keyed by interpreter, so it cannot
spread to 3.11 or to a second release unseen, and it fails here once
SECURITY.md stops disclosing it.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # 3.10: pytest depends on tomli there
    import tomli as tomllib

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
_NAME = "filelock"

# Releases inside the advisory ranges, with the edges.
_VULNERABLE = (
    "3.10.0",
    "3.16.1",
    "3.20.0",
    "3.20.1",
    "3.20.2",
    "3.20.3",
    "3.20.4",
    "3.22.0",
    "3.25.2",
    "4.0.0",
    "4.1.0",
    "4.1.1",
    "4.2.0",
    "4.2.1",
    "4.2.4",
    "4.2.12",
)
_CLEAN = ("4.3.0", "4.3.3", "5.0.0")
_FIX = Version(_CLEAN[0])
# The newest filelock each interpreter can install, at the time of writing:
# 4.1.1 and later need Python 3.11 (PyPI `requires_python`).
_INSTALLABLE_MAX = {"3.10": Version("4.1.0")}
# The one advised release an extra may admit, per interpreter, because no clean
# release installs there. Disclosed in SECURITY.md; nothing else is excepted.
_DISCLOSED_EXCEPTION = {"3.10": "3.20.3"}

PYTHONS = ("3.10", "3.11", "3.12", "3.13", "3.14")


def _env(python: str) -> dict[str, str]:
    return {"python_version": python, "python_full_version": python + ".0", "extra": ""}


def _effective(entries: list[str], python: str) -> SpecifierSet | None:
    """The combined filelock specifier an extra applies on `python`, or None if it applies none."""
    spec = None
    for entry in entries:
        req = Requirement(entry)
        if canonicalize_name(req.name) != _NAME:
            continue
        if req.marker is not None and not req.marker.evaluate(_env(python)):
            continue
        spec = req.specifier if spec is None else spec & req.specifier
    return spec


def _installable(version: str, python: str) -> bool:
    cap = _INSTALLABLE_MAX.get(python)
    return cap is None or Version(version) <= cap


def _acceptable(python: str) -> tuple[str, ...]:
    exception = _DISCLOSED_EXCEPTION.get(python)
    return _CLEAN + ((exception,) if exception else ())


def _installable_acceptable(spec: SpecifierSet | None, python: str) -> list[str]:
    """Clean or disclosed releases the spec admits that `python` can install; empty means the extra cannot install."""
    return [
        v
        for v in _acceptable(python)
        if _installable(v, python) and (spec is None or spec.contains(v))
    ]


def _admitted(spec: SpecifierSet | None, python: str) -> list[str]:
    """Advised releases the spec admits on `python`, less the one disclosed for it."""
    candidates = [
        v
        for v in _VULNERABLE
        if _installable(v, python) and v != _DISCLOSED_EXCEPTION.get(python)
    ]
    if spec is None:
        return candidates
    return [v for v in candidates if spec.contains(v)]


def _extras() -> dict[str, list[str]]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["optional-dependencies"]


def _pulls_sentence_transformers(entries: list[str]) -> bool:
    return any(
        canonicalize_name(Requirement(e).name) == "sentence-transformers"
        for e in entries
    )


def test_the_extras_that_pull_filelock_are_semantic_and_all():
    """Non-vacuity: a new extra that pulls sentence-transformers is checked below too."""
    assert sorted(
        k for k, v in _extras().items() if _pulls_sentence_transformers(v)
    ) == ["all", "semantic"]


@pytest.mark.parametrize("python", PYTHONS)
@pytest.mark.parametrize("extra", ["all", "semantic"])
def test_the_extra_admits_no_vulnerable_filelock(extra, python):
    entries = _extras()[extra]
    spec = _effective(entries, python)
    assert _admitted(spec, python) == [], (extra, python, str(spec))
    assert spec is not None and _installable_acceptable(spec, python), (
        extra,
        python,
        str(spec),
    )


@pytest.mark.parametrize("python", ["3.11", "3.12", "3.13", "3.14"])
def test_python_311_and_later_keep_every_fixed_release(python):
    """No exception reaches 3.11 and later: the floor admits every fixed release and nothing below it."""
    assert python not in _DISCLOSED_EXCEPTION
    for extra in ("all", "semantic"):
        spec = _effective(_extras()[extra], python)
        assert all(spec.contains(v) for v in _CLEAN), (extra, python, str(spec))
        assert not any(spec.contains(v) for v in _VULNERABLE), (
            extra,
            python,
            str(spec),
        )


@pytest.mark.parametrize(
    "entries,python,expect_admitted",
    [
        (["sentence-transformers>=5.6.0"], "3.10", True),
        (["sentence-transformers>=5.6.0", "filelock>=3.20.3"], "3.10", True),
        (
            [
                "sentence-transformers>=5.6.0",
                "filelock>=4.3.0; python_version >= '3.11'",
            ],
            "3.10",
            True,
        ),
        (
            [
                "sentence-transformers>=5.6.0",
                "filelock==3.20.3; python_version < '3.11'",
            ],
            "3.10",
            False,
        ),
        (
            [
                "sentence-transformers>=5.6.0",
                "filelock==3.20.3; python_version < '3.11'",
            ],
            "3.12",
            True,
        ),
        (
            [
                "sentence-transformers>=5.6.0",
                "filelock>=4.2.1; python_version >= '3.11'",
            ],
            "3.12",
            True,
        ),
        (
            [
                "sentence-transformers>=5.6.0",
                "filelock>=4.3.0; python_version >= '3.11'",
            ],
            "3.12",
            False,
        ),
        (["sentence-transformers>=5.6.0", "filelock==3.20.3"], "3.12", True),
    ],
)
def test_the_check_sees_a_floor_that_is_wrong_for_one_interpreter(
    entries, python, expect_admitted
):
    assert bool(_admitted(_effective(entries, python), python)) is expect_admitted


@pytest.mark.parametrize(
    "entries",
    [
        ["sentence-transformers>=5.6.0", "filelock>=4.3.0"],
        ["sentence-transformers>=5.6.0", "filelock>=4.3.0; python_version < '3.11'"],
        ["sentence-transformers>=5.6.0", "filelock>=4.2.1"],
    ],
)
def test_the_check_sees_a_floor_that_makes_the_extra_uninstallable_on_310(entries):
    """No vulnerable release is admitted, and no release 3.10 can install is either."""
    spec = _effective(entries, "3.10")
    assert _admitted(spec, "3.10") == []
    assert _installable_acceptable(spec, "3.10") == []


def test_the_pinned_extras_install_on_310():
    for extra in ("all", "semantic"):
        assert _installable_acceptable(
            _effective(_extras()[extra], "3.10"), "3.10"
        ) == ["3.20.3"], extra


def test_the_lock_holds_only_clean_filelock_releases():
    text = (ROOT / "uv.lock").read_text(encoding="utf-8")
    versions = re.findall(r'(?m)^name = "filelock"\r?\nversion = "([^"]+)"', text)
    assert versions
    disclosed = set(_DISCLOSED_EXCEPTION.values())
    assert all(v in disclosed or Version(v) >= _FIX for v in versions), versions


def test_security_md_discloses_every_exception():
    """An exception kept in this file and dropped from SECURITY.md fails here."""
    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    section = text.split("## Python 3.10 advisory exceptions", 1)
    assert len(section) == 2, (
        "SECURITY.md has no 'Python 3.10 advisory exceptions' section"
    )
    body = section[1].split("\n## ", 1)[0]
    for python, version in _DISCLOSED_EXCEPTION.items():
        assert f"`filelock=={version}`" in body and f"Python {python}" in body, (
            python,
            version,
        )
    assert f"filelock {_FIX}" in body, "the section names the fixed release"
