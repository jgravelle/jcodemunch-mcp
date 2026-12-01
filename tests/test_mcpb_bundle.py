"""The MCPB bundle is the `uv` server type, pinned to this release (2026-12-01).

`mcpb/build.py` used to write a manifest 0.3 `python` bundle that launched
`uvx jcodemunch-mcp` and shipped no code. The MCPB spec says a `python`
bundle carries its dependencies, so a host could refuse it, and it needed uv
already on the user's machine. The bundle is now the spec's `uv` type: a
pyproject the host installs from PyPI, pinned to this version, and a stub
that starts the server the way the `jcodemunch-mcp` command does.

`release.yml` builds it in the build job, before anything is published, and
runs `scripts/mcpb_check.py` on it before attaching it; these tests hold the builder and the checker to
the same contract, so neither can drift from the other unseen.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


build = _load("mcpb_build_under_test", ROOT / "mcpb" / "build.py")
check = _load("mcpb_check_under_test", ROOT / "scripts" / "mcpb_check.py")


def _version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
    assert m
    return m.group(1)


def test_the_built_bundle_passes_the_release_check(tmp_path):
    out = build.build(tmp_path)
    assert out.name == f"jcodemunch-mcp-{_version()}.mcpb"
    assert check.problems(str(out), _version()) == []


def test_the_manifest_is_the_uv_type_and_carries_no_packages(tmp_path):
    with zipfile.ZipFile(build.build(tmp_path)) as z:
        names = z.namelist()
        manifest = json.loads(z.read("manifest.json"))
    assert manifest["manifest_version"] == "0.4"
    assert manifest["server"]["type"] == "uv"
    assert manifest["server"]["entry_point"] in names
    assert not any(
        n.startswith(("server/lib/", "server/venv/", "lib/", ".venv/")) for n in names
    )
    assert manifest["compatibility"]["runtimes"]["python"] == build.pyproject_field(
        "requires-python"
    )


def test_the_check_refuses_a_bundle_pinned_to_another_version(tmp_path):
    out = build.build(tmp_path)
    found = check.problems(str(out), "0.0.1")
    assert any("manifest version" in p for p in found)
    assert any("dependencies" in p for p in found)


def test_the_check_refuses_an_extra_file(tmp_path):
    out = build.build(tmp_path)
    with zipfile.ZipFile(out, "a") as z:
        z.writestr("server/lib/x.py", "")
    assert check.problems(str(out), _version())


def test_the_stub_calls_the_console_entry_point():
    """The stub runs what `jcodemunch-mcp` runs: `[project.scripts]` names it."""
    scripts = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^jcodemunch-mcp\s*=\s*"([\w.]+):(\w+)"', scripts, re.M)
    assert m
    module, func = m.group(1), m.group(2)
    tree = ast.parse((ROOT / "mcpb" / "src" / "server.py").read_text(encoding="utf-8"))
    imports = [
        (n.module, a.name)
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom)
        for a in n.names
    ]
    assert (module, func) in imports


def _release_jobs() -> dict:
    import yaml

    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    return yaml.safe_load(text)["jobs"]


def _runs(job: dict) -> str:
    return "\n".join(s.get("run", "") for s in job["steps"])


def test_the_bundle_is_built_and_checked_before_anything_is_published():
    """A builder or checker defect must stop the release in the build job.
    Built after the PyPI publish, a failure there skipped the GitHub release
    and the registry with PyPI already live (review of this change)."""
    jobs = _release_jobs()
    build_runs = _runs(jobs["build"])
    assert "mcpb/build.py --out mcpb-dist" in build_runs
    assert 'scripts/mcpb_check.py "mcpb-dist/jcodemunch-mcp-$V.mcpb" "$V"' in build_runs
    uploads = [
        s for s in jobs["build"]["steps"] if "upload-artifact" in s.get("uses", "")
    ]
    assert {u["with"]["name"] for u in uploads} == {"dist", "mcpb"}
    dist_upload = next(u for u in uploads if u["with"]["name"] == "dist")
    assert dist_upload["with"]["path"] == "dist/", (
        "the bundle must not ride in the PyPI artifact"
    )
    for name, job in jobs.items():
        if name != "build":
            assert "mcpb/build.py" not in _runs(job), name


def test_the_release_attaches_the_bundle_after_signing():
    steps = _release_jobs()["github-release"]["steps"]
    uses = [s.get("uses", "") for s in steps]
    sign = next(i for i, u in enumerate(uses) if "sigstore" in u)
    fetch = next(
        i
        for i, s in enumerate(steps)
        if "download-artifact" in s.get("uses", "") and s["with"]["name"] == "mcpb"
    )
    attach = next(i for i, s in enumerate(steps) if '"v$V" dist/*' in s.get("run", ""))
    assert sign < fetch < attach
    assert steps[fetch]["with"]["path"] == "dist/"


def _rewrite(bundle, member: str, edit) -> None:
    with zipfile.ZipFile(bundle) as z:
        files = {n: z.read(n) for n in z.namelist()}
    files[member] = edit(files[member].decode("utf-8")).encode("utf-8")
    with zipfile.ZipFile(bundle, "w") as z:
        for n, data in files.items():
            z.writestr(n, data)


def test_the_check_refuses_another_server_type(tmp_path):
    out = build.build(tmp_path)
    _rewrite(
        out, "manifest.json", lambda s: s.replace('"type": "uv"', '"type": "python"')
    )
    assert any("server.type" in p for p in check.problems(str(out), _version()))


def test_the_check_refuses_an_extra_dependency(tmp_path):
    out = build.build(tmp_path)
    _rewrite(out, "pyproject.toml", lambda s: s.replace('"]\n', '", "requests"]\n'))
    assert any("dependencies" in p for p in check.problems(str(out), _version()))


def test_the_check_refuses_a_manifest_and_pin_that_disagree(tmp_path):
    out = build.build(tmp_path)
    _rewrite(out, "pyproject.toml", lambda s: s.replace(f"=={_version()}", "==0.0.1"))
    found = check.problems(str(out), _version())
    assert found and all("manifest version" not in p for p in found)


def test_the_checker_cli_exit_codes(tmp_path, capsys):
    out = build.build(tmp_path)
    assert check.main([str(out), _version()]) == 0
    assert check.main([str(out), "0.0.1"]) == 1
    assert check.main([]) == 2


def test_nothing_is_written_into_the_source_tree(tmp_path):
    """The bundle's pyproject is generated into the zip only: a second
    pyproject.toml inside the repository would be read by tools as a project."""
    before = sorted(
        p.name for p in (ROOT / "mcpb").rglob("*") if "__pycache__" not in p.parts
    )
    build.build(tmp_path)
    after = sorted(
        p.name for p in (ROOT / "mcpb").rglob("*") if "__pycache__" not in p.parts
    )
    assert after == before
    assert "pyproject.toml" not in after
