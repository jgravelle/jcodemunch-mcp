"""Check a built jcodemunch-mcp MCPB bundle before it is attached to a release.

    python scripts/mcpb_check.py <bundle.mcpb> <version>

Exit 0 when the bundle holds exactly the manifest, the pyproject and the entry
point; the manifest is the `uv` server type at that version; and the pyproject
pins `jcodemunch-mcp` to that version and nothing else. A bundle pinned to a
different version would install a different release than the one it is
attached to, with nothing on screen to say so.
"""

from __future__ import annotations

import json
import re
import sys
import zipfile

EXPECTED_FILES = {"manifest.json", "pyproject.toml", "src/server.py"}


def problems(bundle: str, version: str) -> list[str]:
    out: list[str] = []
    with zipfile.ZipFile(bundle) as z:
        names = set(z.namelist())
        if names != EXPECTED_FILES:
            out.append(f"files {sorted(names)} != {sorted(EXPECTED_FILES)}")
            return out
        manifest = json.loads(z.read("manifest.json"))
        pyproject = z.read("pyproject.toml").decode("utf-8")
    server = manifest.get("server") or {}
    if manifest.get("version") != version:
        out.append(f"manifest version {manifest.get('version')!r} != {version!r}")
    if server.get("type") != "uv":
        out.append(f"server.type {server.get('type')!r} != 'uv'")
    if server.get("entry_point") not in EXPECTED_FILES:
        out.append(f"entry_point {server.get('entry_point')!r} is not in the bundle")
    deps = re.search(r"^dependencies\s*=\s*\[(.*)\]\s*$", pyproject, re.M)
    pins = re.findall(r'"([^"]+)"', deps.group(1)) if deps else []
    if pins != [f"jcodemunch-mcp=={version}"]:
        out.append(f"dependencies {pins} != ['jcodemunch-mcp=={version}']")
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    found = problems(argv[0], argv[1])
    for p in found:
        print(f"mcpb_check: {p}", file=sys.stderr)
    if not found:
        print(f"mcpb_check: {argv[0]} OK for {argv[1]}")
    return 1 if found else 0


if __name__ == "__main__":
    # Windows: a redirected stdout is cp1252, and this prints manifest text.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main(sys.argv[1:]))
