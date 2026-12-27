# CI/CD RUNBOOK (2026-09-04)

What to do, in order, when the pipeline needs a human. Every command below
is meant to be typed from a cmd.exe prompt on jjg's box unless it says
otherwise; `gh` calls carry `GITHUB_TOKEN=""` in Git Bash form where that
matters and are written for cmd.exe otherwise. Companion: `DESIGN.md` (why),
`VERIFICATION.md` (proof), `FINDINGS.md` (what CI could not do).

Every Python script under `scripts\` and `python -m harness` writes UTF-8 to stdout and
stderr, whatever the console code page is (L-145). That includes `release_notes.py`,
`handshake.py`, `registry_verify.py` and `release_preflight.py`. Output redirected to a
file, such as `> notes.md`, is UTF-8 text; open it as UTF-8.

## 1. Cut a release

The only human acts are the release PR's merge and one dispatch. The tag
`release.yml` pushes is authored by `github-actions[bot]` (section 7's
identity rule, C-17); a tagger named after a made-up noreply login belongs
to whoever owns that login.

0. In a Claude Code session: `/release`. It confirms `main` is green,
   derives the version and shows the derivation, reconciles `[Unreleased]`
   against the merged PRs, recomputes every published figure and refuses on
   a disagreement, drafts the notes, and does step 1 for you, then stops
   (`docs/workflows/DESIGN.md` §2.3). Steps 2-4 stay yours; the session's
   deny list refuses them.
1. Open the release PR: bump the nine pin sites (`pyproject.toml`,
   `server.json` x2, `plugin/jcodemunch/.claude-plugin/plugin.json` version and
   its `uvx` pin, `uv.lock` name-scoped
   line, `whatsnew.json` current + entry, and the README "What's new" block,
   refreshed from whatsnew.json by `uv run jcodemunch-mcp whatsnew
   --readme-only`), write the `## [X.Y.Z]` block in
   `CHANGELOG.md`, rotate CLAUDE.md Current State, label the PR `release`.
   The gate's `done: version pins` check refuses a `release` label without a
   bump and a bump without its heading.
2. Merge it when every required check is green (branch protection will not
   let you otherwise).
3. Dispatch, from the Actions tab or (only jgravelle may start or re-run a
   release: every job's first step refuses any other triggering actor, C-26):

   ```
   gh workflow run release.yml -R jgravelle/jcodemunch-mcp -f version=X.Y.Z -f dry_run=false
   ```

   The workflow: pre-flight on `main`'s HEAD (every check on HEAD green,
   waiting up to `CI_WAIT_SECONDS` in `scripts/release_preflight.py` for one
   still running; a Nightly run still going at
   the end is named as "not waited for" and does not hold the release, C-28;
   a failed Dependabot security-update run (workflow path
   `dynamic/dependabot/dependabot-updates`, actor `dependabot[bot]`) is named
   as "not judged" and does not hold it either, C-29; pins,
   changelog, tag absent, PyPI absent, no MERGEABLE CLEAN contributor PR
   unless our latest review requests changes on its current head, C-25),
   build once, Test PyPI, clean-venv smoke on ubuntu and windows, tag, PyPI,
   post-publish smoke from PyPI with the tool count recomputed, GitHub
   release from the CHANGELOG block with the Claude Desktop bundle
   `jcodemunch-mcp-X.Y.Z.mcpb` attached (`mcpb/build.py`, checked by
   `scripts/mcpb_check.py`), MCP registry. Check the release lists the
   `.mcpb` beside the wheel and sdist.
4. Read the run to the end. A P0 issue means §3. If the pre-flight's `ci`
   row names a Nightly run as "not waited for", read that run to its end too:
   a failure there opens a `drift` issue after the release, not before. If
   it names Dependabot security-update runs as "not judged", the updater
   could not reach a patched version: the alert is still open, and the bump
   is ours to make by hand in its own PR (C-29 names the two pins that caused
   it the first time). A
   pre-flight that fails with "could not read CI" published nothing: read
   the error before re-running, because it can be the pre-flight's own read
   (a multi-page check-runs listing once failed this way on a green build),
   and after that fix merges, dispatch the SAME version again. Then
   Practice 11: reinstall and restart the local server.
   Nightly is scheduled for 04:00 UTC on `main`'s HEAD and usually runs
   04:10-04:35 (GitHub delays scheduled runs by an unbounded amount), so a
   dispatch outside that window usually avoids the case.

`dry_run=true` (the default until the first real publish) stops before any
upload, tag, release or registry write and smokes the built wheel instead.

⚠⚠ **The release cadence (STANDARD N8, `release.unreleased_max_hours`).** Once
`main`'s `[Unreleased]` block has waited past the Floor, every PR's
`fast: harness fast tier` fails, and so does every local commit. The release
PR itself passes: its tree empties the block under a new version heading.
`main.yml`, `nightly.yml` and `release.yml` never evaluate it, so `main`
stays green and `/release` will cut. The escape paths:
- A fix `main` needs before the release: put it IN the release PR, or cut the
  release first and merge the fix after. Nothing else unblocks it short of
  §6.
- A contributor PR failing only this row did nothing wrong. Say so on the
  thread; it passes once its branch is UPDATED after the release merges. A
  re-run reuses the old test merge, whose first parent is the pre-release
  `main`, so the row stays red.
- A local refusal while `main` is already released: `git fetch`. The gate
  reads the upstream remote's `main` as last fetched, and its line names the
  fetch age.

⚠ Never push a `v*` tag by hand. The workflow refuses it and says so.
⚠ Never run `twine upload` locally again. After the first pipeline publish,
revoke the `~/.pypirc` token on PyPI (Account settings → API tokens) and
delete the file; §5.

## 1a. Until PyPI persists a trusted publisher (C-15)

`release: pypi` fails with `invalid-publisher` and the run stops after
`release: tag`. Test PyPI, both smokes and the tag are done at that point.
Finish by hand, with the artifact CI built (never a local rebuild):

```
gh run download <run-id> -n dist -D dist-ci
uvx --from twine twine check dist-ci\*
uvx --from twine twine upload dist-ci\jcodemunch_mcp-X.Y.Z*
```

then the post-publish smoke from PyPI in a fresh venv
(`scripts\handshake.py --expect-version X.Y.Z --command <venv>\Scripts\jcodemunch-mcp.exe --fixture testsixtures\pkg_smoke`),
`gh release create vX.Y.Z dist-ci\* --title ... --notes-file notes.md` with the
notes rendered by `python scripts\release_notes.py X.Y.Z <tool_count> > notes.md`
(never the block pasted by hand: GitHub refuses a body over 125,000
characters, and 1.108.320's block alone was 335,730; LEDGER L-92), and the registry line from
CLAUDE.md. The publisher is listed on PyPI since 2026-09-11 (FINDINGS C-15);
the next dispatched run is the proof; if it is refused again, re-enter
the form before each release. When `release: pypi` passes once, this
section is deleted and `~/.pypirc` is revoked (§5).

## 2. Read a failed check

Open the check. The **summary** (not the log) carries one line per verdict:

```
threshold                         criterion   floor      observed   verdict
latency.search_symbols_warm_p95_ms   5        <= 23      54.6       FAIL
```

and the Files tab carries the same as an annotation. `python -m harness
check <id>` reproduces one Floor locally; `python -m harness threshold <id>`
prints the Floor. A pytest failure lists the failing test ids in the
annotation; a lint error lists the ruff line. A Floor never lives in a
workflow: to move one, edit `harness/thresholds.json` with a `loosened`
block and say so in CHANGELOG (STANDARD.md, Definition of Regression).

The definition-of-done checks say what to add: a CHANGELOG line (or the
`no-changelog` label with a reason in the PR), a pin site, or README +
CLAUDE.md + a CHANGELOG line naming the tool.

## 3. Post-publish check failed (P0 issue opened)

PyPI has the version and cannot be re-uploaded. Do not yank from a script.

1. Read the P0 issue and the run. The failure is one of: install failed,
   handshake failed (version, instructions, tool list), fixture index or
   tool call failed, tool count moved.
2. Reproduce by hand from a clean venv, pinned, never through bare `uvx`.
   Set `JCODEMUNCH_SHARE_SAVINGS=0` first: the smoke calls tools, and a box
   with no config reports their savings to the public total (C-23). The
   workflows and the harness set it themselves; a hand run does not.

   ```
   set JCODEMUNCH_SHARE_SAVINGS=0
   uv venv %TEMP%\pp --python 3.12
   uv pip install --python %TEMP%\pp\Scripts\python.exe --refresh-package jcodemunch-mcp jcodemunch-mcp==X.Y.Z
   %TEMP%\pp\Scripts\python.exe scripts\handshake.py --expect-version X.Y.Z --command %TEMP%\pp\Scripts\jcodemunch-mcp.exe --fixture tests\fixtures\pkg_smoke --expect-languages python,typescript,javascript,go
   ```

3. Decide: if the artifact is unusable, yank on PyPI by hand with a reason,
   and ship X.Y.Z+1 through the pipeline (policy 2: nothing waits). If the
   check was wrong, fix the check in a PR and close the issue with the run
   link. Either way the issue records the decision.

## 3a. The registry job failed (a `release` issue was opened)

PyPI and the GitHub release are live. Nothing is rolled back. The issue's
title says which of two things happened (LEDGER L-96).

1. **"registry could not be read after publishing vX.Y.Z".** The publish step
   passed. No read of the registry got an answer: `scripts/registry_verify.py`
   exited with its `UNREADABLE` code after every attempt timed out, was cut,
   got an HTTP error status, returned a body, a page cursor or a row that was
   not in the registry's shape, did not reach the last page, or the run's time
   budget ran out. This says nothing about the publish. Read the registry
   again:

   ```
   cd /d C:\MCPs\jcodemunch-mcp && python scripts\registry_verify.py --version X.Y.Z
   ```

   `PASS`: close the issue with that output. Do not re-publish.
   The last line decides: `attempt N: FAIL: ...` lines above a final `PASS`
   are a stale row that was asked again.
   Lines that start `attempt N: version row:` come from the one-row read each
   attempt makes first (C-27). Such a line never decides the exit code; the
   paged read after it does. A `404` there is expected just after a publish,
   while the registry indexes the new version. When the one-row read passes,
   no paged read runs: the output ends `(read from the version row)` and then
   `PASS`.
   `UNREADABLE` again: read the `attempt N: no answer (<type>: ...)` lines.
   - A timeout, a connection error, an HTTP 5xx or an HTTP 429: the registry
     is still not answering. Wait and run it again.
   - The same `ValueError` or `JSONDecodeError` on every attempt (a body, a
     cursor or a row in another shape, a cursor that did not advance, too
     many pages), or any other HTTP 4xx (the request itself is refused):
     waiting will not fix it. The registry's shape changed or the script is wrong.
     Read the row by hand, the one-row read first because the paged search is
     the slow one
     (`https://registry.modelcontextprotocol.io/v0/servers/io.github.jgravelle%2Fjcodemunch-mcp/versions/X.Y.Z`,
     then `https://registry.modelcontextprotocol.io/v0/servers?search=io.github.jgravelle/jcodemunch-mcp&version=latest`),
     close the issue on what it shows, and fix the script in a PR.
   `FAIL:` as the last lines: the registry answered; go to item 2's first case.
2. **"registry publish failed for vX.Y.Z".** Open the run and read which step
   failed.
   - The verify step failed with `FAIL:` lines: the registry answered and the
     row is wrong. Run the line above. A zero-row read is the parse or the
     name, never the publish. If the latest row is still the previous version,
     the publish did not take; use the publish line in CLAUDE.md ("Registry
     verification reads a NESTED row").
   - The install or the publish step failed: the verify step never ran. Run
     the line above first; publish by hand only if it does not read `PASS`.
   - The verify step failed with no `FAIL:` line (a traceback, a usage
     error): the script broke, and nothing was learned about the registry.
     Run the line above; fix the script in a PR.
3. The issue records what was run and what it printed.

## 3b. Publish a security advisory

Publish it only after the fixed version is on PyPI. Publishing includes adding
its row to the table under "Past advisories" in `SECURITY.md`:

1. Put the row where its "Fixed in" version belongs, newest first, with the
   facts of the published advisory and the PyPI upload date in UTC. Name only
   reporters who accepted the credit on GitHub, say how many others there
   were, and add each name when its owner accepts. A name already in the table
   stays. "Reported" is the day of the first outside report, also when that
   report was closed as a duplicate.
2. Correct the counts in the introduction. If the row raises the highest
   "Fixed in" version, change that version in the introduction and in the line
   under the table. `tests/test_security_md_policy.py` fails when they and the
   table differ. No test can see a missing row, or a wrong severity, range or
   date: the tests read no network. Check those against the advisory by hand.
3. Open the pull request the same day. It needs no CHANGELOG entry and no
   release.

## 4. PyPI quarantine or index trouble

- **Quarantine / account block** (it happened 2026-06): the pipeline's
  `release: pypi` job fails at upload. Nothing else is affected. Fix the
  cause (an undisclosed persistent or network behaviour was the last one;
  README "Background behavior, fully disclosed" is the compliance surface),
  reply to PyPI, and re-dispatch when lifted. Do not tag by hand meanwhile.
- **Propagation lag**: `release: post-publish` retries the install itself for
  up to 10 minutes. If it exhausts that, re-run only that job from the Actions
  UI; the re-run's own first attempt is the readiness check.
  ⚠⚠ **Do NOT decide it is ready by looking at
  `https://pypi.org/pypi/jcodemunch-mcp/X.Y.Z/json`.** This line said to, and
  that is C-19 at the human layer: the JSON API and the `/simple/` index
  installers read are cached separately, so the JSON API can answer 200 while
  the install still fails. On 1.108.319 the job's own probe did exactly that and
  skipped the GitHub release and the registry publish. **The only reliable
  readiness signal for an install is the install.**
  ⚠ If a re-run keeps failing, `uv pip install --refresh-package jcodemunch-mcp
  "jcodemunch-mcp==X.Y.Z"` in a scratch venv is the same question asked by
  hand; a 404 from the JSON API is evidence of nothing either way. ⚠ Without
  `--refresh-package`, `uv` answers from the index page it cached on the first
  ask, and both indexes send `max-age=600`: one ask before propagation is ten
  minutes of the same "no such version" (LEDGER L-93).
- **Test PyPI down**: `release: test pypi` fails; re-dispatch later. There is
  no skip switch by design.

## 5. Trusted publishing: first setup and rotation

1. On PyPI and on Test PyPI: project `jcodemunch-mcp` → Publishing → add a
   GitHub publisher: owner `jgravelle`, repository `jcodemunch-mcp`, workflow
   `release.yml`, environment `pypi` (and `testpypi` on Test PyPI).
   ⚠⚠ **The environment field accepts BLANK and a blank publisher
   publishes perfectly well** — there is no failure to notice, so this is
   set once and then never looked at again. Both of ours were created
   unconstrained. **Test PyPI's was constrained on 2026-09-16 and PyPI's was
   NOT** — Test PyPI e-mailed after 1.108.319 used it (*"the Trusted Publisher
   is configured to allow any environment"*, with a one-click constrain link)
   and PyPI sends no such notice, so the index that publishes to real users is
   the one still open and the one nobody was told about. ⚠⚠ **Constrain it to
   `pypi` at the URL below before the next release.** **A publisher is matched
   on owner + repo + workflow file +
   environment; leave the fourth blank and it is not checked**, so any job in
   `release.yml` can mint a publishing token, including one added later that
   sits outside the environment and therefore outside step 2's gate. Read the
   live setting, never this file:
   <https://pypi.org/manage/project/jcodemunch-mcp/settings/publishing/> and
   <https://test.pypi.org/manage/project/jcodemunch-mcp/settings/publishing/>.
   ⚠ **jdocmunch and jdatamunch have their own publishers** and were set
   up the same way — a setting fixed in one repo of a suite is fixed in one
   repo (CLAUDE.md Standing lessons, 08-20).
2. On GitHub: Settings → Environments → create `testpypi` and `pypi`,
   deployment branches: `main` only; on `pypi` set a 5-minute wait timer.
3. Dispatch a dry run, then a real one.
4. Revoke the token in `~/.pypirc`, delete the file.

Rotation is a repeat of step 1 with the old publisher removed: there is no
secret to rotate, which is the point. If the workflow file is renamed, the
publisher must be edited to match or the OIDC exchange fails with a message
naming the mismatch.

## 6. Bypassing a gate in a real emergency

There is no bypass in the mechanism. If a broken gate is blocking a fix
users need (policy 2), and the gate cannot be repaired in the same PR:

1. Open an issue labeled `bypass` FIRST, naming the gate, the PR, and why.
2. Temporarily lift admin enforcement:

   ```
   gh api -X DELETE repos/jgravelle/jcodemunch-mcp/branches/main/protection/enforce_admins
   ```

3. Merge with the admin override. Restore within the hour:

   ```
   gh api -X POST repos/jgravelle/jcodemunch-mcp/branches/main/protection/enforce_admins
   ```

4. Link the merge and the restore in the issue; close it only when the gate
   is repaired. `main.yml` will open a `regression` issue for anything the
   bypassed gate would have caught; do not close that one without a fix.

## 7. Weekly results PR and regression issues

- Mondays, `main.yml` opens `harness: weekly bench result (<date>)`, once per
  date: while an open or merged PR for the date exists, a later Monday push,
  including this PR's own merge, opens nothing (C-18). Merge
  it when green; it is labeled `no-changelog` on purpose. ⚠ It needs two
  repository settings that were both missing on its first firing (FINDINGS
  C-17, 2026-09-07): the inbound ruleset must exclude `refs/heads/harness-bot/**`
  (section 9), and Actions must be allowed to create pull requests
  (`actions/permissions/workflow` with `can_approve_pull_request_reviews: true`;
  `default_workflow_permissions` stays `read`). And one setting outside the
  repository: `github-actions[bot]` must be on the CLA allowlist at
  cla-assistant.io (section 9's setup step names both the App and the bot;
  until 2026-09-07 it named the App alone), or the bot's own PR carries
  `license/cla: not signed` and cannot merge (#635, #636). If the job finds the
  branch with no open or merged PR, it exits green with a `::warning::`
  annotation: open the PR by hand from that branch with the job's title and
  body, or delete the branch and dispatch. A CLOSED PR for the date does not
  block a dispatch; an OPEN or MERGED one does (C-18).
  ⚠ A workflow that commits or tags with `GITHUB_TOKEN` does so as
  `github-actions[bot]` (`41898282+github-actions[bot]@users.noreply.github.com`);
  one that pushes with the App token uses the App's own numeric address
  (`325112034+jcodemunch-inbound[bot]@users.noreply.github.com`, inbound
  FINDINGS IN-20, fixed 2026-09-08). Never a made-up `<name>@users.noreply.github.com`:
  that address resolves to whichever account owns the login, `harness-bot`,
  `release-bot` and `inbound` were all real strangers, and CLA Assistant posts
  `not signed` for such an author (C-17). `tests/test_workflow_commit_identity.py`
  enforces the numeric form.
- A `regression` issue names one threshold on `main`. Fix or, with a
  measured reason, loosen with a `loosened` block; close with the PR link.
- A `drift` issue is the nightly's: a dependency, runner image or grammar
  moved without a commit. Same rule.
- A `latency.*` FAIL on the bench tier is informational until harness F-19
  closes (three CI runs); the summary says so.

## 8. Adding or renaming a check

A required check is matched by NAME. Renaming a job in `pr-gate.yml`
without updating branch protection makes `main` unmergeable, and removing a
required name silently stops gating. The list lives in one place:

```
gh api repos/jgravelle/jcodemunch-mcp/branches/main/protection --jq .required_status_checks.contexts
```

`scripts/release_preflight.py` reads that list and fails on a missing run,
so a drift shows up at the next release at the latest.

## 9. The inbound layer (headless issue and PR work)

`docs/inbound/POLICY.md` is the contract; `docs/inbound/DESIGN.md` is
each job. This section is the human's part.

**Turn it on or off.** The repository variable `INBOUND_ENABLED` is the
one switch. Only the exact string `true` is on.

```
gh variable set INBOUND_ENABLED --body true
gh variable set INBOUND_ENABLED --body false
```

Every job reads it at its first step and again before its first write, so
a flip stops the layer within one step. Deleting `ANTHROPIC_API_KEY` is
the coarse stop and is not reversible without the key.

**The model switch (since 2026-09-14).** `INBOUND_MODEL_ENABLED` gates
the jobs that call the model and bill the API account: triage, the
digest's paragraph, fix and depeval. Absent is off, and it is off by the
owner's ruling (POLICY section 8); issues are triaged by hand with
`/triage-issue`. With `INBOUND_ENABLED=true` and this variable unset,
intake labels, the sweep and the digest's numbers still run, at no model
cost.

```
gh variable set INBOUND_MODEL_ENABLED --body true
gh variable delete INBOUND_MODEL_ENABLED
```

**Approve a drafted reply.** Triage and dependency evaluation never post
prose. A draft is a file under `drafts/` on the `inbound-ledger` branch
with `approved: false` in its front matter. To post it, edit the file on
that branch and set `approved: true` in a commit of your own; the next
sweep (daily, 06:30 UTC) posts it as the App and moves the file to
`drafts/posted/`. An App-authored approval never posts. Editing the body
before approving is fine; it posts the edited text and resets that
category's graduation streak (POLICY 9).

**Ask for a fix.** Apply `agent-fix` to an issue. The pre-flight declines
unless a human applied the label (`INBOUND_AUTOFIX` stays absent), the
issue carries none of `agent:reverted`, `agent:in-progress`,
`inbound:security`, and no merged revert names it since your label. The
result is a DRAFT PR on `inbound/fix-<n>-*` labelled `agent-authored`, or
`needs-human` on the issue with the reason in the run's audit record. The
draft becomes ready only when the PR gate, the `selfcheck` check and the
reviewer verdict are all green; otherwise it carries `agent:incomplete`.
Merging is yours.

**Read the digest.** (2026-10-21) The weekly digest is produced outside this
repository and is no longer posted as an issue; the workflow runs only when
dispatched by hand, and then opens one issue per ISO week, `inbound digest <week>`,
labelled `inbound:digest`. Every number in it is
computed by `.github/inbound/digest.py` from the ledger branch; the model
wrote at most the opening paragraph. `needs-human` items older than 7 days
are listed there; each is a decision only you can make.

**Something looks wrong.** Flip the switch off, then read the run's audit
record (`inbound-audit-<run id>` artifact, or `ledger/<YYYY-MM>.jsonl` on
`inbound-ledger` after the next sweep). A record with `outcome: failed`
names the step. A security item is named by number only, everywhere.

**Before the first run (once).** FINDINGS IN-3, IN-4, IN-6, IN-8: create
the App `jcodemunch-inbound` (repository permissions: Contents, Issues,
Pull requests read and write; Variables read; Metadata read; Actions read
and write, to be granted only once C-26's safeguards are on `main`; no
webhook; installed on this repository only; each workflow's token asks for
a subset, and only the competitive feed's dispatch token asks for Actions), store `INBOUND_APP_ID`,
`INBOUND_APP_PRIVATE_KEY` and `ANTHROPIC_API_KEY` as repository secrets,
read the App's user id (`gh api "users/jcodemunch-inbound[bot]" --jq .id`)
and check it against the `user.email` literal the five App-pushing
workflows carry (IN-20; a re-created App gets a new id, and the ratchet
reads workflow text, so only this step sees the change),
add the App AND `github-actions[bot]` to the CLA allowlist at
cla-assistant.io (the Actions bot authors `main.yml`'s weekly results PR
and `release.yml`'s tag; without the entry that PR reads `not signed`,
C-17 and section 7), enable private vulnerability reporting,
and add the ruleset that confines the App to `inbound/**` and
`inbound-ledger` (target `branch`, include `~ALL`, exclude
`refs/heads/inbound/**`, `refs/heads/inbound-ledger`, `refs/heads/main`
AND `refs/heads/harness-bot/**` (C-17: `main.yml`'s Monday results branch
is pushed as `github-actions`, which no bypass role covers, and the first
firing was rejected with GH013); rules creation, update, deletion; bypass actors the
Write, Maintain and Admin repository roles, mode `always`). ⚠ Leaving
`main` inside it makes every human merge need `--admin` and stops
auto-merge (FINDINGS IN-19); `main` is protected by branch protection
already. `docs/inbound/VERIFICATION.md` row 1.10 tracks it.

## 10. The competitive loop (the tier that measures us against the field)

`docs/competitive/DESIGN.md` is the loop; `POLICY.md` section 4.4 and
section 7 (the inbound contract) govern its three jobs. This section is the
human's part. Nothing in it can run before the steps below.

**Turn it on.** The loop inherits `INBOUND_ENABLED` (section 9) for all
three jobs, and the post job also needs a second variable. Only the exact
string `true` is on; absent is off.

```
gh variable set COMPETITIVE_POST_ENABLED --body true
gh variable set COMPETITIVE_POST_ENABLED --body false
```

**Create the labels (once).** The post job applies exactly one of these
plus `needs-human`; they do not exist and only a human creates them
(POLICY 4.4 lists labels as never-touch; the post job is the one exception,
for these four).

```
gh label create competitive-gap --description "a competitor ahead on a comparable axis, meaningful, from a recorded run"
gh label create competitive-watch --description "we lead and the gap narrowed on two consecutive runs"
gh label create competitive-idea --description "a set member's release names a capability (title quoted as data)"
gh label create standard-proposal --description "a competitor past a STANDARD Target on two runs; a human edits the standard or declines"
```

**Run it.** Monthly on the first Sunday 03:00 UTC (`competitive-run.yml`),
or by hand with a reason and an optional tool:

```
gh workflow run competitive-run.yml -f reason="first run on a runner (CF-53)"
gh workflow run competitive-run.yml -f reason="serena release" -f tool=serena
```

The first dispatched run is the measurement FINDINGS CF-53 is waiting for
(the full set did not fit the 240-minute budget on a workstation) and the
three-run Linux baseline CF-8 and CF-14 need before `latency_call_ms` and
`index_cold_seconds` are read at all. Read its summary from the
`competitive-result-<run id>` artifact or `competitive/results/latest.md`
on `inbound-ledger`; which runner it ran on is in the result JSON's
header (`runner.os`, `runner.python`, `runner.ci`), beside `latest.md` in
the same directory, not in the summary.

**Approve a draft.** Drafts are files under `competitive/drafts/` on
`inbound-ledger`, one per fingerprint (`competitive-id:` line), with
`approved: false` in the head. Edit the file on that branch and set
`approved: true` in a commit of your own; the next post run (daily 07:00
UTC) opens the issue, applies the label, and writes `posted: #<n>` back.
The post script checks only that the line reads `approved: true`; the
guarantee that no headless job approves rests on the App never writing
that line (`findings.py` and `ledger_merge.py` write `approved: false`
and keep an existing head), so a human commit is the only thing that can
flip it. A `standard-proposal` draft's body opens with the sentence that
the standard is edited only by a human; approving it opens the issue,
nothing more.

**Read a finding.** A gap draft names the axis, corpus, category, both
medians and spreads, the band, the competitor's pinned release and image
digest, the run file, and one hypothesis from the fixed list. Two rows
travel with caveats the draft must carry: a token row where the tool
returns hits and the body is read elsewhere (CF-24), and a token row where
the harness chose the pattern (CF-29). A `tool_not_called` hypothesis
names the adapter before the tool; check the adapter's call plan first.
Ours was the first case (CF-51), and that one is both: a harness mapping
defect and a real loss, because a user who reaches for the same tool for
that question gets the same answer.

**Weekly feed.** Sundays 04:00 UTC (`competitive-feed.yml`) reads each set
member's latest release through registries on a read-only token, drafts a
`competitive-idea` when a title carries a capability word, and dispatches
one re-run when a release names a measured axis, with a token that holds
Actions write and nothing else (C-26). Until the App holds Actions write,
that dispatch fails with HTTP 403 (ledger L-217). The feed record is pushed
to the ledger before the dispatch, so a release whose dispatch failed, or
whose reason the feed refused, is already marked as re-run; start
`competitive-run.yml` by hand for it. It reads the ledger first
so one release is re-run once.

**Something looks wrong.** Flip `INBOUND_ENABLED` off: each job re-reads
it before its next write, so a running job finishes its current step
and writes nothing after (the run job's container step is up to 240
minutes long and holds no write; the flip stops the ledger push after
it). Read the run's audit record: the `competitive-audit-<run id>`
artifact, or `competitive-audit-<run id>-gate` when the gate refused. A container that outlived its run is named
`jcm-compete-<hex>`; `docker ps` shows it and `docker kill` ends it.
