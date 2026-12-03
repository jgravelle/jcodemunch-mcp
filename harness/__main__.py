"""`python -m harness [fast|full|bench|all|check ID [--stamp]|threshold ID|thresholds|corpora|warm]`

The single entry point that decides whether a change is acceptable
(docs/harness/DESIGN.md). Exit code is non-zero on any test failure, any Floor
violation, or any tier over its runtime ceiling. Every threshold verdict is
printed as one line: id, criterion, floor, observed, PASS|FAIL.

Tier membership: harness/tiers.json. Floors: harness/thresholds.json (only).
Corpus checksums: harness/corpora.json. Results: harness/results/latest.json
when --write-results is given; --results-out PATH writes the same result to
PATH and leaves the tracked file alone.

Methodology rules R1-R62 (docs/harness/ARCHAEOLOGY.md section A) bind the bench
tier; the assertions that enforce them cite the rule number.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

from harness import thresholds as T  # noqa: E402
from harness import corpora as C  # noqa: E402
from harness import release_age as RA  # noqa: E402

TIERS = json.loads((HERE / "tiers.json").read_text(encoding="utf-8"))
RESULTS_DIR = HERE / "results"
PY = sys.executable


_VERDICT_RE = re.compile(
    r"^(\S+)\s+crit (\S+)\s+floor (\S+ \S+)\s+observed (\S+)\s+(PASS|FAIL)\b"
)

#: A check a tier runs that is not a Floor: the corpus checksums, the asset
#: warm-up, a pytest exit code, ruff, a bench step's exit. Each one goes
#: through `_check`, so `summary_markdown` gives it a row. Before, a corpus
#: MISMATCH reached only the console; the summary showed its timing rows alone
#: and the hooks read that as a CI-judged timing miss.
#:
#: The row comes from the call, never from printed text: `_Tee` also sees the
#: raw pytest tail, and a failing test that drove a tier prints these same
#: lines in its captured stdout. Parsing them would let that echo add a row.
_CHECK_VERDICTS = ("PASS", "FAIL", "SKIP", "NOT MEASURED", "REPORTED")


def _check_line(cid: str, verdict: str, detail: str = "") -> str:
    """The printed form of a non-Floor check; `cid` starts with `check.`."""
    detail = " ".join(str(detail).split()).replace("|", "/")
    return f"{cid:<40} {verdict}" + (f"  {detail}" if detail else "")


def _check(cid: str, passed: "bool | None", detail: str = "") -> None:
    """Print a non-Floor check and record its summary row; `passed=None` is SKIP."""
    verdict = "SKIP" if passed is None else ("PASS" if passed else "FAIL")
    line = _check_line(cid, verdict, detail)
    record = getattr(sys.stdout, "record_check", None)
    if record is not None:
        record(cid, verdict, line[len(f"{cid:<40} {verdict}") :].strip())
    print(line)


def _not_measured(cid: str, reason: str) -> None:
    """Print and record a gate this run did not measure: never PASS, never a zero.

    The row sits in the check table with the verdict NOT MEASURED, so a reader
    of PASS rows cannot count it as met and a reader of FAIL rows does not
    count it as failed (`coverage.min` under `--no-coverage`, i1802).
    """
    line = f"{cid:<40} NOT MEASURED  {' '.join(str(reason).split())}"
    record = getattr(sys.stdout, "record_check", None)
    if record is not None:
        record(cid, "NOT MEASURED", " ".join(str(reason).split()).replace("|", "/"))
    print(line)


def _reported(cid: str, detail: str) -> None:
    """Print and record a measured value that this run does not gate on.

    `suite.full_seconds_ci_windows` on a windows full leg run with
    `--wall-out` (i1809): the leg reports its wall and `wall-median` judges the
    run's legs together. Never PASS and never FAIL, so neither a reader of PASS
    rows nor a reader of FAIL rows counts it as decided here.
    """
    detail = " ".join(str(detail).split())
    record = getattr(sys.stdout, "record_check", None)
    if record is not None:
        record(cid, "REPORTED", detail.replace("|", "/"))
    print(f"{cid:<40} REPORTED  {detail}")


#: The one Floor judged across legs. A leg may hand its wall to the aggregate
#: only for this id; any other leg keeps gating its own wall (i1809).
WALL_MEDIAN_FLOOR = "suite.full_seconds_ci_windows"


class _Tee:
    """Stdout wrapper that keeps every threshold verdict line (docs/cicd/DESIGN.md section 8).

    `--summary FILE` writes them as a Markdown table (GitHub's step summary);
    `--annotate` prints a `::error title=<id>::...` line for each FAIL so the
    verdict shows in the Checks tab without opening the log. Formatting only:
    the verdict itself comes from thresholds.py.
    """

    def __init__(self, real):
        self.real = real
        self.lines: list[str] = []
        self._buf = ""
        self._checks: list[tuple[str, str, str]] = []

    def record_check(self, cid: str, verdict: str, detail: str) -> None:
        assert verdict in _CHECK_VERDICTS, verdict
        self._checks.append((cid, verdict, detail))

    def write(self, text):
        self.real.write(text)
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self.lines.append(line)

    def flush(self):
        self.real.flush()

    def verdicts(self) -> list[tuple[str, str, str, str, str]]:
        out = []
        for ln in self.lines:
            m = _VERDICT_RE.match(ln.strip())
            if m:
                out.append(m.groups())
        return out

    def checks(self) -> list[tuple[str, str, str]]:
        return list(self._checks)

    def summary_markdown(self, title: str, ok: bool) -> str:
        rows = [
            "| threshold | criterion | floor | observed | verdict |",
            "|---|---|---|---|---|",
        ]
        for tid, crit, floor, obs, verdict in self.verdicts():
            rows.append(
                f"| `{tid}` | {crit} | {floor} | {obs} | {'**FAIL**' if verdict == 'FAIL' else 'PASS'} |"
            )
        extra = [
            ln
            for ln in self.lines
            if ln.startswith(("   ", "  ")) and ("passed" in ln or "failed" in ln)
        ]
        # F-35: the ids the tier printed for a non-zero pytest run, in the ONE
        # form `_failed_id_lines` emits, so the console and this artifact are
        # a single derivation. A pytest `FAILED` row sits at column 0 and the
        # filter above never kept it: the artifact recorded `3 failed` and
        # nothing that could say which three. Absent on a clean run -- no
        # empty heading -- so "no failures" and "not recorded" read apart.
        named = [
            ln[len(_FAILED_ID_PREFIX) :]
            for ln in self.lines
            if ln.startswith(_FAILED_ID_PREFIX)
        ]
        head = f"## {title}: {'PASS' if ok else 'FAIL'}\n\n"
        body = (
            "\n".join(rows) if len(rows) > 2 else "_no threshold verdicts in this run_"
        )
        # Same row shape as a Floor (`| `id` | ... | **FAIL** |`), so a reader
        # of FAIL rows sees a failed check exactly as it sees a failed Floor.
        check_rows = [
            f"| `{cid}` | {detail} | {'**FAIL**' if verdict == 'FAIL' else verdict} |"
            for cid, verdict, detail in self.checks()
        ]
        if check_rows:
            body += "\n\n| check | detail | verdict |\n|---|---|---|\n" + "\n".join(
                check_rows
            )
        tail = (
            ("\n\n```\n" + "\n".join(x.strip() for x in extra[-3:]) + "\n```")
            if extra
            else ""
        )
        failed_block = (
            ("\n\n**Failed:**\n\n```\n" + "\n".join(named) + "\n```") if named else ""
        )
        return head + body + tail + failed_block + "\n"

    def annotations(self) -> list[str]:
        return [
            f"::error title={tid}::floor {floor}, observed {obs} (criterion {crit}, docs/standard/STANDARD.md)"
            for tid, crit, floor, obs, verdict in self.verdicts()
            if verdict == "FAIL"
        ]


def _env() -> dict:
    return {
        "os": platform.platform(),
        "python": platform.python_version(),
        "cpus": os.cpu_count(),
        "runner": "github" if os.environ.get("GITHUB_ACTIONS") else "local",
        "commit": _git("rev-parse", "--short", "HEAD"),
    }


def _git(*args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", *args], cwd=REPO, text=True, encoding="utf-8", errors="replace"
        ).strip()
    except Exception:
        return "unknown"


_PROGRESS_RE = re.compile(r"\[\s*\d+%\]\s*$")


class _ProgressEcho:
    """Which pytest lines the full tier prints while pytest runs.

    A progress line (`....  [ 30%]`) shows how far the run got, and a
    faulthandler dump names the test that was stuck: `Timeout (0:05:00)!`, then
    one block per thread (`Thread 0x...` or `Current thread 0x...` and indented
    `File` lines), the blocks separated by blank lines. The stuck test is in
    whichever block holds it, often not the first, so the dump ends only at the
    first line that is none of those. Everything else stays in the captured
    output and is reported at the end as before, so a passing run's log grows
    by the progress lines alone.
    """

    def __init__(self) -> None:
        self._in_dump = False

    def __call__(self, line: str) -> bool:
        if self._in_dump:
            if (
                not line.strip()
                or line[:1].isspace()
                or line.startswith(("Thread 0x", "Current thread 0x"))
                # Under xdist other workers keep reporting while one dumps, so
                # a progress line can land inside a dump; it must not end it.
                or _PROGRESS_RE.search(line)
            ):
                return True
            self._in_dump = False
        if line.startswith("Timeout ("):
            self._in_dump = True
            return True
        return bool(_PROGRESS_RE.search(line))


# pytest's faulthandler plugin dumps every thread's stack when one test runs
# longer than this. It is well under the CI job's `timeout-minutes`
# (`ci.test_job_timeout_minutes`), so a hang is named while the job still runs.
FAULTHANDLER_TIMEOUT_SECONDS = 300


def _run(
    cmd: list[str], *, env: dict | None = None, echo=None
) -> tuple[int, str, float]:
    """Run ``cmd`` and return (returncode, combined output, seconds).

    With ``echo`` (a line predicate), stdout and stderr are read as one stream
    and each line ``echo`` accepts is printed as it arrives. A CI job cancelled
    at its timeout keeps what was printed; a captured-only run kept nothing.
    """
    t0 = time.perf_counter()
    e = dict(os.environ)
    e.setdefault("PYTHONPATH", str(REPO / "src"))
    e.setdefault("PYTHONIOENCODING", "utf-8")
    # A tier is not a user: the tool calls it makes must not be reported to the
    # public savings total. Benchmark tiers ran outside the tests' network guard
    # and posted like any install (cicd C-23).
    e.setdefault("JCODEMUNCH_SHARE_SAVINGS", "0")
    if env:
        e.update(env)
    if echo is not None:
        chunks: list[str] = []
        with subprocess.Popen(
            cmd,
            cwd=REPO,
            env=e,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        ) as p:
            assert p.stdout is not None
            try:
                for line in p.stdout:
                    chunks.append(line)
                    if echo(line.rstrip("\r\n")):
                        print(line, end="" if line.endswith("\n") else "\n", flush=True)
            except BaseException:
                # subprocess.run kills the child on any exception; Popen's
                # __exit__ would wait on it forever instead.
                p.kill()
                raise
            rc = p.wait()
        return rc, "".join(chunks), time.perf_counter() - t0
    proc = subprocess.run(
        cmd,
        cwd=REPO,
        env=e,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, out, time.perf_counter() - t0


TOKENIZER_ASSET = "cl100k_base"


def warm_assets() -> bool:
    """Fetch the tokenizer's BPE asset OUTSIDE the pytest session (F-14).

    tiktoken downloads `cl100k_base` on first use and caches it per box. Under
    `tests/conftest.py::_no_network` that download raises, so on a fresh runner
    every test that counts tokens (schema budget, benchmark harness, negative
    evidence) fails in setup: 4 failed + 22 errors on the first CI run of this
    tier. A warm box never shows it. Warming here keeps the tests offline
    without marking a token-count test `network`.
    """
    rc, out, secs = _run(
        [PY, "-c", f"import tiktoken; tiktoken.get_encoding({TOKENIZER_ASSET!r})"]
    )
    print(
        f"== warm tokenizer asset {TOKENIZER_ASSET}: {'ok' if rc == 0 else 'FAILED'} {secs:.1f}s"
    )
    if rc != 0:
        print(out[-1500:])
    return rc == 0


def self_index(store: Path) -> str | None:
    """Index this repo into a FRESH store and return its repo id (F-15).

    The replay fixture's repo id is a hash of the absolute index path, which
    differs per box; `run_replay.py --repo/--storage-path` exist for exactly
    this and `replay.yml` already used them. The first bench run on CI did
    not and scored mrr 0.0 against a golden 1.0: no index, not a regression.
    A fresh store per run is also what makes the step deterministic locally.
    """
    # Absolute path (a relative one logs a warning to the same stream) and a
    # sentinel line, because stdout and stderr are merged by _run.
    code = (
        "from jcodemunch_mcp.tools.index_folder import index_folder;"
        f"r = index_folder(path={str(REPO)!r}, use_ai_summaries=False, incremental=False, storage_path={str(store)!r});"
        "print('REPO_ID=' + r['repo'])"
    )
    rc, out, secs = _run([PY, "-c", code])
    m = re.search(r"^REPO_ID=(\S+)$", out, re.M)
    rid = m.group(1) if m else ""
    if rc == 0 and not rid:
        rc = 1
    print(
        f"== self index -> {store}: {'ok ' + rid if rc == 0 else 'FAILED'} {secs:.1f}s"
    )
    if rc != 0:
        print(out[-1500:])
        return None
    return rid


_SUMMARY = re.compile(
    r"(?:(\d+) passed)?(?:, )?(?:(\d+) skipped)?(?:, )?(?:(\d+) failed)?"
)


#: A pytest short-summary row, anchored at COLUMN 0 (F-35). An indented line
#: that merely contains the word -- a traceback, an assertion string -- is not
#: a row, and only the anchor tells them apart.
_FAILED_ROW_RE = re.compile(r"^(FAILED|ERROR)\s+(\S+)")

#: How many ids a tier prints before DISCLOSING the remainder. A silently
#: shortened list would be F-35's own defect one layer down: a count is not a
#: diagnosis, and neither is a list that stops without saying so.
_FAILED_ID_CAP = 25

#: The prefix every tier puts on the lines `summary_markdown` collects. A
#: MARKER, not an indent: `_Tee` sees every printed line, including the raw
#: pytest tail, and an indented traceback line can begin with `FAILED ` or
#: `... `; nothing but `_failed_id_lines` prints a line beginning with this.
_FAILED_ID_PREFIX = "   - "


def _failed_rows(out: str) -> list[str]:
    """Every column-0 `FAILED`/`ERROR` row of a pytest run, in order, ONE per id.

    THE derivation. `_failed_ids` (the ids), `_failed_id_lines` (the console
    and the summary artifact) and `_annotate_failure` (the Checks tab) all
    read this list, so the three surfaces cannot disagree about which tests
    failed or how many. pytest can print an id twice (a rerun plugin, a
    duplicated summary section); the first row wins. `ERROR` counts: a test
    that errored at setup did not run, which is worse than one that failed
    (F-32's sdist guard).
    """
    rows: list[str] = []
    seen: set[str] = set()
    for ln in out.splitlines():
        m = _FAILED_ROW_RE.match(ln)
        if m and m.group(2) not in seen:
            seen.add(m.group(2))
            rows.append(ln.rstrip())
    return rows


def _failed_ids(out: str) -> list[str]:
    """The test ids of `_failed_rows`, in order."""
    return [_FAILED_ROW_RE.match(row).group(2) for row in _failed_rows(out)]


def _failed_id_lines(out: str) -> list[str]:
    """The lines a tier prints for a non-zero pytest run: one per row, marked,
    capped at `_FAILED_ID_CAP` with the remainder DISCLOSED by count."""
    rows = _failed_rows(out)
    lines = [
        f"{_FAILED_ID_PREFIX}{m.group(1)} {m.group(2)}"
        for m in (_FAILED_ROW_RE.match(row) for row in rows[:_FAILED_ID_CAP])
    ]
    if len(rows) > _FAILED_ID_CAP:
        lines.append(
            f"{_FAILED_ID_PREFIX}... {len(rows) - _FAILED_ID_CAP} more failures; see the log"
        )
    return lines


def _annotate_failure(title: str, out: str, *, max_lines: int = 8) -> None:
    """Surface a non-threshold failure (pytest, ruff, corpora) as check annotations.

    A Floor failure carries its own verdict line; a failing TEST or a lint
    error does not, and the first CI probe showed only "Process completed
    with exit code 1" in the Checks tab (docs/cicd/VERIFICATION.md). Printed
    only under GitHub Actions so local runs stay readable.
    """
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    failed = _failed_rows(out)
    lines = (
        failed[:max_lines]
        if failed
        else [ln.strip() for ln in out.strip().splitlines()[-max_lines:]]
    )
    for ln in lines:
        print(f"::error title={title}::{ln[:400]}")
    if len(failed) > max_lines:
        print(f"::error title={title}::... {len(failed) - max_lines} more; see the log")


#: Most characters of a failure report; the rest is cut and DISCLOSED.
_FAILURE_REPORT_MAX_CHARS = 200_000

#: A pytest section header: `==== NAME ====`.
_SECTION_RE = re.compile(r"^=+ (.+?) =+$")
_KEPT_SECTIONS = ("ERRORS", "FAILURES", "short test summary info")
#: Every section pytest (or a plugin this suite loads) prints after the ones
#: kept. ⚠⚠ A section ends ONLY on one of these names: captured output inside
#: FAILURES can print its own `=== banner ===`, and ending on any `=` line
#: dropped every later traceback (review). `tests coverage` is pytest-cov 7's
#: header; `---------- coverage:` (below) is the older one.
_OTHER_SECTIONS = (
    "warnings summary",
    "tests coverage",
    "PASSES",
    "slowest durations",
    "rerun test summary info",
    "xfailures",
    "xpasses",
)

#: Lines kept from a red run that printed NO kept section (an INTERNALERROR, a
#: coverage-floor failure): the reason is somewhere in the tail.
_FAILURE_TAIL_LINES = 80

#: Reports the pytest tiers recorded this process, written by `--failures`.
_FAILURE_REPORTS: list[str] = []


def _failure_report(out: str) -> str:
    """pytest's ERRORS, FAILURES and short-summary sections, verbatim; "" when
    there are none (harness F-26).

    F-35 put the failed IDS in the artifact; the REASON stayed in a console
    tail that nobody logs, behind the coverage table. A Windows-only watcher
    failure went unexplained twice in the local full tier because of it. The
    coverage table and the warnings are dropped: they are the bulk of a red
    run's output and explain nothing about a failure.
    """
    kept: list[str] = []
    keep = False
    final = ""
    for ln in out.splitlines():
        m = _SECTION_RE.match(ln.strip())
        name = m.group(1).strip() if m else None
        if name in _KEPT_SECTIONS:
            keep = True
        elif name in _OTHER_SECTIONS or ln.startswith("---------- coverage:"):
            keep = False
        if keep:
            kept.append(ln)
        elif re.search(r"\b(passed|failed|error)\b", ln) and " in " in ln:
            final = ln
    if not kept:
        return ""
    if final:
        kept.append(final)
    text = "\n".join(kept) + "\n"
    if len(text) > _FAILURE_REPORT_MAX_CHARS:
        cut = len(text) - _FAILURE_REPORT_MAX_CHARS
        text = (
            text[:_FAILURE_REPORT_MAX_CHARS]
            + f"\n... {cut} characters cut; see the console\n"
        )
    return text


def _record_failure_report(out: str) -> None:
    """Keep a red pytest run's report for `--failures`. Called only on a
    non-zero run, so an empty report means pytest printed no FAILURES/ERRORS
    section (an INTERNALERROR, a coverage floor) and the tail is kept instead:
    a red run never leaves the file absent (review)."""
    report = _failure_report(out)
    if not report:
        tail = out.splitlines()[-_FAILURE_TAIL_LINES:]
        report = (
            f"(no FAILURES or ERRORS section; the last {len(tail)} lines of output)\n"
            + "\n".join(tail)
            + "\n"
        )
    _FAILURE_REPORTS.append(report)


def _pytest_summary(out: str) -> dict:
    line = ""
    for ln in out.splitlines()[::-1]:
        if re.search(r"\b(passed|failed|error)\b", ln) and (" in " in ln):
            line = ln
            break

    def grab(word: str) -> int:
        m = re.search(rf"(\d+) {word}", line)
        return int(m.group(1)) if m else 0

    return {
        "passed": grab("passed"),
        "skipped": grab("skipped"),
        "failed": grab("failed") + grab("error"),
        "line": line.strip(),
    }


def _xdist_args() -> list[str]:
    """Probe the interpreter that will RUN pytest, not this one.

    First run of the fast tier under a bare `python -m harness` took 110 s
    serial and failed its own 90 s ceiling: the conda interpreter had no
    xdist while `.venv` did. `uv run python -m harness` is the documented
    spelling; a serial fallback is announced so a ceiling failure reads as
    "wrong interpreter", not "slow tests" (FINDINGS F-12).
    """
    probe = subprocess.run([PY, "-c", "import xdist"], capture_output=True)
    if probe.returncode == 0:
        return ["-n", "auto", "--dist", "loadfile"]
    print(
        f"[harness] WARNING: pytest-xdist not importable by {PY}; running SERIAL. "
        "Use `uv run python -m harness` (the .venv has xdist).",
        file=sys.stderr,
    )
    return []


# --------------------------------------------------------------------------- measurers
# Each returns the OBSERVED value for a threshold id, or None when it can only be
# established by a test/harness the tier runs (the verdict then comes from that
# run's exit code, and `check` says so).


def _m_languages_registry() -> int:
    from jcodemunch_mcp.parser.languages import LANGUAGE_REGISTRY

    return len(LANGUAGE_REGISTRY)


def _m_languages_extensions() -> int:
    from jcodemunch_mcp.parser.languages import LANGUAGE_EXTENSIONS

    return len(LANGUAGE_EXTENSIONS)


def _m_counter_saving() -> float:
    b = json.loads(
        (REPO / "benchmarks" / "schema_baseline.json").read_text(encoding="utf-8")
    )
    return round(1 - b["counter_full"] / b["full_full"], 4)


def _m_claude_md() -> int:
    return len((REPO / "CLAUDE.md").read_text(encoding="utf-8"))


def _m_core_compact() -> int:
    """Identical method to tests/test_schema_budget.py::test_live_core_compact (cl100k, live build)."""
    import tiktoken
    from jcodemunch_mcp import config as config_module
    from jcodemunch_mcp.server import _build_tools_list

    enc = tiktoken.get_encoding("cl100k_base")
    cfg = config_module._GLOBAL_CONFIG  # type: ignore[attr-defined]
    original = {k: cfg.get(k) for k in ("tool_profile", "compact_schemas")}
    try:
        cfg["tool_profile"] = "core"
        cfg["compact_schemas"] = True
        tools = _build_tools_list()
        payload = [
            {"name": t.name, "description": t.description, "inputSchema": t.inputSchema}
            for t in tools
        ]
        return len(enc.encode(json.dumps(payload, separators=(",", ":"))))
    finally:
        for k, v in original.items():
            if v is None:
                cfg.pop(k, None)
            else:
                cfg[k] = v


def _m_route_control() -> float:
    """Same computation as tests/test_catalog_moratorium.py::_control_at_1 over the committed artifact."""
    bench = REPO / "benchmarks" / "route_recall"
    holdout = json.loads((bench / "holdout_results.json").read_text(encoding="utf-8"))
    corpus = json.loads((bench / "holdout.json").read_text(encoding="utf-8"))
    mirrors = {q["q"]: q.get("mirrors", "control") for q in corpus["queries"]}
    rows = [r for r in holdout["per_query"] if mirrors.get(r["query"]) == "control"]
    hits = sum(1 for r in rows if r["route_rank"] == 1)
    return round(100.0 * hits / len(rows), 1)


def _m_rust(bucket: str):
    def f() -> int:
        r = json.loads(
            (REPO / "benchmarks" / "rust_fidelity" / "results.json").read_text(
                encoding="utf-8"
            )
        )
        s = r.get("summary", r)
        return int(s[bucket])

    return f


def _m_racket(bucket: str):
    def f() -> int:
        r = json.loads(
            (REPO / "benchmarks" / "racket_fidelity" / "results.json").read_text(
                encoding="utf-8"
            )
        )
        s = r.get("summary", r)
        return int(s[bucket])

    return f


def _m_goldset_recall() -> float:
    r = json.loads(
        (REPO / "benchmarks" / "provenance" / "channel_accuracy.json").read_text(
            encoding="utf-8"
        )
    )
    chans = r.get("channels", r)
    vals = [
        v["recall"] for v in chans.values() if isinstance(v, dict) and "recall" in v
    ]
    return min(vals)


def _m_ci_timeout() -> int:
    text = (REPO / ".github" / "workflows" / "pr-gate.yml").read_text(encoding="utf-8")
    # The FULL job's ceiling, not the first job's: the block after `  full:`.
    m = re.search(r"^  full:\n(?:.*\n)*?\s+timeout-minutes:\s*(\d+)", text, re.M)
    return int(m.group(1)) if m else 10**6


def _measure_types() -> int:
    """pyright error count over src/ (STANDARD N3, types half). Ratchet: may only fall."""
    # One platform, whatever box runs it: unpinned, pyright checks the host's
    # `sys.platform` branches, and main b411e191 read 359 pinned to Linux, 365
    # unpinned on Windows. Linux is what CI's ubuntu job measures.
    rc, out, _ = _run(
        ["uvx", "pyright@1.1.405", "src/", "--pythonplatform", "Linux", "--outputjson"]
    )
    try:
        data = json.loads(out[out.index("{") : out.rindex("}") + 1])
        return int(data["summary"]["errorCount"])
    except Exception:
        print(out[-1500:])
        raise SystemExit(
            "pyright did not produce a summary; the count is UNKNOWN and UNKNOWN blocks"
        )


AUDIT_ALLOWLIST = HERE / "audit-allowlist.json"


def _measure_deps() -> int:
    """Known advisories in the RUNTIME dependency set, extras included (criterion 8), minus unexpired allowlist entries.

    pip-audit (OSV/PyPI) reports no severity, so the Floor counts every
    advisory; an entry in harness/audit-allowlist.json needs an id, a reason
    and an `expires` date, after which it counts again.
    """
    import tempfile

    req = Path(tempfile.mkdtemp(prefix="harness-audit-")) / "requirements.txt"
    rc, out, _ = _run(
        [
            "uv",
            "export",
            "--no-dev",
            # Every extra a user can install (`[semantic]`, `[http]`, `[all]`...),
            # not only the base install. pip-audit evaluates each pin's markers
            # for the interpreter AND platform it runs on (CI: ubuntu, Python
            # 3.12), so a pin limited to another Python version or another
            # platform (a win32-only pin on CI) is not audited here.
            "--all-extras",
            "--no-hashes",
            "--format",
            "requirements-txt",
            "-o",
            str(req),
        ]
    )
    if rc != 0 or not req.exists():
        print(out[-1500:])
        raise SystemExit(
            "uv export failed; the dependency set is UNKNOWN and UNKNOWN blocks"
        )
    rc, out, _ = _run(
        [
            "uvx",
            "pip-audit@2.9.0",
            "-r",
            str(req),
            "-f",
            "json",
            "--progress-spinner",
            "off",
        ]
    )
    try:
        data = json.loads(out[out.index("{") : out.rindex("}") + 1])
    except Exception:
        print(out[-1500:])
        raise SystemExit(
            "pip-audit did not produce JSON; the advisory count is UNKNOWN and UNKNOWN blocks"
        )
    allow = {}
    if AUDIT_ALLOWLIST.exists():
        today = time.strftime("%Y-%m-%d")
        for e in json.loads(AUDIT_ALLOWLIST.read_text(encoding="utf-8")).get(
            "allow", []
        ):
            if e.get("expires", "") >= today and e.get("reason"):
                allow[e["id"]] = e
    count = 0
    for dep in data.get("dependencies", []):
        for v in dep.get("vulns", []):
            tag = f"{dep['name']}=={dep['version']} {v['id']} fix={','.join(v.get('fix_versions') or []) or 'none'}"
            if v["id"] in allow:
                print(f"   allowlisted until {allow[v['id']]['expires']}: {tag}")
            else:
                print(f"   advisory: {tag}")
                count += 1
    return count


NETWORK_MEASURERS = {"types.error_max": _measure_types, "deps.vuln_max": _measure_deps}

MEASURERS = {
    "languages.registry_min": _m_languages_registry,
    "languages.extensions_min": _m_languages_extensions,
    "counter.saving_min": _m_counter_saving,
    "claude_md.max_chars": _m_claude_md,
    "schema.core_compact_ceiling": _m_core_compact,
    "route.control_at1": _m_route_control,
    "fidelity.rust.extra": _m_rust("extra"),
    "fidelity.rust.wrong_span": _m_rust("wrong_span"),
    "fidelity.rust.undercount": _m_rust("undercount"),
    "fidelity.rust.qual_mismatch": _m_rust("qual_mismatch"),
    "fidelity.racket.extra": _m_racket("extra"),
    "fidelity.racket.wrong_span": _m_racket("wrong_span"),
    "goldset.recall_min": _m_goldset_recall,
    "ci.test_job_timeout_minutes": _m_ci_timeout,
}

# Thresholds whose verdict is carried by a test or harness exit code rather than
# a value the runner can read on its own.
DELEGATED = {
    "replay.max_relative_drop": "benchmarks/replay/run_replay.py --gate (bench tier; pr-gate.yml stage 4)",
    "schema.drift_tolerance": "tests/test_schema_budget.py (fast tier)",
    "token.grand_ratio_vs_grep": "benchmarks/harness/run_benchmark.py --floor (bench tier, network)",
    "token.per_repo_rise_max": "benchmarks/harness/run_benchmark.py --floor (bench tier, network)",
    "coverage.min": "pytest --cov-fail-under (full tier)",
    "suite.fast_seconds": "this runner, fast tier wall clock",
    "suite.fast_seconds_ci": "harness fast tier on a GitHub-hosted runner",
    "suite.full_seconds": "this runner, full tier wall clock",
    "ci.skips_ubuntu": "this runner / pr-gate.yml full tier, pytest summary",
    "ci.skips_windows": "this runner / pr-gate.yml full tier, pytest summary",
    "ci.skips_macos": "this runner on macOS, full tier, pytest summary",
    "suite.full_seconds_ci_windows": "harness full tier on a GitHub windows runner",
    "suite.full_seconds_ci_ubuntu_ctrace": "harness full tier on a GitHub ubuntu runner where coverage runs its C tracer",
    "suite.full_seconds_ci_ubuntu_sysmon": "harness full tier on a GitHub ubuntu runner where coverage runs its sysmon core",
    "suite.fast_skips_max": "harness fast tier, pytest summary",
}


def check(
    tid: str, *, stamp: bool = False, explicit: bool = False
) -> tuple[bool | None, object]:
    e = T.get(tid)
    if tid == RA.TID:
        # N8: the clock, the environment and the checkout decide this one, and
        # a run where it does not apply prints why instead of a PASS.
        age = RA.measure()
        print(RA.describe(age))
        ok = RA.verdict(age)
        if stamp and ok is not None and age.hours is not None:
            _stamp(tid, age.hours)
        return ok, age.hours
    if tid in NETWORK_MEASURERS and not explicit:
        print(
            f"{tid:<40} crit {e['criterion']:<3} floor {e['comparator']} {e['floor']!s:<12} delegated to `python -m harness check {tid}` (network; pr-gate.yml stage 1)"
        )
        return None, None
    if tid in NETWORK_MEASURERS:
        observed = NETWORK_MEASURERS[tid]()
        ok = T.passes(tid, observed)
        print(T.verdict_line(tid, observed))
        if stamp:
            _stamp(tid, observed)
        return ok, observed
    if tid in MEASURERS:
        observed = MEASURERS[tid]()
        ok = T.passes(tid, observed)
        print(T.verdict_line(tid, observed))
        if stamp:
            _stamp(tid, observed)
        return ok, observed
    if not DELEGATED.get(tid, "").startswith("this runner"):
        print(
            f"{tid:<40} crit {e['criterion']:<3} floor {e['comparator']} {e['floor']!s:<12} delegated to {DELEGATED.get(tid, '?')}"
        )
    return None, None


def _stamp(tid: str, observed: object) -> None:
    data = json.loads(T.THRESHOLDS_PATH.read_text(encoding="utf-8"))
    for e in data["thresholds"]:
        if e["id"] == tid:
            e["measured"] = {
                "value": observed,
                "commit": _git("rev-parse", "--short", "HEAD"),
                "date": time.strftime("%Y-%m-%d"),
                "env": platform.platform(),
            }
    T.THRESHOLDS_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def offline_checks(stamp: bool = False) -> tuple[bool, list[dict]]:
    ok_all = True
    rows = []
    for tid in T.load(announce=False):
        ok, obs = check(tid, stamp=stamp)
        rows.append(
            {
                "id": tid,
                "floor": T.floor(tid),
                "observed": obs,
                "verdict": "PASS"
                if ok
                else (
                    "FAIL"
                    if ok is False
                    else ("NOT EVALUATED" if tid == RA.TID else "DELEGATED")
                ),
            }
        )
        if ok is False:
            ok_all = False
    return ok_all, rows


def _skips_floor_id() -> str:
    """Which N7 skip ceiling this platform's full tier is judged by.

    macOS skips more than Linux (Windows-only tests, and the optional numpy,
    PIL and onnxruntime imports), so it has its own ceiling rather than
    borrowing the ubuntu one.
    """
    if sys.platform.startswith("win"):
        return "ci.skips_windows"
    if sys.platform == "darwin":
        return "ci.skips_macos"
    return "ci.skips_ubuntu"


def _coverage_core_env() -> dict:
    """The coverage core the full tier asks pytest for (see `tier_full`)."""
    return {"COVERAGE_CORE": os.environ.get("COVERAGE_CORE", "sysmon")}


def _coverage_core() -> str | None:
    """The core coverage will actually run under the full tier, or None if unknown.

    Asks coverage's own `Core` with the environment `tier_full` passes, so the
    answer is coverage's decision (sysmon, or its fallback where
    `sys.monitoring` is not usable), not a copy of it keyed on the Python
    version.
    """
    try:
        from coverage.config import read_coverage_config
        from coverage.core import Core

        def quiet(*_a, **_k):
            return None

        cfg = read_coverage_config(config_file=False, warn=quiet)
        cfg.core = _coverage_core_env()["COVERAGE_CORE"]
        core = Core(
            warn=quiet, debug=None, config=cfg, dynamic_contexts=False, metacov=False
        )
        return {
            "SysMonitor": "sysmon",
            "CTracer": "ctrace",
            "PyTracer": "pytrace",
        }.get(core.tracer_class.__name__)
    except Exception as exc:
        # UNKNOWN: the caller keeps the tighter Floor. Said on stderr so a
        # surprising Floor choice has a visible cause.
        print(
            f"   coverage core: unknown ({type(exc).__name__}: {exc})", file=sys.stderr
        )
        return None


def _fast_wall_floor_id() -> str:
    """Which fast-tier wall Floor this runner is judged by.

    `suite.fast_seconds` was set from one 49.35 s fast tier on the measuring
    box. CI fast-tier legs ran 42 to 93 s over two weeks, 48 to 93 s on one day,
    and two failed it with every test passing (#1502), so a GitHub-hosted runner has
    its own Floor (2026-11-21). Every non-CI run keeps the tighter one.
    """
    if os.environ.get("GITHUB_ACTIONS"):
        return "suite.fast_seconds_ci"
    return "suite.fast_seconds"


def _full_wall_floor_id() -> str:
    """Which full-tier wall Floor this runner is judged by.

    A GitHub-hosted windows runner is ~3x this box on the full tier
    (docs/cicd/FINDINGS.md C-9). An ubuntu leg where coverage runs its C tracer
    (Python 3.10 and 3.11, where `sys.monitoring` is not usable) has its own
    Floor (L-232): the 3.10 leg's median sat just under the shared one and
    tripped it with every test passing, and the 3.11 leg runs the same tracer.
    A sysmon ubuntu leg has its own Floor too (2026-11-21): main.yml's 3.12
    leg failed the shared one on three of eight runs with every test passing.
    Every non-CI run keeps `suite.full_seconds`. An unknown core keeps the
    shared Floor, the tightest of the three.
    """
    if os.environ.get("GITHUB_ACTIONS"):
        if sys.platform.startswith("win"):
            return "suite.full_seconds_ci_windows"
        if sys.platform.startswith("linux"):
            core = _coverage_core()
            if core == "ctrace":
                return "suite.full_seconds_ci_ubuntu_ctrace"
            if core == "sysmon":
                return "suite.full_seconds_ci_ubuntu_sysmon"
    return "suite.full_seconds"


# --------------------------------------------------------------------------- tiers


def tier_fast(result: dict) -> bool:
    t0 = time.perf_counter()
    ok = True
    print("== corpora checksums")
    bad = C.verify()
    _check(
        "check.corpora_checksums",
        not bad,
        f"{len(bad)} mismatched: " + "; ".join(bad)
        if bad
        else "all pinned corpora match",
    )
    if bad:
        ok = False
        for b in bad:
            print("  MISMATCH", b)
        _annotate_failure("fast tier: corpus checksum", "\n".join(bad))
    else:
        print("  all pinned corpora match harness/corpora.json")
    warm_fast = warm_assets()
    _check("check.assets_warm", warm_fast, "tiktoken asset")
    if not warm_fast:
        ok = False
    files = TIERS["fast"]
    print(f"== fast tier: {len(files)} files")
    rc, out, secs = _run(
        [PY, "-m", "pytest", *files, "-q", "-p", "no:cacheprovider", *_xdist_args()]
    )
    summ = _pytest_summary(out)
    print("  ", summ["line"])
    _check("check.pytest_exit", rc == 0, f"exit {rc}: {summ['line']}")
    if rc != 0:
        ok = False
        print(out[-4000:])
        for ln in _failed_id_lines(out):
            print(ln)
        _annotate_failure("fast tier: pytest", out)
        _record_failure_report(out)
    # A skip ceiling here too: a rebuilt .venv without the watch extra took
    # this tier from 7 skips to 112 at exit 0 (2026-09-03, the 08-28 shape).
    print(T.verdict_line("suite.fast_skips_max", summ["skipped"]))
    if not T.passes("suite.fast_skips_max", summ["skipped"]):
        ok = False
    print("== ruff check src/")
    rc2, out2, _ = _run([PY, "-m", "ruff", "check", "src/"])
    print("  ", out2.strip().splitlines()[-1] if out2.strip() else "")
    _check(
        "check.ruff_src",
        rc2 == 0,
        f"exit {rc2}: " + (out2.strip().splitlines()[-1] if out2.strip() else ""),
    )
    if rc2 != 0:
        ok = False
        print(out2[-3000:])
        _annotate_failure("fast tier: ruff check src/", out2)
    print("== offline thresholds")
    ok3, rows = offline_checks()
    ok = ok and ok3
    for u in TIERS.get("unclear", []):
        print(f"REVIEW  {u['path']}: {u['question']}")
    wall = time.perf_counter() - t0
    fid = _fast_wall_floor_id()
    fl = T.floor(fid)
    print(T.verdict_line(fid, round(wall, 2)))
    if wall > fl:
        ok = False
    result["tiers"]["fast"] = {
        "seconds": round(wall, 2),
        **{k: summ[k] for k in ("passed", "skipped", "failed")},
        "ruff_ok": rc2 == 0,
    }
    result["thresholds"] = rows
    return ok


def tier_full(
    result: dict, coverage: bool = True, wall_out: "str | None" = None
) -> bool:
    """All of tests/. `coverage=False` (`--no-coverage`) runs it uninstrumented.

    ⚠ Only for legs where another leg gates the same Floor: each full leg checks
    `coverage.min` for itself and nothing combines them, so the windows 3.10 and
    3.11 legs (C tracer, F-38) drop it while six legs keep it
    (`tests/test_full_tier_no_coverage.py`).
    """
    t0 = time.perf_counter()
    cov = T.floor("coverage.min")
    warm_ok = warm_assets()
    if coverage:
        print(f"== full tier: tests/ with --cov-fail-under={cov}")
    else:
        print("== full tier: tests/ without coverage (--no-coverage)")
    # ⚠⚠ **Coverage's C tracer was ~40% of this tier's wall clock (#740).** The
    # measurement is `docs/harness/FINDINGS.md` F-32, written from
    # `.claude/state/evidence/740_measurement.json` and not restated here -- an
    # earlier version of this comment carried its own copy of the figures, which
    # review found to be the fastest of five samples with the other four
    # unreconciled. Four runs, same box and tree: ctrace twice, sysmon, and
    # uninstrumented; sysmon's instrumentation costs about 5 s where ctrace's
    # costs about 135 s.
    #
    # ⚠⚠ **The coverage NUMBER is not weakened, and a CONTROL shows it rather
    # than an assertion:** ctrace disagreed with ITSELF by more missed lines
    # across two runs than it disagreed with sysmon, every delta inside the async
    # dispatcher, statements identical throughout. `coverage.min` is itself a
    # Floor, and a tracer counting fewer lines as missed would be a loosening by
    # a side door, so equality could not simply be asserted.
    #
    # ⚠ NOT version-gated here. coverage checks `sys.monitoring`, branch support,
    # dynamic contexts and concurrency, then warns and falls back to its default
    # core (`coverage/core.py`, slug `no-sysmon`), so the 3.10 and 3.11 legs
    # measure exactly as before. A `sys.version_info` test here would be a second
    # copy of that decision, wrong the first time coverage widens support.
    #
    # ⚠ `setdefault`, so `COVERAGE_CORE=ctrace ... -m harness full` still forces
    # the old tracer -- the comparison above has to stay reproducible by whoever
    # doubts it.
    cov_env = _coverage_core_env()
    rc, out, secs = _run(
        [
            PY,
            "-m",
            "pytest",
            "tests/",
            "-q",
            "-p",
            "no:cacheprovider",
            *_xdist_args(),
            "--tb=short",
            "-o",
            f"faulthandler_timeout={FAULTHANDLER_TIMEOUT_SECONDS}",
            *(
                ["--cov=src", "--cov-report=term", f"--cov-fail-under={cov}"]
                if coverage
                else []
            ),
        ],
        env=cov_env,
        echo=_ProgressEcho(),
    )
    summ = _pytest_summary(out)
    print("  ", summ["line"])
    _check("check.assets_warm", warm_ok, "tiktoken asset")
    _check("check.pytest_exit", rc == 0, f"exit {rc}: {summ['line']}")
    ok = rc == 0 and warm_ok
    if rc != 0:
        print(out[-6000:])
        # F-35: the tail above can lose the short summary behind the coverage
        # table, and `summary_markdown` never kept a column-0 row anyway. The
        # names, in the form the artifact collects.
        for ln in _failed_id_lines(out):
            print(ln)
        _annotate_failure("full tier: pytest", out)
        _record_failure_report(out)
    m = re.search(r"^TOTAL\s+\d+\s+\d+\s+(\d+)%", out, re.M) if coverage else None
    cov_obs = int(m.group(1)) if m else None
    if not coverage:
        _not_measured(
            "coverage.min",
            "--no-coverage: this leg ran uninstrumented; the Floor is gated on the legs that measure it",
        )
    elif cov_obs is not None:
        print(T.verdict_line("coverage.min", cov_obs))
    sid = _skips_floor_id()
    print(T.verdict_line(sid, summ["skipped"]))
    if not T.passes(sid, summ["skipped"]):
        ok = False
    wall = time.perf_counter() - t0
    wid = _full_wall_floor_id()
    if wall_out is None:
        print(T.verdict_line(wid, round(wall, 2)))
        if wall > T.floor(wid):
            ok = False
    elif wid != WALL_MEDIAN_FLOOR:
        # No aggregate judges this Floor, so dropping the leg's gate would leave
        # its wall judged by nothing. Refuse, and keep the leg's own verdict.
        _check(
            "check.wall_out",
            False,
            f"--wall-out is for {WALL_MEDIAN_FLOOR} legs only; this leg is judged by {wid}",
        )
        print(T.verdict_line(wid, round(wall, 2)))
        ok = False
    else:
        # i1809: the windows legs are judged together, on their median, by
        # `harness wall-median`. This leg reports and does not gate its wall;
        # tests, coverage and skips above still gate it.
        Path(wall_out).parent.mkdir(parents=True, exist_ok=True)
        Path(wall_out).write_text(
            json.dumps(
                {
                    "floor_id": wid,
                    "wall": round(wall, 2),
                    "python": platform.python_version(),
                    "platform": sys.platform,
                }
            ),
            encoding="utf-8",
        )
        _reported(
            wid,
            f"{round(wall, 2)} s; judged on the median of the run's windows legs by "
            f"`harness wall-median` (floor {T.get(wid)['comparator']} {T.floor(wid)})",
        )
    result["tiers"]["full"] = {
        "seconds": round(wall, 2),
        **{k: summ[k] for k in ("passed", "skipped", "failed")},
        "coverage_pct": cov_obs,
    }
    return ok


def wall_median(legs_dir: Path, expect: int) -> int:
    """Judge `WALL_MEDIAN_FLOOR` on the median of the legs' `--wall-out` reports (i1809).

    ⚠ Fails unless exactly `expect` legs reported: a cancelled leg writes
    nothing, and a median over the survivors would let the slowest leg vanish
    from the population it was slowest in. No median is printed then, so a
    reader cannot mistake a partial one for the run's.
    """
    import statistics

    reports = []
    bad = []
    for f in sorted(legs_dir.rglob("*.json")) if legs_dir.is_dir() else []:
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            wall = float(rec["wall"])
            fid = rec["floor_id"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            bad.append(f"{f.name}: {type(exc).__name__}")
            continue
        if fid != WALL_MEDIAN_FLOOR:
            bad.append(f"{f.name}: floor_id {fid}")
            continue
        reports.append((f.parent.name or f.name, rec.get("python", "?"), wall))
    for name, py, wall in reports:
        _reported(WALL_MEDIAN_FLOOR, f"{name} (python {py}): {wall} s")
    if bad:
        _check("check.wall_reports", False, "unreadable or foreign: " + "; ".join(bad))
        return 1
    if len(reports) != expect:
        _check(
            "check.wall_legs",
            False,
            f"{len(reports)} of {expect} legs reported; a leg that did not report "
            "(cancelled or failed before the tier ended) leaves no median to judge",
        )
        return 1
    _check("check.wall_legs", True, f"{len(reports)} of {expect} legs reported")
    med = round(statistics.median(w for _, _, w in reports), 2)
    print(T.verdict_line(WALL_MEDIAN_FLOOR, med))
    ok = T.passes(WALL_MEDIAN_FLOOR, med)
    print("HARNESS", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def tier_bench(result: dict, *, offline: bool, write_results: bool = False) -> bool:
    t0 = time.perf_counter()
    ok = True
    arts: dict = {}
    for step in TIERS["bench"]:
        if step.get("network") and offline:
            print(f"== {step['name']}: SKIPPED (--offline; needs network)")
            _check(f"check.bench_{step['name']}", None, "offline; needs network")
            arts[step["name"]] = {"skipped": "offline"}
            continue
        cmd = list(step["cmd"])
        # F-23: a step's tracked artifact is written to scratch and copied into
        # the tree only under --write-results; a plain run on a branch leaves
        # the tracked file alone (latest.json was already scratch-first, W-29).
        scratch_art = None
        if step.get("artifact"):
            import tempfile

            scratch_art = (
                Path(tempfile.mkdtemp(prefix="harness-artifact-"))
                / Path(step["artifact"]).name
            )
            cmd = [str(scratch_art) if c == step["artifact"] else c for c in cmd]
        if step.get("self_index"):
            import shutil
            import tempfile

            store = Path(tempfile.mkdtemp(prefix="harness-self-index-"))
            rid = self_index(store)
            if rid is None:
                _check(f"check.bench_{step['name']}", False, "self index failed")
                ok = False
                arts[step["name"]] = {
                    "rc": 1,
                    "seconds": 0.0,
                    "tail": "self index failed",
                }
                shutil.rmtree(store, ignore_errors=True)
                continue
            cmd += ["--repo", rid, "--storage-path", str(store)]
        print(f"== {step['name']}: {' '.join(cmd)}")
        rc, out, secs = _run([PY, *cmd])
        if step.get("self_index"):
            shutil.rmtree(store, ignore_errors=True)
        lines = out.strip().splitlines()
        tail = "\n".join(lines[-3:])
        # F-24: every Floor verdict the step printed reaches the tee, not only
        # the three-line tail (measure.py prints its six verdicts last, and the
        # summary carried two of them). The tail shown excludes the verdicts so
        # none is printed twice; the record keeps the raw tail for the log.
        verdicts = [ln for ln in lines if _VERDICT_RE.match(ln.strip())]
        rest = [ln for ln in lines if not _VERDICT_RE.match(ln.strip())]
        shown = verdicts + rest[-3:]
        print(f"   rc={rc} {secs:.1f}s\n   " + "\n   ".join(shown))
        arts[step["name"]] = {"rc": rc, "seconds": round(secs, 2), "tail": tail}
        _check(f"check.bench_{step['name']}", rc == 0, f"exit {rc}")
        if rc != 0:
            ok = False
        else:
            # A step that judges its Floors by printing verdict lines must
            # print one for every Floor it declares. A step that stopped
            # writing a key exits 0 with every verdict it did print green
            # (LEDGER L-314 review), so the Floor went unjudged. Steps that
            # print no verdict lines judge their Floors another way and are
            # not this check's to grade.
            judged = {
                m.group(1)
                for m in (_VERDICT_RE.match(v.strip()) for v in verdicts)
                if m
            }
            unjudged = [t for t in step.get("thresholds", []) if t not in judged]
            if judged and not unjudged:
                _check(
                    f"check.bench_{step['name']}_judged",
                    True,
                    f"{len(judged)} Floor verdicts printed",
                )
            if judged and unjudged:
                print(
                    f"   UNJUDGED: {step['name']} declares {unjudged} and printed no verdict for them"
                )
                _check(
                    f"check.bench_{step['name']}_judged",
                    False,
                    f"no verdict for {', '.join(unjudged)}",
                )
                ok = False
        if step.get("restore"):
            subprocess.run(["git", "checkout", "--", *step["restore"]], cwd=REPO)
        if scratch_art is not None:
            dest = REPO / step["artifact"]
            failed_dest = dest.with_name(dest.stem + ".failed" + dest.suffix)
            if rc == 0 and scratch_art.exists():
                arts[step["name"]] = json.loads(scratch_art.read_text(encoding="utf-8"))
                if write_results:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(scratch_art.read_bytes())
                    failed_dest.unlink(missing_ok=True)
            elif scratch_art.exists():
                # LEDGER L-72: a red run's measurement is the evidence (F-19), so
                # it rides in the result and, under --write-results, BESIDE the
                # tracked file -- never over it: the tracked copy is the last
                # accepted weekly result, and CI used to upload it under the
                # failing run's name while this measurement was deleted below.
                try:
                    arts[step["name"]]["measurement"] = json.loads(
                        scratch_art.read_text(encoding="utf-8")
                    )
                except (OSError, ValueError):
                    arts[step["name"]]["measurement_unreadable"] = True
                if write_results:
                    failed_dest.parent.mkdir(parents=True, exist_ok=True)
                    failed_dest.write_bytes(scratch_art.read_bytes())
            import shutil

            shutil.rmtree(scratch_art.parent, ignore_errors=True)
    wall = time.perf_counter() - t0
    result["tiers"]["bench"] = {"seconds": round(wall, 2), "ok": ok}
    result["artifacts"] = arts
    return ok


def write_results(result: dict, path: Path | None = None) -> Path:
    """Write the run's result: the tracked `latest.json`, or `path` when given.

    A caller's `path` (`--results-out`) is how a branch run hands THIS run's
    numbers to `scripts/pr_bench_comment.py` without touching the tracked file
    (workflow FINDINGS W-52: the table read the tracked file a plain run had
    not written, and compared the base ref with itself).
    """
    if path is None:
        RESULTS_DIR.mkdir(exist_ok=True)
        p = RESULTS_DIR / "latest.json"
    else:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m harness")
    ap.add_argument(
        "command",
        nargs="?",
        default="all",
        choices=[
            "fast",
            "full",
            "bench",
            "all",
            "check",
            "threshold",
            "thresholds",
            "corpora",
            "warm",
            "wall-median",
        ],
    )
    ap.add_argument("id", nargs="?")
    ap.add_argument(
        "--stamp",
        action="store_true",
        help="check: write the observed value into thresholds.json `measured`",
    )
    ap.add_argument(
        "--offline", action="store_true", help="bench: skip steps that need the network"
    )
    ap.add_argument(
        "--write-results", action="store_true", help="write harness/results/latest.json"
    )
    ap.add_argument(
        "--results-out",
        metavar="PATH",
        help="write this run's result JSON to PATH; tracked files are not touched",
    )
    ap.add_argument(
        "--pin",
        action="store_true",
        help="corpora: (re)write harness/corpora.json checksums",
    )
    ap.add_argument(
        "--summary",
        metavar="FILE",
        help="append a Markdown table of every verdict line to FILE (GitHub step summary)",
    )
    ap.add_argument(
        "--failures",
        metavar="FILE",
        help="write a red pytest tier's FAILURES/ERRORS/short-summary sections to FILE; "
        "removes FILE on a run with none",
    )
    ap.add_argument(
        "--no-coverage",
        action="store_true",
        help="full: run tests/ without coverage; coverage.min reports NOT MEASURED",
    )
    ap.add_argument(
        "--wall-out",
        metavar="PATH",
        help="full, windows legs: write this leg's wall to PATH and report it without gating "
        "(judged across legs by `wall-median`)",
    )
    ap.add_argument(
        "--legs",
        metavar="DIR",
        help="wall-median: directory holding each leg's --wall-out file",
    )
    ap.add_argument(
        "--expect",
        type=int,
        metavar="N",
        help="wall-median: the number of legs that must have reported",
    )
    ap.add_argument(
        "--annotate",
        action="store_true",
        help="print a ::error annotation for every FAIL verdict",
    )
    a = ap.parse_args(argv)
    if a.wall_out and a.command != "full":
        ap.error("--wall-out applies to `full` only")
    if a.command == "wall-median" and (not a.legs or a.expect is None):
        ap.error("wall-median needs --legs and --expect")
    if a.no_coverage and a.command != "full":
        ap.error("--no-coverage applies to `full` only")
    if a.results_out and a.command not in ("fast", "full", "bench", "all"):
        ap.error(f"--results-out applies to a tier run, not to `{a.command}`")
    if a.results_out and (
        Path(a.results_out).resolve() == (RESULTS_DIR / "latest.json").resolve()
    ):
        ap.error("--results-out names the tracked latest.json; that is --write-results")
    _FAILURE_REPORTS.clear()
    tee = None
    if a.summary or a.annotate:
        tee = _Tee(sys.stdout)
        sys.stdout = tee
    # A tier that raises leaves no rc of its own; start from a failure so the
    # summary below records FAIL instead of raising over the real error (L-281).
    rc = 1
    try:
        rc = _dispatch(a)
    finally:
        if tee is not None:
            sys.stdout = tee.real
            if a.summary:
                title = f"harness {a.command}" + (f" {a.id}" if a.id else "")
                with open(a.summary, "a", encoding="utf-8") as fh:
                    fh.write(tee.summary_markdown(title, rc == 0))
            if a.annotate:
                for line in tee.annotations():
                    print(line)
        if a.failures:
            # One run, one report: a green run must not leave the last red
            # run's tracebacks behind to be read as this one's (W-20).
            # ⚠ An OSError here replaces `return rc` with a traceback, i.e. a
            # non-zero exit: this fails CLOSED and cannot turn red into green.
            target = Path(a.failures)
            if _FAILURE_REPORTS:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("\n".join(_FAILURE_REPORTS), encoding="utf-8")
                print(f"[harness] failure report -> {target}")
            else:
                target.unlink(missing_ok=True)
    return rc


def _dispatch(a) -> int:
    if a.command == "threshold":
        print(T.floor(a.id))
        return 0
    if a.command == "warm":
        return 0 if warm_assets() else 1
    if a.command == "thresholds":
        for tid, e in T.load(announce=False).items():
            print(
                f"{tid:<40} crit {e['criterion']:<3} {e['comparator']} {e['floor']!s:<10} set {e['set_at']['date']} @{e['set_at']['commit']}  measured {e.get('measured') and e['measured'].get('value')}"
            )
        return 0
    if a.command == "corpora":
        if a.pin:
            C.pin()
            print("pinned", C.MANIFEST)
        bad = C.verify()
        print("mismatches:", bad or "none")
        return 1 if bad else 0
    if a.command == "wall-median":
        return wall_median(Path(a.legs), a.expect)
    if a.command == "check":
        if a.id:
            ok, _ = check(a.id, stamp=a.stamp, explicit=True)
            return 0 if ok in (True, None) else 1
        ok, _ = offline_checks(stamp=a.stamp)
        return 0 if ok else 1

    if a.results_out:
        # A run that dies before the write must not leave an earlier run's file
        # under the name a reader is about to table (W-52).
        Path(a.results_out).unlink(missing_ok=True)
    result = {
        "schema": "jcm-harness-result/v1",
        "date": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "env": _env(),
        "tiers": {},
    }
    ok = True
    if a.command in ("fast", "all"):
        ok = tier_fast(result) and ok
    if a.command in ("full", "all"):
        ok = tier_full(result, coverage=not a.no_coverage, wall_out=a.wall_out) and ok
    if a.command in ("bench", "all"):
        ok = tier_bench(result, offline=a.offline, write_results=a.write_results) and ok
    if a.write_results:
        print("results ->", write_results(result))
    if a.results_out:
        print("results ->", write_results(result, Path(a.results_out)))
    print("HARNESS", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    # Windows: a redirected stdout is cp1252, and this prints text read from
    # CHANGELOG.md and LEDGER.md (L-145, L-281).
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
