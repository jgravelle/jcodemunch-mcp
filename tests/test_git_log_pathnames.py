"""History tools retain the literal paths admitted by the real index."""

import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from jcodemunch_mcp.tools._git_log_paths import parse_changed_path_commits
from jcodemunch_mcp.tools.get_hotspots import get_hotspots
from jcodemunch_mcp.tools.get_tectonic_map import get_tectonic_map
from jcodemunch_mcp.tools.index_folder import index_folder
from jcodemunch_mcp.tools.winnow_symbols import winnow_symbols


def test_decoder_preserves_literal_tab_byte():
    stream = b"\x00\n\tname.py\x00"

    assert list(parse_changed_path_commits(stream)) == [("\tname.py",)]


def _git(root, *args, days_ago=0, stdin_bytes=None):
    stamp = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    return subprocess.run(
        [
            "git", "-c", "user.name=History fixture",
            "-c", "user.email=history@example.invalid",
            "-c", "commit.gpgSign=false", "-c", "core.hooksPath=" + os.devnull,
            *args,
        ],
        cwd=root, capture_output=True, check=True, input=stdin_bytes,
        env={**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp},
    ).stdout


def _configure_signature_output(root, tmp_path, monkeypatch):
    # Substitute only Git's external verifier; Git still emits the real log stream.
    verifier = tmp_path / "verify-signature"
    verifier.write_text(
        "#!/bin/sh\n"
        "while IFS= read -r line; do :; done\n"
        "printf '%s\\n' 'gpg: BAD signature from \"History fixture\"' >&2\n"
        "printf '%s\\n' '[GNUPG:] BADSIG 0123456789ABCDEF History fixture'\n"
        "exit 1\n",
        encoding="utf-8",
    )
    verifier.chmod(0o700)
    key_home = tmp_path / "gnupg"
    key_home.mkdir()
    monkeypatch.setenv("GNUPGHOME", str(key_home))
    _git(root, "config", "gpg.program", str(verifier))
    _git(root, "config", "log.showSignature", "true")


def _add_unverifiable_signature(root):
    header, message = _git(root, "cat-file", "commit", "HEAD").split(b"\n\n", 1)
    signature = (
        b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n"
        b" Zml4dHVyZQ==\n -----END PGP SIGNATURE-----"
    )
    commit = _git(
        root, "hash-object", "-t", "commit", "-w", "--stdin",
        stdin_bytes=header + b"\n" + signature + b"\n\n" + message,
    ).strip().decode("ascii")
    _git(root, "update-ref", "HEAD", commit)


@pytest.fixture(
    params=[
        pytest.param(("λ.py", False), id="unicode"),
        pytest.param((" padded.py", False), id="leading-blank"),
        # Windows cannot create a tab-bearing filename; retain this case on POSIX.
        *(
            [pytest.param(("tab\tname.py", False), id="tab")]
            if os.name != "nt"
            else []
        ),
        pytest.param(("peer.py", True), id="signature-preamble"),
    ],
)
def changed_path_repo(request, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    unusual, signature_output = request.param
    if signature_output:
        _configure_signature_output(root, tmp_path, monkeypatch)

    (root / "quiet.py").write_text("def quiet():\n    return 0\n", encoding="utf-8")
    _git(root, "add", "--", "quiet.py")
    _git(root, "commit", "-q", "-m", "old quiet file", days_ago=120)

    (root / "plain.py").write_text(
        "from quiet import quiet\n\ndef ordinary(value):\n    return quiet() if value else 0\n",
        encoding="utf-8",
    )
    (root / unusual).write_text(
        "from plain import ordinary\n\ndef unusual(value):\n    return ordinary(value)\n",
        encoding="utf-8",
    )
    for days_ago in (2, 1):
        if days_ago == 1:
            for name in ("plain.py", unusual):
                with (root / name).open("a", encoding="utf-8") as stream:
                    stream.write("\n# second change\n")
        _git(root, "add", "--", "plain.py", unusual)
        _git(root, "commit", "-q", "-m", "changed pair", days_ago=days_ago)
        if signature_output:
            _add_unverifiable_signature(root)

    store = tmp_path / "store"
    indexed = index_folder(str(root), use_ai_summaries=False, storage_path=str(store))
    assert indexed["success"], indexed
    return indexed["repo"], str(store), unusual


def test_hotspots_count_changes_under_literal_paths(changed_path_repo):
    repo, store, unusual = changed_path_repo
    result = get_hotspots(repo, days=90, min_complexity=1, storage_path=store)
    assert "error" not in result, result
    assert {row["file"]: row["churn"] for row in result["hotspots"]} == {
        "plain.py": 2, unusual: 2, "quiet.py": 0,
    }


def test_winnow_selects_changed_literal_paths(changed_path_repo):
    repo, store, unusual = changed_path_repo
    result = winnow_symbols(
        repo,
        criteria=[{"axis": "churn", "op": ">=", "value": 1, "window_days": 90}],
        rank_by="name", storage_path=store,
    )
    assert "error" not in result, result
    assert {row["file"] for row in result["results"]} == {"plain.py", unusual}


def test_tectonic_uses_the_literal_path_cochange_pair(changed_path_repo):
    repo, store, _ = changed_path_repo
    result = get_tectonic_map(repo, days=90, storage_path=store)
    assert "error" not in result, result
    assert "temporal" in result["signals_used"], result
