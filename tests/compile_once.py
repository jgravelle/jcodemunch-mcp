"""Each xdist worker compiles its share of the test files before it loads them all.

pytest rewrites the asserts of every test file and compiles it. The result is
kept in `__pycache__`, but on a fresh checkout nothing is there yet, and all
workers load the same files in the same order at the same time, so each of them
compiled all of them: on CI's slowest machines about a minute passed before the
first test. With a share each, a worker finds most of the others' work done.

Nothing is decided here that pytest does not decide again. It reads a compiled
file only if the time and size of the source match, and compiles the source
itself if not, or if this module did nothing.
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def files_asked_for(args, base: Path) -> list[Path]:
    """The test files that *args* (pytest's own) name, whole folders included."""
    found: dict[Path, None] = {}
    for arg in args:
        path = base / str(arg).split("::", 1)[0]
        if path.is_dir():
            found.update(dict.fromkeys(sorted(path.rglob("test_*.py"))))
        elif path.suffix == ".py" and path.is_file():
            found[path] = None
    return list(found)


def share(files, worker: int, workers: int) -> list[Path]:
    """This worker's files: every file is in exactly one share, large ones spread."""
    by_size = sorted(files, key=lambda f: (-f.stat().st_size, str(f)))
    return by_size[worker::workers]


def compile_files(files, config) -> int:
    """Compile *files* as pytest would and store the result where it looks.

    Uses pytest's own functions, so what is stored is what pytest stores. They
    are not public: `test_compile_once.py` fails if a new pytest changes them.
    """
    import sys
    import warnings

    from _pytest.assertion import rewrite

    if sys.dont_write_bytecode:
        return 0
    state = config.stash[rewrite.assertstate_key]
    done = 0
    for fn in files:
        folder = rewrite.get_cache_dir(fn)
        if not rewrite.try_makedirs(folder):
            continue
        compiled = folder / (fn.name[:-3] + rewrite.PYC_TAIL)
        if rewrite._read_pyc(fn, compiled) is not None:
            continue
        try:
            # The time and size are read before the text, so a file that changes
            # in between does not match what is stored for it.
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                stat, code = rewrite._rewrite_test(fn, config)
        except (SyntaxError, ValueError, OSError, Warning):
            continue  # pytest meets the error or the warning again and reports it
        done += bool(rewrite._write_pyc(state, code, stat, compiled))
    return done


def compile_my_share(config) -> int | None:
    """The hook's body: None when this is no worker, or pytest is not as expected."""
    worker = getattr(config, "workerinput", None)
    if worker is None or not config.args:
        return None
    try:
        files = files_asked_for(config.args, Path(config.invocation_params.dir))
        mine = share(files, int(worker["workerid"].removeprefix("gw")), int(worker["workercount"]))
        return compile_files(mine, config)
    except Exception:
        # pytest compiles every file itself, as it did before this module.
        logger.warning("the test files are not compiled ahead", exc_info=True)
        return None
