"""Random git and disk operations: a "current" index equals a fresh one.

Every wrong "safe" found in review was one more way for the tree to move
without git, or a file's times, saying so: `git reset`, `git rm --cached`, a
case-only rename, an ignore edit, a submodule. This does not list them. It
applies random ones, asks the live-tree check, and when the check says the
index is current, compares it with a new index of the same tree.

A longer run: JCM_LIVE_TREE_SEEDS=1000:1040 pytest <this file>
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from jcodemunch_mcp import refresh_on_read as ror
from jcodemunch_mcp.storage import IndexStore
from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
from jcodemunch_mcp.tools.index_folder import index_folder
from tests import macos_paths

pytestmark = pytest.mark.usefixtures("no_wait_for_the_disk")

STEPS = 24
# Each of these failed before the check it found: 20 a git ignore rule that
# matches in any letter case, 1059 two spellings of one file, 1050 a file
# edited and ignored at once, folders 5 and 14 an indexed subfolder renamed in
# case (its own config was no longer found; one below `build` was refused).
FIXED = [("git", 20), ("plain", 1059), ("plain", 1050), ("folders", 5), ("folders", 14),
         ("macos", 5), ("macos", 14)]
# What the "folders" kind indexes, each on its own, in one git repository.
FOLDERS = ("pkg", "build/app")


def _cases():
    span = os.environ.get("JCM_LIVE_TREE_SEEDS")
    if not span:
        return FIXED
    lo, hi = map(int, span.split(":"))
    return [(kind, seed) for seed in range(lo, hi) for kind in ("git", "plain", "folders", "macos")]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    ror.reset_cooldowns()
    monkeypatch.setattr(ror, "REFRESH_BUDGET_SECONDS", 60.0)
    monkeypatch.setattr(ror, "LIVE_TREE_BUDGET_SECONDS", 60.0)
    yield
    ror.reset_cooldowns()


class _Tree:
    """One project folder and the operations that move it."""

    def __init__(self, root: Path, git: bool, rnd: random.Random, folders: bool = False):
        self.root, self.has_git, self.rnd, self.n, self.folders = root, git, rnd, 0, folders
        self.checks = 0
        self.indexed: set[str] = set()
        self.configured = False
        self.log: list[str] = []
        root.mkdir()
        self.write("util.py", "def helper():\n    return 42\n")
        self.write("main.py", self.text(True))
        self.write("pkg/one.py", self.text(False))
        if folders:
            self.write("pkg/util.py", "def helper():\n    return 42\n")
            self.write("build/app/two.py", self.text(True))
        if git:
            lib = root.parent / "lib"
            lib.mkdir()
            (lib / "lib.py").write_text("z = 1\n", encoding="utf-8")
            for cwd in (lib, root):
                self.git("init", "-q", cwd=cwd)
                self.git("add", "-A", cwd=cwd)
                self.git("commit", "-qm", "one", cwd=cwd)

    def git(self, *args, cwd=None) -> bool:
        """False when git refuses; an operation that does not apply is a no-op."""
        return subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "protocol.file.allow=always",
             "-c", "core.autocrlf=false", *args],
            cwd=cwd or self.root, capture_output=True,
        ).returncode == 0

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        # One clock tick for everything written between two checks, as a fast
        # tool writes: only then can a file replace another of its size and time.
        tick = 1_700_000_000_000_000_000 + self.checks * 1_000_000_000
        os.utime(path, ns=(tick, tick))

    def text(self, use=None) -> str:
        self.n += 1
        if use is None:
            use = self.rnd.random() < 0.3
        call = "from util import helper\nprint(helper())\n" if use else ""
        return f"{call}v{self.n} = {self.n}\n"

    def files(self) -> list[str]:
        return sorted(
            p.relative_to(self.root).as_posix() for p in self.root.rglob("*.py")
            if ".git" not in p.parts and p.name.lower() != "util.py"
        )

    def pick(self):
        files = self.files()
        return self.rnd.choice(files) if files else None

    # Disk operations.

    def add(self):
        where = ["", "pkg/", "pkg/vendor/", "build/app/", "build/app/deep/"] if self.folders else ["", "pkg/", "gen/", "sub/"]
        self.write(f"{self.rnd.choice(where)}n{self.rnd.randrange(6)}.py", self.text())

    def edit(self):
        rel = self.pick()
        if rel:
            self.write(rel, self.text())

    def edit_and_backdate(self):
        rel = self.pick()
        if rel:
            self.write(rel, self.text())
            os.utime(self.root / rel, (1_600_000_000 + self.n, 1_600_000_000 + self.n))

    def delete(self):
        rel = self.pick()
        if rel:
            (self.root / rel).unlink()

    def move(self):
        rel = self.pick()
        if rel:
            to = self.root / f"pkg/m{self.rnd.randrange(6)}.py"
            to.parent.mkdir(exist_ok=True)
            if rel.lower() not in self.indexed:
                # The stated limit (SECURITY.md): content no index recorded, put
                # in place with the old file's size and time, cannot be seen.
                self.n += 1
                os.utime(self.root / rel, (1_600_000_000 + self.n, 1_600_000_000 + self.n))
            os.replace(self.root / rel, to)

    def recase(self):
        rel = self.pick()
        if rel:
            path = self.root / rel
            os.rename(path, path.with_name(path.name.swapcase().replace(".PY", ".py")))

    def ignore(self):
        path = self.root / self.rnd.choice(["", "", "pkg/"]) / ".gitignore"
        if path.parent.is_dir():
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            rules = ["gen/", "n1.py", "m*.py", "!m1.py", "/main.py"]
            if self.folders:  # matched by letter case, which `f_recase` changes
                rules += ["pkg/one.py", "PKG/n*.py", "pkg/vendor/", "build/app/two.py"]
            rule = self.rnd.choice(rules)
            lines = [x for x in lines if x != rule] if rule in lines else [*lines, rule]
            path.write_text("".join(x + "\n" for x in lines), encoding="utf-8")

    # Operations on an indexed subfolder.

    def f_recase(self):
        path = self.root / self.rnd.choice(["pkg", "build/app"])
        if not path.parent.is_dir():
            return
        there = next((p for p in path.parent.iterdir() if p.name.lower() == path.name), None)
        if there and self.root.joinpath("PKG").exists():  # the two names are one here
            os.rename(there, there.with_name("between"))
            os.rename(there.with_name("between"), there.with_name(there.name.swapcase()))

    def f_config(self):
        """Takes a folder every walk skips, from the subfolder's own config."""
        self.configured = True
        if (self.root / "pkg").is_dir():
            (self.root / "pkg/.jcodemunch.jsonc").write_text(
                '{"exclude_skip_directories": ["vendor"]}', encoding="utf-8"
            )

    # Git operations.

    def g_commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "more")

    def g_commit_tracked(self):
        self.git("commit", "-qam", "tracked")

    def g_reset(self):
        self.git("reset", "-q", "HEAD~1")

    def g_reset_hard(self):
        self.git("reset", "-q", "--hard", "HEAD~1")

    def g_rm_cached(self):
        rel = self.pick()
        if rel:
            self.git("rm", "-q", "--cached", rel)

    def g_mv_case(self):
        rel = self.pick()
        if rel:
            path = Path(rel)
            self.git("mv", rel, path.with_name(path.name.swapcase().replace(".PY", ".py")).as_posix())

    def g_stash(self):
        self.git("stash", "push", "-q", *(["-u"] if self.rnd.random() < 0.5 else []))

    def g_stash_pop(self):
        self.git("stash", "pop", "-q")

    def g_checkout_file(self):
        rel = self.pick()
        if rel:
            self.git("checkout", "-q", "--", rel)

    def g_restore_all(self):
        self.git("checkout", "-q", "--", ".")

    def g_branch(self):
        name = f"b{self.rnd.randrange(2)}"
        self.git("checkout", "-q", name) or self.git("checkout", "-q", "-b", name)

    def g_info_exclude(self):
        path = self.root / ".git/info/exclude"
        path.parent.mkdir(exist_ok=True)
        path.write_text(self.rnd.choice(["", "n*.py\n", "pkg/\n"]), encoding="utf-8")

    def g_submodule(self):
        if not self.git("submodule", "add", "-q", str(self.root.parent / "lib"), "vend"):
            self.git("submodule", "deinit", "-f", "-q", "vend")

    def g_submodule_update(self):
        self.git("submodule", "update", "-q", "--init")

    def g_submodule_file(self):
        if (self.root / "vend").is_dir():
            self.write(f"vend/s{self.rnd.randrange(3)}.py", self.text())
            if self.rnd.random() < 0.5 and (self.root / "vend/.git").exists():
                self.git("add", "-A", cwd=self.root / "vend")
                self.git("commit", "-qm", "sub", cwd=self.root / "vend")

    def g_nested(self):
        here = self.root / "inner"
        here.mkdir(exist_ok=True)
        self.git("init", "-q", cwd=here)
        self.write("inner/i.py", self.text())

    def step(self) -> None:
        names = [
            n for n in dir(self)
            if n in ("add", "edit", "edit_and_backdate", "delete", "move", "recase", "ignore")
            or (self.has_git and n.startswith("g_"))
            or (self.folders and n.startswith("f_"))
        ]
        name = self.rnd.choice(names)
        self.log.append(name)
        getattr(self, name)()
        if self.configured:
            # Kept on disk whatever git does: a process holds a config it has
            # read, so a deleted one still applies here and not to a new index.
            self.f_config()


def _held(store: str, repo: str) -> dict:
    """{path: content hash}, each path spelled as the index spells it."""
    index = IndexStore(base_path=store).load_index(*repo.split("/", 1))
    return {rel: index.file_hashes.get(rel) for rel in index.source_files}


def _on_disk(root: Path, folder: str) -> Path:
    """As the disk spells it, which Windows does by itself. On macOS an ignore
    rule is matched against the letters the folder was asked for in."""
    for part in folder.split("/") if folder else ():
        root = root / next(n for n in os.listdir(root) if n.lower() == part.lower())
    return root


def _index(tree: _Tree, store: str) -> str:
    for folder in FOLDERS if tree.folders else ("",):
        if (tree.root / folder).is_dir():
            repo = index_folder(str(_on_disk(tree.root, folder)), use_ai_summaries=False, storage_path=store)["repo"]
    return repo


def _spelled(held: dict, tree: _Tree) -> dict:
    """An indexed subfolder keeps the spelling it was indexed under; a new index
    takes the one on disk. Below it, and in a whole index, the case must agree."""
    if not tree.folders:
        return held
    out: dict = {}
    for rel, digest in held.items():
        rel = next((f + rel[len(f):] for f in FOLDERS if rel.lower().startswith(f + "/")), rel)
        # Indexed again by its new name, a folder is held under both (L-490):
        # each copy must be the file on disk.
        assert out.setdefault(rel, digest) == digest, f"two copies of {rel} differ"
    return out


@pytest.mark.parametrize("kind, seed", _cases())
def test_a_current_index_equals_a_fresh_one(tmp_path, monkeypatch, kind, seed):
    if kind == "macos":  # the folders again, where a path keeps the letters it was given
        macos_paths.use(monkeypatch)
    rnd = random.Random(seed)
    tree = _Tree(tmp_path / "proj", kind != "plain", rnd, folders=kind in ("folders", "macos"))
    store = str(tmp_path / "store")
    whole = {"identity_mode": "git"} if tree.folders else {}
    repo = _index(tree, store)
    tree.indexed = {rel.lower() for rel in _held(store, repo)}
    current = 0
    for step in range(STEPS):
        tree.checks += 1
        for _ in range(rnd.randrange(1, 4)):
            tree.step()
        # L-483: a read brings changed files from outside the indexed folders in.
        if rnd.random() < 0.3 and not tree.folders:
            tree.log.append("[read]")
            ror.reset_cooldowns()
            ror.refresh_before_read(repo, store)
        live = ror.live_tree_check(repo, store)
        tree.log.append("[check]")
        tree.indexed = {rel.lower() for rel in _held(store, repo)}
        where = f"seed {seed}, step {step}, {live}: {tree.log}"
        if live["current"] is not True:
            # The user's next move: the calls the answer names, in order. A
            # refusal they do not clear would come back for good.
            for call in [live, *live.get("then", ())]:
                index_folder(call["args"]["path"], use_ai_summaries=False, storage_path=store, **whole)
            tree.log.append("[call]")
            after = ror.live_tree_check(repo, store)
            assert after["current"] is True, f"{after} after the call of {where}"
        else:
            current += 1
        fresh = str(tmp_path / f"fresh{step}")
        again = _index(tree, fresh)
        assert _spelled(_held(store, repo), tree) == _spelled(_held(fresh, again), tree), where
        ours = check_delete_safe(repo, "helper", storage_path=store)
        theirs = check_delete_safe(again, "helper", storage_path=fresh)
        # A commit that changed no content leaves `stale_index`: a refusal, and
        # the one difference allowed, since it never calls anything safe.
        if (ours.get("corpus_adequacy") or {}).get("blockers") != ["stale_index"]:
            assert ours.get("verdict") == theirs.get("verdict"), where
        shutil.rmtree(fresh, ignore_errors=True)
    assert current >= STEPS * 3 // 4, f"only {current} of {STEPS} answers were current, so little was compared"
