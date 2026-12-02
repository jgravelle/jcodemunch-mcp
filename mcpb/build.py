"""Build the jcodemunch-mcp MCPB bundle (Claude Desktop one-click install, Smithery).

The bundle uses the MCPB `uv` server type (manifest 0.4). It carries no
Python and no packages: a generated `pyproject.toml` pins `jcodemunch-mcp` to
this release's version, and the host installs it from PyPI with uv, together
with the platform's own tree-sitter wheels. So one bundle covers darwin,
win32 and linux. The spec's `python` type would need every compiled
dependency vendored per platform, which the spec itself says cannot be done
portably.

Every value is read from `pyproject.toml` and `server.json`, so a release
needs no edit here: `release.yml` runs this in its own `bundle` job, which the
first publish job waits for, checks it with `scripts/mcpb_check.py`, and attaches it to the
GitHub release. The pinned version reaches PyPI in the same run, before a
user can download the bundle. The bundle is unsigned.

Usage:  python mcpb/build.py [--out DIR]
Output: <DIR, default dist>/jcodemunch-mcp-<version>.mcpb
"""

import argparse
import json
import re
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
MCPB_DIR = REPO_ROOT / "mcpb"
MANIFEST_VERSION = "0.4"  # the first manifest version with the `uv` server type
ENTRY_POINT = "src/server.py"


def pyproject_field(field):
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(rf'^{field}\s*=\s*"([^"]+)"', text, re.M)
    assert match, f"Could not read {field} from pyproject.toml"
    return match.group(1)


def build_manifest():
    name = pyproject_field("name")
    version = pyproject_field("version")
    server_json = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))

    return {
        "manifest_version": MANIFEST_VERSION,
        "name": name,
        "display_name": server_json["title"],
        "version": version,
        "description": pyproject_field("description"),
        "author": {
            "name": "J. Gravelle",
            "url": "https://github.com/jgravelle",
        },
        "repository": {
            "type": "git",
            "url": f"https://github.com/jgravelle/{name}",
        },
        "homepage": f"https://github.com/jgravelle/{name}",
        "documentation": f"https://github.com/jgravelle/{name}#readme",
        "support": f"https://github.com/jgravelle/{name}/issues",
        "license": pyproject_field("license"),
        "server": {
            "type": "uv",
            "entry_point": ENTRY_POINT,
            "mcp_config": {
                "command": "uv",
                "args": ["run", "--directory", "${__dirname}", ENTRY_POINT],
            },
        },
        "compatibility": {
            "platforms": ["darwin", "win32", "linux"],
            "runtimes": {"python": pyproject_field("requires-python")},
        },
    }


def build_pyproject():
    """The bundle's own pyproject: one dependency, this release, from PyPI.

    The project is named apart from the package so uv never reads the bundle
    as the package itself, and it has no build system, so uv installs its
    dependencies without trying to build it.
    """
    name = pyproject_field("name")
    version = pyproject_field("version")
    return (
        "[project]\n"
        f'name = "{name}-mcpb"\n'
        f'version = "{version}"\n'
        f'description = "MCPB bundle of {name} {version}"\n'
        f'requires-python = "{pyproject_field("requires-python")}"\n'
        f'dependencies = ["{name}=={version}"]\n'
    )


def build(out_dir):
    manifest = build_manifest()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{manifest['name']}-{manifest['version']}.mcpb"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        bundle.writestr("pyproject.toml", build_pyproject())
        bundle.write(MCPB_DIR / "src" / "server.py", ENTRY_POINT)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=str(REPO_ROOT / "dist"))
    out = build(parser.parse_args().out)
    print(f"{out}  ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
