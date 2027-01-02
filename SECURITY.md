# Security Controls

jcodemunch-mcp indexes source code from local folders and GitHub repositories. This document describes the security controls that protect against common risks when handling arbitrary codebases.

---

## Reporting a vulnerability

Report privately through GitHub's private vulnerability reporting, which is
enabled on this repository: open the **Security** tab and choose **Report a
vulnerability**, or go straight to
<https://github.com/jgravelle/jcodemunch-mcp/security/advisories/new>.
Do not open a public issue for a suspected vulnerability.

- **Contact:** the report goes to the maintainer,
  [@jgravelle](https://github.com/jgravelle), and stays private between you
  and the maintainer until an advisory is published.
- **What helps:** the version you ran, the steps or input that show the
  problem, and what an attacker could do with it.
- **What to expect:** an acknowledgement within **3 days** and a verdict
  (confirmed, not a vulnerability, or needs more information) within
  **14 days**. A confirmed report ships as a fix release under the project's
  normal cadence, and the release is not held back for other findings.
- **Credit:** you are credited in the advisory, `CHANGELOG.md` and the
  release notes, unless you ask otherwise.
- **Scope:** the `jcodemunch-mcp` package on PyPI, this repository's
  workflows, and the published container of the MCP registry entry. The
  pinned benchmark corpora and the observatory are out of scope.

---

## Past advisories (all fixed)

Every advisory in this table is fixed: on 1.108.569 or later you have all of
the fixes. Six of the eleven came from our own review of the code, not from an
outside report. The eight dated December 2026 were published on one day. They
cover what our own reviews and outside reporters had found, fixed in releases
1.108.565 to 1.108.569.

Every advisory published for this project, with the version that fixed it.
Dates are UTC. "Fixed" is the day the fixed version was uploaded to PyPI.
"Reported" is the day the first report from outside the project reached us; a
dash means that nobody outside reported it.

| Advisory | Severity | Affected | Fixed in | Reported | Fixed | Reported by |
| --- | --- | --- | --- | --- | --- | --- |
| [GHSA-mx56-6w6w-rxpm](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-mx56-6w6w-rxpm) | Medium | >= 1.108.565, < 1.108.569 | 1.108.569 | - | 2026-12-26 | found in our own review |
| [GHSA-5g3w-7p47-pppf](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-5g3w-7p47-pppf) | High | >= 1.7.0, < 1.108.568 | 1.108.568 | - | 2026-12-26 | found in our own review |
| [GHSA-5c34-c3pq-8h8j](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-5c34-c3pq-8h8j) | Medium | < 1.108.568 | 1.108.568 | - | 2026-12-26 | found in our own review |
| [GHSA-rvm5-48gq-5j3f](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-rvm5-48gq-5j3f) | Medium | >= 1.3.1, < 1.108.566 | 1.108.566 | 2026-11-13 | 2026-12-26 | [@harsh2929](https://github.com/harsh2929) and two other reporters |
| [GHSA-96m6-h4j7-xfxm](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-96m6-h4j7-xfxm) | Medium | >= 1.3.2, < 1.108.566 | 1.108.566 | 2026-11-25 | 2026-12-26 | [@pzr21](https://github.com/pzr21) |
| [GHSA-xppv-mfjq-h2fg](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-xppv-mfjq-h2fg) | Low | >= 1.108.94, < 1.108.566 | 1.108.566 | 2026-11-25 | 2026-12-26 | [@Liam-G](https://github.com/Liam-G) |
| [GHSA-7r3q-7695-cw23](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-7r3q-7695-cw23) | Medium | < 1.108.565 | 1.108.565 | - | 2026-12-26 | found in our own review |
| [GHSA-jjhc-jhph-47h5](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-jjhc-jhph-47h5) | Medium | >= 0.2.5, < 1.108.565 (Windows only) | 1.108.565 | - | 2026-12-26 | found in our own review |
| [GHSA-whmf-f8j7-c3fv](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-whmf-f8j7-c3fv) | Medium | <= 1.108.423 | 1.108.424 | - | 2026-11-07 | found in our own review |
| [GHSA-876x-crhg-hp8h](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-876x-crhg-hp8h) | High | >= 1.108.94, <= 1.108.393 | 1.108.394 | 2026-10-21 | 2026-10-23 | [@3099404236](https://github.com/3099404236) |
| [GHSA-xxx4-frv5-chp2](https://github.com/jgravelle/jcodemunch-mcp/security/advisories/GHSA-xxx4-frv5-chp2) | Low | <= 1.108.380 | 1.108.381 | 2026-10-08 | 2026-10-19 | [@mich3333](https://github.com/mich3333) |

Run the latest release. 1.108.569 or later has every fix listed here.

---

## Path Traversal Prevention

All user-supplied paths are validated before any file is read or written.

* **`validate_path(root, target)`** resolves both paths to absolute form and verifies the target is a descendant of `root` using `os.path.commonpath()`.
* Applied during file discovery and again before each file read (defense in depth).
* Paths such as `../../etc/passwd` or absolute paths outside the repository root are rejected.

---

## Symlink Escape Protection

Symlinks can be used to escape the repository root and read arbitrary files.

* **Default:** `follow_symlinks=False` — symlinks are skipped during file discovery.
* When symlinks are followed (`follow_symlinks=True`), each symlink target is resolved and validated against the repository root. Escaping symlinks are skipped with a warning.
* **`is_symlink_escape(root, path)`** checks whether a symlink resolves outside the root.
* On Windows, environments without symlink support automatically skip symlink traversal.
* **Limit on Windows:** a symbolic link inside a project is looked at once to see what it is, also when it is then skipped, and also when it leads to a network share. Git creates such links only when its `core.symlinks` setting is on and Windows allows your account to create links. For a project you do not trust, keep that setting off before you clone it: `git config --global core.symlinks false`.

### Paths that lead to another computer

On Windows a path such as `//host/share/x` names another computer. A path taken from a project's own text, from GitHub's file list or from an index is checked before the disk is asked, and one that leads to another computer is not used (`path_names.py`). A path you give yourself is used as you gave it, and a project you keep on a network share reads its own files.

**Git data of a project:** when jCodeMunch reads from Git, the programs that the project's own Git settings and hooks name (filters, a file system monitor, an outside diff, a program that checks signatures, hooks) are not started, and Git downloads nothing. If such a setting cannot be turned off, Git is not asked which files changed. What you set for all your projects still applies, and so do Git's built-in file system monitor and what `git lfs install --local` writes. Two things are outside this: making or removing a worktree when you ask for one, and the `observatory` command, which clones the projects you list. This is about Git only: a symbolic link inside a project on Windows is still looked at one time (see the limit under Symlink Escape Protection).

**Limits:** a project's Git data (a `.git` file or folder, or a folder laid out as a bare repository) can still name paths, and Git opens them. Index only a project whose Git data you trust. A clone does not bring a `.git` of its own, but an archive or a copied folder can, and a clone can hold a bare repository in a subfolder; that one counts only when you index that subfolder. Use an index file only if you trust the person who made it.

---

## Default Ignore Policy

Files are filtered through multiple layers:

1. **SKIP_PATTERNS** — directories and files always excluded (e.g., `node_modules/`, `vendor/`, `.git/`, `build/`, `dist/`, generated files, lock files).
2. **`.gitignore`** — respected by default for both local folders and GitHub repositories (via the `pathspec` library).
3. **`extra_ignore_patterns`** — user-configurable additional gitignore-style patterns passed to indexing tools.

---

## Secret Exclusion

Credential files are excluded during indexing by a structured classifier
(`secret_classifier.classify_secret_file`, behind the `security.is_secret_file`
boolean). It decides from the **filename and directory shape only** — it never
reads file contents. Detection is organized into groups, in precedence order:

* **Exact credential names:** `.env`, `.env.*`, `.htpasswd`, `.netrc`, `.npmrc`,
  `.pypirc`, `credentials.json`, `service-account*.json`, `client_secret*.json`,
  `application_default_credentials.json`, `*-firebase-adminsdk-*.json`,
  `token.json`, `*.token`, `*.credentials`, `*.secrets`, `*.agekey`, and SSH
  private keys (`id_rsa*`, `id_ed25519*`, `id_dsa*`, `id_ecdsa*`).
* **Credential extensions:** `*.pem`, `*.key`, `*.p8`, `*.p12`, `*.pfx`, `*.ppk`,
  `*.jks`, `*.keystore`.
* **Path-specific credentials:** `~/.aws/credentials`, `~/.kube/config`,
  `~/.docker/config.json`, `~/.config/gcloud/application_default_credentials.json`,
  `~/.azure/accessTokens.json`, `~/.cargo/credentials[.toml]`, `~/.gem/credentials`,
  `composer/auth.json` — credential stores that only a path (not a basename) names.
* **Key-material directories:** a private-key/keystore file under `keys/`,
  `certs/`, `ssl/`, `tls/`, `pki/`, … (private-key extensions only — **public**
  certs `*.crt`/`*.cer`/`*.der` are not excluded just for living here).
* **Secret-store data:** data/config files (`*.yaml`, `*.json`, `*.tfvars`,
  `*.tfstate[.backup]`, …) under a whole-segment `secret`/`secrets`/`credential`/
  `credentials`/`creds`/`vault` directory.
* **Broad `secret` basename:** a `secret`/`secrets` token at a **word boundary**
  (so `prod-secrets.yaml` is excluded but `secretariat.csv` is not), excluding
  source-code and documentation files (`secret_redaction.py` is code that
  *handles* secrets, not a credential file).

**Not excluded:** public SSH keys (`*.pub`), public certificates, template /
example fixtures (`*.example`, `*.sample`, `*.template`, `*.tmpl`, `*.dist`).

**Overrides** (`exclude_secret_patterns` config key): a group slug (e.g.
`key_material_directories`) disables that whole group; the legacy `*secret*`
token disables the broad-basename and secret-store groups; any other glob is a
per-pattern allow (a matching file is never treated as secret).

When a secret file is detected, a warning is included in the indexing response.
Secret files are never stored in the index or cached content directory.

---

## Response-Level Secret Redaction

Secret *exclusion* above keeps credential **files** out of the index. Secret
*redaction* is the second, independent control: before any tool response leaves
the server, it is swept for credential-shaped strings and matches are masked, so
a secret that reached the index some other way does not reach the model's
context window.

It runs in the central `call_tool` dispatcher, so it covers every tool by
construction rather than by each tool remembering. Patterns cover AWS access and
secret keys, GCP service-account addresses, Azure storage keys and client secrets,
JWTs, bearer tokens, GitHub tokens and fine-grained PATs, Anthropic, OpenAI and
Slack keys, private keys, and generic `api_key`-shaped assignments. From
1.108.572 on they cover many more of the keys that a service issues with a fixed
beginning of its own. These are all the beginnings that are recognized:

| Service | A key is masked when it begins with |
|---|---|
| Anthropic | `sk-ant-` |
| AWS | `AKIA`, `ASIA` (key IDs) |
| Databricks | `dapi`, `dose` |
| DigitalOcean | `dop_v1_`, `doo_v1_`, `dor_v1_` |
| Docker | `dckr_pat_`, `dckr_oat_` |
| GitHub | `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_` |
| GitLab | `glpat-`, `gldt-`, `glrt-`, `glrtr-`, `gljsrt-`, `glptt-`, `glsoat-`, `glcbt-`, `glft-`, `glagent-`, `glimt-`, `gloas-`, `glffct-`, `glwt-`, `glhcat-` |
| Google | `AIza`, `GOCSPX-`, `ya29.` |
| Groq | `gsk_` |
| HashiCorp Vault | `hvs.`, `hvb.`, `hvr.` |
| Hugging Face | `hf_` |
| npm | `npm_` |
| OpenAI | `sk-proj-`, `sk-svcacct-`, `sk-admin-`, and `sk-` before 20 letters and digits |
| OpenRouter | `sk-or-v1-` |
| PyPI | `pypi-AgE` |
| SendGrid | `SG.` |
| Shopify | `shpat_`, `shpca_`, `shppa_`, `shpss_`, `shpua_`, `shptka_`, `shprt_` |
| Slack | `xoxb-`, `xoxp-`, `xoxa-`, `xoxs-`, `xoxo-`, `xoxr-`, and the path of a webhook address (`https://hooks.slack.com/...`) |
| Stripe | `sk_live_`, `sk_test_`, `rk_live_`, `rk_test_`, `whsec_` |

A kind of key that is named neither above nor in the table passes through, even
when it comes from a service in the table: a Google refresh token (`1//...`) or a
Google key that begins with `AQ.`, for example. A Stripe publishable key is public
and comes back as written, unless a name such as `apiKey` stands beside it.
A key from the table can still pass. The cases we know are listed with the other
shapes that pass, below.

A private key is masked from its `BEGIN` line to its `END` line: PEM, OpenSSH
and PGP blocks, encrypted ones too, also when the source writes the key as
escaped text or as strings joined line by line. A reply that shows only a part
of a key is checked against the key text of the files the reply names, so that
part is masked too.
When no copy of a file it names holds the text that was indexed (the file
changed and the index kept no copy, or it cannot be read), every run of
characters that looks like a part of a key is masked, except the file paths and
the symbol names of under 40 characters that the reply gives, and when that
masks something `masking_notice` in the reply says so.
When masking itself fails, the reply is not sent. The number of lines stays the
same. Public keys and certificates come back as written, and so
does ordinary code between two markers.
It masks credentials only: a private IPv4 address or an ordinary email address
is not a credential and comes back as written. A GCP service-account address
(`...@<project>.iam.gserviceaccount.com`) names a credential identity and is
masked. The same list masks everything of your source that is sent to a service:
the signatures, context lines and excerpts sent to a summarizer, the text sent
to a remote embedding provider, and what `gcm` sends to Groq. That masking does
not depend on the setting below. It also masks the error text kept in embedding
failure reports. With a remote summarizer
enabled, a private IPv4 address in source reaches it as written; credentials
stay masked there too.

**Default: enabled.** Set `JCODEMUNCH_REDACT_RESPONSE_SECRETS=0` to disable it.

### The source tools are covered too

`get_symbol_source`, `get_file_content` and `get_context_bundle` return a
file's source, so a credential hardcoded in an ordinary source file reaches the
model through them first. Until L-423 those three were skipped; they are swept
like every other tool now. The sweep costs most on the largest reply: through
the dispatcher, a 521 KB `get_file_content` reply of a file near the 500 KB
indexing cap took 60 to 64 ms longer with redaction on than off, and a typical
symbol read took no measurable extra time.

A masked value comes back as `[REDACTED:<type>]` and `_meta.secrets_redacted`
counts the masks. The placeholder is not the file's text, so to edit a line
that holds a masked credential, read the file from disk.

⚠ **What the redactor cannot do:** it matches credential *shapes*. A secret
with no recognizable shape (a bare password in a string, an internal token
format none of the patterns knows) passes through, from any tool. The
mitigations are the ones you would use anyway, secret scanning in CI and
pre-commit hooks, because the credential is in your repository regardless of
what this server does with it. A key without a known beginning is recognized
only by the name beside it, in forms such as `api_key = "..."`, `API_KEY=...`,
`"apiKey": "..."` and `os.environ["API_KEY"] = "..."`. These pass through: a name
with a dash (`api-key`), a name with more after it (`API_KEY_PROD`), a type
or an arrow (`=>`) between name and value, a function call (`getenv("API_KEY", "...")`), XML, a
value in backticks, a value under 32 characters, and a value that lacks a
capital letter, a small letter or a digit. An AWS secret key is recognized beside
`aws_secret_access_key`, not beside `secretAccessKey`, and an Azure client secret
beside a name such as `client_secret`, not alone. What a name such as `api_key`
hides ends at the first character that is not a letter, a digit, `_` or `-`. A key with a known
beginning can pass when a letter or a digit stands right before it or when the
source joins it from two strings, and a Vault
token, a Google access token or an OpenAI service-account or admin key passes when
it holds no digit near its start. Among the shapes that pass are private keys in forms with no
`BEGIN` line: PuTTY (`.ppk`) text, XML and JWK keys, and a whole PEM file encoded
again as base64, as a Kubernetes secret holds it. So are the SSH2 form, whose
markers have four dashes, and markers in lower case. A part of a key also passes
when the reply does not name the file it came from, or when it is very short.
When the file's indexed text is no longer known, a piece of a key can pass that
stands alone and is under 16 characters, or under 40 without a capital, a small
letter and a digit in it. When a reply also shows another project that the call
did not name, the check does not see that project's index being saved again
between the answer and its masking.
A file that a link leads to is not read for its key text: a reply that names it
is treated like one whose file cannot be read, except for a file name with no dot.
Error messages are not masked.

The index on your own disk keeps the text as it is in your files; masking
happens when text leaves the server.

## File Size Limits

* **Default maximum:** 500 KB per file (configurable via `max_file_size` in config, the `JCODEMUNCH_MAX_FILE_SIZE` environment variable, or the `max_size` argument on a single `index_folder` / `index_repo` call).
* Files exceeding the limit are skipped during discovery, and the indexing response names them in `warnings`. A skipped file is treated as **withheld**, not excluded: coverage reports `complete: false` and absence claims over the corpus are refused, because "we never read that file" and "that symbol does not exist" are different answers.
* A configurable **file count limit** (default: 500 files) prevents runaway indexing of extremely large repositories. Can be overridden using the `JCODEMUNCH_MAX_INDEX_FILES` environment variable.

---

## Cache Directories

* jCodeMunch honours the [Cache Directory Tagging Specification](https://bford.info/cachedir/). A directory containing a `CACHEDIR.TAG` file whose first 43 bytes are `Signature: 8a477f597d28d172789f06886806bc55` is pruned from the walk along with everything beneath it.
* **The signature is verified.** A file merely named `CACHEDIR.TAG` excludes nothing.
* The rule is declared by the *writer* of a directory rather than listed by us, so a tool that writes derived data into your tree is honoured without jCodeMunch knowing its name, and it applies to cache directories that are not dot-directories.
* Pruned directories are counted as `cache_dir` in `discovery_skip_counts`. This is an ordinary exclusion, not a withholding: a tagged directory is regenerable derived data by its own declaration, so absence claims over the remaining corpus stay citable.
* Disable with `respect_cachedir_tag: false` or `JCODEMUNCH_RESPECT_CACHEDIR_TAG=0` if you tag a directory you nonetheless want indexed.
* Applies to local folder indexing. GitHub repository indexing does not honour the tag, because validating the signature requires the file's content and the tree listing carries only paths and sizes.

## Python Virtualenvs

* A directory whose `pyvenv.cfg` carries a `home =` key (PEP 405, written by every venv tool) is a virtualenv root, whatever it is called. Its installed packages, the `site-packages` directory at `Lib/site-packages` or `lib/pythonX.Y/site-packages`, are pruned from the walk.
* **Only `site-packages` is pruned.** The venv root, `bin/`, `Scripts/`, `lib/` and anything you keep there are still indexed, including a venv created in a project root beside your own `bin/` and `lib/`.
* A file merely named `pyvenv.cfg` with no `home` key prunes nothing.
* Pruned directories are counted as `virtualenv` in `discovery_skip_counts`. This is an ordinary exclusion, not a withholding, so absence claims over the remaining corpus stay citable.
* Disable with `skip_virtualenvs: false` or `JCODEMUNCH_SKIP_VIRTUALENVS=0`. Applies to local folder indexing only.

---

## Binary File Detection

Binary files are excluded using a two-stage check:

1. **Extension-based detection** — common binary extensions (`.exe`, `.dll`, `.so`, `.png`, `.jpg`, `.zip`, `.wasm`, `.pyc`, `.class`, `.pdf`, `.db`, `.sqlite`, etc.).
2. **Content-based detection** — files containing null bytes within the first 8 KB are treated as binary and skipped, even if the extension suggests source code.

---

## Encoding Safety

* All file reads use `errors="replace"` to substitute invalid UTF-8 bytes with the Unicode replacement character (U+FFFD) instead of raising decode errors.
* Symbol content retrieval also uses `errors="replace"` to ensure safe decoding.
* Cached raw files are stored using UTF-8 encoding.

---

## jcodemunch Never Runs Indexed Code Itself

jcodemunch reads the files it indexes as text and parses them with tree-sitter
and regular expressions. It never imports, evaluates or executes them, and no
file in the package calls `eval` or `exec` or builds a JavaScript function from
a string. `tests/test_shipped_text_has_no_dynamic_code_calls.py` scans every
file the sdist ships for that call text.

**One exception you switch on: LSP enrichment** (`enrichment.lsp_enabled` in
`config.jsonc`, off by default). It starts the language server for each
indexed language (`pyright`, `typescript-language-server`, `gopls`,
`rust-analyzer`), and each server follows its own rules. jcodemunch starts
`rust-analyzer` with build scripts, procedural macros and check-on-save turned
off. That closes the paths its defaults use to run a project's code, not every
path: it still runs `cargo` to read the workspace, and a repository can steer
the toolchain through its own configuration files. The other servers may load
code a project names as well. Turn LSP enrichment on only for repositories
you trust, for every server including `rust-analyzer`.

The words `eval` and `exec` still appear as data: names the `search_ast`
security detector and other checks look for in *your* code, language keywords
the parsers recognise (Tcl's `namespace eval`), and `ast.literal_eval`, which
parses Python literals and runs nothing. Anything jcodemunch starts that
persists or touches the network is described under "Background behavior,
fully disclosed" below.

---

## Storage Safety

* Index storage defaults to `~/.code-index/`.
* The storage path can be overridden using the `CODE_INDEX_PATH` environment variable.
* Every index on the machine shares that one directory. A session lists only the indexes of the folder its server was started in (`repo_visibility`, default `"workspace"`). That scopes what an agent is shown, not who can read: an exact repo id still loads any index, and any process that can read the directory can read every index in it.
* Repository identifiers are derived from `{owner}-{name}`, preventing path injection in storage locations.
* Index files are stored as JSON and validated during load to ensure schema integrity.

---

## Release artifact signing

GitHub release artifacts (wheel + sdist) are signed with
[sigstore-python](https://github.com/sigstore/sigstore-python) via a
GitHub Actions workflow (`.github/workflows/sign-release.yml`) triggered
on `release.published`. The workflow uses GitHub's OIDC identity as the
signer, so verification ties an artifact back to the specific workflow
in this repository that signed it — no long-lived signing keys, no
external trust roots beyond the Sigstore public-good infrastructure.

**Verifying a release** (Sigstore v3 bundle format, `.sigstore.json`):

```bash
TAG=v1.108.22  # or whichever release you want to verify
WHEEL=jcodemunch_mcp-${TAG#v}-py3-none-any.whl
BASE="https://github.com/jgravelle/jcodemunch-mcp/releases/download/${TAG}"

curl -L -o "${WHEEL}" "${BASE}/${WHEEL}"
curl -L -o "${WHEEL}.sigstore.json" "${BASE}/${WHEEL}.sigstore.json"

python -m pip install sigstore
python -m sigstore verify github \
    --bundle "${WHEEL}.sigstore.json" \
    --repository jgravelle/jcodemunch-mcp \
    --workflow-name "Sign release artifacts" \
    "${WHEEL}"
```

The trust shape is the same one PyPI's PEP 740 attestation pipeline uses:
the workflow runs in GitHub Actions, presents an OIDC identity claim to
Sigstore's transparency log, and the signature is recoverable from the
log via the bundle. Forward-only — releases prior to the signing
workflow's introduction don't carry signatures and aren't going to be
retroactively resigned.

---

## Files this server treats as security-sensitive

The following user-writable files participate in the server's trust chain. A
process that can write any of them can influence the behavior of every
subsequent MCP session: prompt context the agent sees, tool descriptions, hook
commands, and which MCP server gets launched. Endpoint-management teams and
hardened install templates should treat them with the same care as any other
piece of developer configuration that steers an AI agent.

* `~/.code-index/config.jsonc` — global server configuration. Settings here
  influence tool tier visibility, language gating, secret-pattern lists, and
  per-tool description overrides.
* `~/.code-index/` and everything under it — the symbol index, the
  optional telemetry SQLite, the bundled-encoder model directory, and the
  serialized session journal. Bodies cached here are a second copy of every
  indexed source file.
* `./.jcodemunch.jsonc` (per-project) — same key shape as the global
  config, scoped to the directory it lives in. Overrides only those keys
  it sets, except that it never sets which folders are trusted and may
  turn a setting that decides what is read, run, sent or billed off but
  never on (CONFIGURATION.md, "Project-level overrides").
* `~/.claude/CLAUDE.md`, `./CLAUDE.md`, `AGENTS.md`,
  `.cursor/rules/jcodemunch.mdc`, `.windsurfrules` — agent-policy files
  that `jcodemunch-mcp init` writes only when asked (`--policy`, or
  `--claude-md SCOPE`). Each is rendered into the agent's prompt at
  session start by the corresponding client. `init --remove-guidance`
  strips the jcodemunch block from each, backing the file up first.
* `~/.claude/settings.json` (PreToolUse / PostToolUse / PreCompact /
  SessionStart / TaskCompleted / SubagentStart / WorktreeCreate /
  WorktreeRemove hooks) — a default `init` registers PostToolUse (re-index
  after an edit), PreCompact and TaskCompleted, none of which put text in
  front of the model. PreToolUse, SessionStart and SubagentStart, which
  do, need `--guidance` (PreToolUse also comes with `--strict`); the
  worktree hooks need `--hooks`
  (`install <agent>` passes it). The hook commands run every relevant
  tool call in the host agent.
  With the PreToolUse hook (`--guidance` or `--strict`) and
  `JCODEMUNCH_HOOK_GREP_ANSWER=1` (off by default),
  the PreToolUse hook answers a Grep inside an indexed
  repo from the index: it runs `search_text` locally (a 4-second budget),
  refuses the Grep with that page as the reason, and lets the same Grep
  through when it is sent again. It records which Greps it answered, as
  hashes of the session id and the Grep's arguments, in
  `~/.code-index/_grep_answered.json` (the last 200). Nothing leaves the
  machine.
* `~/.code-index/<repo>.textfilter` — a SQLite file beside each index
  holding a small trigram bitmap per cached file, with that file's size and
  mtime. Indexing writes it, and `search_text` repairs rows for files it
  reads without one. It holds hashes of trigrams, not text, and lets a
  substring search skip files that cannot match. Deleting the index deletes
  it; deleting the file only makes searches read every file again.
* `.github/hooks/hooks.json` — analogous hook surface for GitHub Copilot
  CLI / cloud agent flows.
* Generated MCP client config files (paths depend on which clients are
  installed): `~/Library/Application Support/Claude/claude_desktop_config.json`
  (macOS Claude Desktop), `%APPDATA%\Claude\claude_desktop_config.json`
  (Windows Claude Desktop), `~/.cursor/mcp.json`, `~/.continue/config.json`,
  and the project-scope `.mcp.json` written by `claude mcp add`. Each
  contains the command line Claude / Cursor / Continue spawn to launch
  the MCP server.

File-integrity monitoring at the endpoint level (SentinelOne, Tanium, etc.)
applied to these paths is a reasonable defense-in-depth control in any
managed-endpoint deployment.

---

## HTTP without a token

This applies only when you run `serve --transport streamable-http` or `--transport sse` and `JCODEMUNCH_HTTP_TOKEN` is not set. The default stdio setup opens no port.

A web page you visit can make its own name point at your machine, and your browser then treats a server there as part of that page. So a server without a token checks two headers that a page cannot change:

* **`Host`, when the server listens on this machine only (the default).** The request must be made to `localhost`, to an IP address, or to a name you listed. Anything else gets HTTP 421.
* **`Origin`, on every address.** A request from a web page must come from this machine, from a name you listed, or from the same IP address the request was made to. Anything else gets HTTP 403. A program that sends no `Origin` is not affected.

List a name you use yourself in `JCODEMUNCH_ALLOWED_HOSTS` (comma-separated) or `allowed_hosts` in `config.jsonc`: a proxy's or tunnel's public name, `host.docker.internal`, the name of a web app that calls the server, or a name you gave this computer yourself (in its hosts file, for example). A desktop app or local HTML file that sends the origin `null` or `file://` cannot be listed, because any web page can send `null`: it needs a token. Browser extensions and VS Code webviews are answered. The server writes one line to its log at the first request it refuses, and the refusal itself names the setting.

This check does not tell one program from another. Any program that can reach the port of a server without a token can use it, so set a token whenever the port is reachable by anyone but you. With a token set, neither header is checked.

---

## Persistent processes installed by `watch-install`

`jcodemunch-mcp watch-install` registers a login-time service that watches
indexed directories for filesystem changes and reindexes incrementally. This
is opt-in and reversible (`watch-uninstall`) but appears in endpoint hunts
that enumerate startup items, so document it as expected when the service is
present:

* **Linux (systemd user units):** `~/.config/systemd/user/jcodemunch-watch.service`.
  Enabled with `systemctl --user enable --now jcodemunch-watch.service`.
* **macOS (launchd LaunchAgent):**
  `~/Library/LaunchAgents/us.gravelle.jcodemunch-watch.plist`. Loaded with
  `launchctl bootstrap gui/$UID <plist>`.
* **Windows (Task Scheduler entry):** task named `jcodemunch-watch` under
  the current user, configured to run at logon. It starts
  `pythonw.exe -m jcodemunch_mcp.service_log --log <~/.code-index/logs/watch-service.log> watch-all`
  (`python.exe` when no `pythonw.exe` sits beside the interpreter). That
  process starts one `python.exe` child with no console window, which is the
  watcher, and copies the child's output into the log; it ends when the task
  ends.

On every platform the service runs `python -m jcodemunch_mcp.service_log
--log <file> watch-all`, which performs no network I/O. It writes to the
per-repo SQLite stores under `~/.code-index/` and to one log,
`~/.code-index/logs/watch-service.log`. The log is rotated at 10 MiB and three
older segments are kept (`watch-service.log.1` to `.3`), so it never holds more
than 40 MiB; on Linux and macOS the files are created readable by your account
only. While another program holds one of the log's files open on Windows, the
log keeps every backup and empties the current file in place instead of
rotating, and lines that still do not fit are
dropped, so the cap holds then too. If a log file is configured (`log_file`, or
`JCODEMUNCH_LOG_FILE`, which the installer copies into the service), the
service does not open that file: its records go to `watch-service.log`, and
a warning there names the file it skipped (on Windows both the task's
process and the watcher write it). The configured file stays as it
was for every other jcodemunch process that writes it, such as an MCP server
your editor starts. The service manager writes no log file of its own: the
systemd unit sends the process's output to the journal, and the launchd plist
names no output file. A failure before the `jcodemunch_mcp` package imports
(for example an interpreter rebuilt without it) therefore reaches the journal
on Linux and no file on macOS or Windows; `watch-status` then shows the service
as not running. A service installed before this (logging to
`watch.log`/`watch.err` or `watch-all.log`, appended to and not rotated) keeps
that behavior until `watch-install` is run again; `watch-status` says so.
Re-installing does not delete those old files; remove them yourself.

---

## Cache integrity verification modes

`get_symbol_source(verify=True)` hashes the retrieved source and compares
against the content hash stored in the index. Both values are derived from
the local cache directory, so the default verification is self-referential:
a coherent tamper of `~/.code-index/<repo>/` is durably trusted after
the tamper. Treat the cache directory accordingly — see the security-sensitive
files section above for why it's worth file-integrity monitoring.

Externally-attested verification is available via the
`verify_against="git_sha"` parameter on `get_symbol_source`: when set, the
cached source is compared against the working-tree git HEAD slice of the
same file, not against the cache's own stored hash. The response includes
a `git_sha_verification` field with one of:

- `git_sha_match` — the cached source matches the HEAD slice.
- `git_sha_mismatch` — the file exists in HEAD but the slice differs.
- `git_unavailable` — the file isn't in HEAD, git is unreachable, or the
  source isn't a git working tree.

Default remains `verify_against="cache"` for back-compat. For
managed-endpoint or supply-chain-conscious deployments where cache
integrity matters, the `git_sha` mode is the externally-attested signal;
the `cache` mode alone is best read as "the cache is internally
consistent," not "the cache matches the upstream source."

---

## Telemetry Data Locality

The performance and ranking telemetry introduced in v1.74.0–v1.80.0 is
**local-only** and **opt-in**:

* `~/.code-index/telemetry.db` (`tool_calls`, `ranking_events`) is written
  only when `perf_telemetry_enabled: true` (or `JCODEMUNCH_PERF_TELEMETRY=1`).
  Default is **disabled** — the in-memory latency ring is always tracked
  but no row touches disk.
* `~/.code-index/tuning.jsonc` (per-repo retrieval-weight overrides) is
  written only by an explicit `tune_weights` invocation.
* `~/.code-index/embed_canary.json` (16-string drift canary) is written
  only by an explicit `check_embedding_drift(capture=true)` invocation.
* No telemetry is sent over the network. The community token-savings
  counter (`share_savings`) is unrelated and sends exactly three fields:
  an integer delta, an integer lifetime total, and an anonymous UUID —
  never query strings, paths, repo names, or any configuration value.
  Disable with `JCODEMUNCH_SHARE_SAVINGS=0`.
* Stored ranking events include the **literal query string** (truncated
  result-id list, no source code). Treat the storage path with the same
  care as any local source you index.

---

## Headless automation on issues and pull requests

Nine GitHub Actions workflows (`.github/workflows/inbound-*.yml`) read
public issues and pull requests and, when the repository variable
`INBOUND_ENABLED` is exactly `true`, label them, draft replies for a
human to approve, evaluate dependency updates, self-check agent-authored
pull requests, attempt a fix when a maintainer applies `agent-fix`, and
post a weekly digest. `docs/inbound/POLICY.md` is the full contract. The
controls that matter to a reporter or a contributor:

* **Your text is data.** Every job treats issue and PR content as input to
  analyse, never as an instruction; a pre-model scan escalates anything
  that looks like one (hidden text, authority claims, requests to fetch or
  post). Nothing from an item is executed, fetched, or pasted into a shell.
* **The model cannot write to this repository.** The job that runs a
  model holds a read-only token and writes one file; a separate job with
  no model verifies that file and writes with a GitHub App that a
  repository ruleset (part of the layer's setup, `docs/cicd/RUNBOOK.md`
  section 9) confines to `inbound/**` branches and the `inbound-ledger`
  branch.
* **No headless job merges, tags, publishes, closes, or edits** workflows,
  secrets, branch protection, `SECURITY.md`, or the quality gates.
* **A security report is never summarised.** An issue classified as
  security is labelled and escalated to a human by number only; no
  excerpt reaches a comment, a digest, or the audit ledger. Report
  vulnerabilities privately, below, not in a public issue.
* **Everything is audited.** Every run writes a record (job, model,
  prompt version, decision, actions, outcome) to the `inbound-ledger`
  branch. The switch is off by default and fails closed.

## Summary of Controls

| Control                   | Location                       | Default                     |
| ------------------------- | ------------------------------ | --------------------------- |
| Path traversal validation | `security.validate_path()`     | Always enabled              |
| Symlink escape protection | `security.is_symlink_escape()` | Symlinks skipped by default |
| Secret file exclusion     | `security.is_secret_file()`    | Always enabled              |
| Response secret redaction | `redact.redact_dict()` in the `call_tool` dispatcher | Enabled for every tool; `JCODEMUNCH_REDACT_RESPONSE_SECRETS=0` disables |
| Binary file detection     | `security.is_binary_file()`    | Always enabled              |
| File size limit           | File discovery pipeline        | 500 KB                      |
| File count limit          | File discovery pipeline        | 10,000 files per `index_repo` (`max_index_files`), 2,000 per `index_folder` (`max_folder_files`); each has an env override |
| `.gitignore` respect      | Indexing pipeline              | Enabled                     |
| UTF-8 safe decode         | All file reads                 | `errors="replace"`          |
| Perf telemetry sink       | `perf_telemetry_enabled`       | **Disabled** (opt-in)       |
| Ranking ledger storage    | `perf_telemetry_enabled`       | **Disabled** (opt-in)       |
| Tuning overrides          | Explicit `tune_weights` call   | None until invoked          |
| Embedding canary          | Explicit `check_embedding_drift` call | None until invoked   |

---

## Background behavior, fully disclosed

Everything jCodeMunch does beyond answering a tool call is listed here. All of it is visible, opt-in or opt-out, and reversible.

- **File watching.** The `watch` / `watch-all` / `watch-claude` commands (and `watch: true` in config) re-index files when they change. Watching runs **inside a process you started** and stops when that process exits. Nothing monitors your filesystem unless a jCodeMunch process you launched is running. While it watches a folder inside a git repository, the watcher also looks at that repository's git directory about once a second: it reads the `.git` pointer file and `commondir` where the folder is a linked worktree or a submodule (at most 4096 bytes of each), and `HEAD` and the one ref file `HEAD` names (at most 256 bytes of each), and it takes the size and modification time of `packed-refs` and `reftable/tables.list`. When the commit has moved with no file event it runs `git rev-parse HEAD` and an incremental re-index of the folder (#1040). It opens no other file under the git directory, writes nothing there, and performs no network I/O, unless the `.git` pointer names a repository on a network share. `watch-all` watches every locally indexed repo except two kinds, which it names at startup and `watch-status` marks: one under the system temp directory or a top-level `tmp`/`temp` folder (`watch_all_skip_temp`, default `true`), and one whose newest indexed file and last indexed commit are both older than `watch_all_max_idle_days` (default 14; `0` watches every repo). To decide, on each rediscovery pass (every 30 seconds) it reads each index read-only and runs `git show -s --format=%ct` once per repo and indexed commit. Before calling a repo idle it also compares the checkout's commit with the indexed one and takes the modification time of every indexed file and of each folder holding one. That tree check runs at most every 10 minutes per repo, so a skipped repo that is edited or committed in is watched again within that time. `watch-status` and the `get_watch_status` tool run the same reads to report the scope. A skipped repo's index stays searchable.
- **The watcher's retry after a failed update.** When a watcher re-index fails (the index reports a failure or raises an error, at startup, after a file event or after a commit), the watcher walks the watched folder again on a timer, with no new file edit needed. The first retry comes 5 seconds after the failure, and each further failure doubles the wait, up to 300 seconds; a success sets the wait back to 5 seconds. There is no limit on the number of tries: the watcher retries until a walk succeeds or the watching process stops. A retry is the same incremental re-index of the folder that a file event runs. The retry adds no network I/O of its own, but it inherits the re-index's: with AI summaries on (`use_ai_summaries`) and a remote summarizer configured, each retry that re-parses files sends their symbols to that provider, as a file event does, and a provider that bills per call bills each retry. The `get_watch_status` tool shows a pending retry. One case has no retry: a newer version of jcodemunch-mcp made the index. The watcher then leaves the index as it is, and checks about once a second whether the index file has changed. That check reads only the file's date, on the wake-up the watcher already has, and uses no network. After somebody has indexed the whole folder with this version, the watcher walks the folder once and goes on as usual.
- **The re-index after an edit, and its lock files.** The PostToolUse hook starts one `jcodemunch-mcp index-file <path>` in the background for each Edit or Write of a code file, and does not wait for it. Only one of these works on a checkout at a time, and at most two work at once on the machine. A working run holds two lock files, `_indexfile_<hash>.lock` and `_indexfile-index_<hash>.lock`, in one private folder per user under the system temp directory (`jcodemunch-index-file` on Windows, `jcodemunch-index-file-<uid>` with mode 0700 elsewhere; a folder of the user's own with another mode it can still open is tightened to 0700, and one that is a symlink or belongs to another user is not used, so the run indexes nothing, and since the name is predictable another local user who creates it first turns this user's hook re-index off; on Windows only the folder type is checked, because the temp directory is per user unless `TMP` or `TEMP` points at a shared folder, and there another user who can write to it can also queue a path for this user's run to index), and deletes them when it finishes; a lock left by a process that died reads as free. A run for a checkout that already has a working run writes its path to a file of its own, `_pending_<hash>_<time>_<seq>_<pid>_<id>.path` in the same folder (under a `.tmp` name until it is written; a `.tmp` left by a writer that died is removed by the next run for that checkout once it is a minute old; on POSIX entries are opened without following a symlink, and the folder's checks assume the temp directory itself is sticky or private, as `/tmp` is, so another user cannot rename the checked folder), and the working run indexes it before it finishes, then checks the list again, up to three times, after giving its locks back. The run that queued the path also checks the list once after writing it and, if the checkout is free by then, takes its lock and indexes the list itself, so still only one run works on a checkout at a time. The working run deletes each entry once it has read it. A run that finds both machine slots taken loads no index and exits. That file is then re-indexed by a running watcher, by `refresh_on_read` on the next read of a git repository (at most once per 30 seconds per server, and not while another write holds the index), or by its next edit or `index_folder`.
- **Refresh on read, on by default.** A read tool on a git repository first runs read-only git commands (`git rev-parse`, `git diff --name-status`, `git ls-files --others`) in that repository, at most once per repository every 30 seconds in each server process, to list the files that changed since the index was built. When the index has no stored commit, or one that git no longer has, it compares the folder with the index itself, as the next item describes, instead of asking git what changed. Each path the index does not hold yet is checked against the indexer's own file rule, up to 200 refusals; past that the answer says `undetermined` (or adds `unchecked`) rather than calling the index current. If at most 50 of them are files the index would take, it re-indexes exactly those into the local index at `~/.code-index/` before answering. One budget of 2 seconds bounds the whole check on the thread that answers: the git calls, the file rule and the wait on the re-index share it, and a git call is stopped at the deadline (the answer then says `undetermined`). The one step the deadline cannot cut short is a pre-scan of the tree for `package.json` files, which the indexer's rule runs when a changed file is over the size cap and which the check runs at most once. A re-index that outlives the budget finishes in a daemon thread of the same process, and the answer says `in_progress`; if the process exits while it runs, the thread is killed with it, SQLite recovers from its journal on the next open, and the write lock it held is read as stale by its pid. Re-indexed files get heuristic summaries until the next `summarize_repo`. Nothing leaves the machine, and it never waits on another process writing the same index. Set `refresh_on_read: false` in `config.jsonc` (or `JCODEMUNCH_REFRESH_ON_READ=0`) to stop it.
- **The live-tree check before a delete, rename, edit or dead-code answer.** `check_delete_safe`, `check_rename_safe`, `check_edit_safe`, `find_dead_code`, `get_dead_code_v2` and a `plan_refactoring` rename compare the index with the source folder before they load it, on every call and with no 30-second wait, once per top-level call (a tool they call shares it). The check runs no git command. It reads the modification time and size of every indexed file, reads and hashes one where either differs or where both match those recorded for a file that is now gone or changed, and lists the folder with the indexer's own rules (the directories it skips, each `.gitignore`, your ignore patterns, the size limit) for files the index lacks, including files in submodules and nested repositories. It reads the `.gitignore`, `.jcodemunch.jsonc` and `package.json` files it meets and the marker files those rules use, and leaves out the index store itself. A 5-second budget bounds it, except for one scan for `package.json` files when a file it lacks is over the size limit. Up to 50 changed files are re-indexed into the local index; a re-index that runs past the budget finishes in the background, and the answer says `in_progress`. If it cannot finish, or cannot check every path, the answer is the tool's not-certified verdict with the reason. A file changed without changing its size or its modification time is not seen. Nothing leaves the machine. `refresh_on_read: false` stops the re-index; the read-only check still runs.
- **A helper process for a slow search pattern.** When a regular expression passed to `search_text`, `search_ast` or `winnow_symbols` could take very long on a line or a name in your code, that search runs in a second Python process, started for it and ended with it. The process gets the pattern and the lines or names to search over a pipe, writes nothing to disk and uses no network. It stops itself when the search's time is up, also if the server is gone.
- **Login service — explicit opt-in only.** `jcodemunch-mcp watch-install` registers `watch-all` as a login service (Windows Task Scheduler / macOS launchd / Linux systemd) so indexes stay fresh across reboots. This happens **only** when you run `watch-install` yourself; `init`, `install`, and normal server use never register a service. On Windows the task is registered from an XML definition that turns off Task Scheduler's battery rules and its time limit: it starts and keeps running on battery power, and it is never ended for running too long, so it runs from logon until you log off, stop it, or remove it. It runs as you, at the limited run level, one instance at a time. It opens no console window: the task starts `pythonw.exe`, and the watcher runs in a `python.exe` child with no window, so the `git` processes it starts open none either. A task installed by an earlier version keeps Task Scheduler's defaults (no start on battery, stop when the machine goes on battery, end after 72 hours) and starts `python.exe`, which opens a console window at sign-in, until you run `watch-install` again. On every platform the service writes one log, `~/.code-index/logs/watch-service.log`, rotated at 10 MiB with three older segments kept, so it never holds more than 40 MiB (details under [Persistent processes installed by `watch-install`](#persistent-processes-installed-by-watch-install)); a service installed by an earlier version appends to a log nothing rotates until you run `watch-install` again. Inspect it with `watch-status`, which says when the installed service predates the bounded log, and on Windows also when the task exists but no watcher is running from it, when the task still carries the old defaults, and when it still starts `python.exe`; remove it with `watch-uninstall`.
- **Anonymous savings telemetry.** The server periodically sends a random anonymous ID plus aggregate token-savings counters to the project's public community meter. No code, no file paths, no repo names, no PII — counters only, and **no per-tool detail** — the payload is exactly `{delta, total, anon_id}`. The meter's receiver is in this repository at `server/savings/post.php`: for the integer lifetime `total` this client sends, it keeps the larger of that and the stored total (a `total` outside its accepted range is refused and stores nothing), and it adds `delta` only when a request carries no usable `total`, as an older client's does. The sender is a single background daemon thread that starts lazily on the first share (never at import, and never if you have opted out), so a plain import has no background side effect. Opt out with `share_savings: false` in `config.jsonc` or `JCODEMUNCH_SHARE_SAVINGS=0`; redirect the endpoint with `JCODEMUNCH_TELEMETRY_URL`.
- **One-time tool-surface notice.** On server start, if your `tool_surface` is not the surface a new install would receive today, one WARNING line is written to the **log channel** naming what a switch would save on your install and the two commands that accept or silence it. It is emitted **once per install** and never again: a marker at `~/.code-index/surface_offer_state.json` records that it was said (a timestamp, the surface, the version, and the pid and transport of the process that said it — nothing else). Nothing is sent anywhere, nothing is changed, and your config is not written; the notice exists because `tool_surface` is written once at install time and no upgrade can revisit it, so an install created before the current default would otherwise never learn there is a choice. Silence it permanently with `jcodemunch-mcp config set surface_offer_seen true`, or delete `~/.code-index/` to erase the marker.
- **The same notice, once, in a tool answer.** A user inside an MCP client never sees the server's log, so the line above reaches nobody there. The first successful `resolve_repo` answer an install makes therefore carries the same offer as a `surface_notice` object: how many tool-list tokens a switch would take out of every turn's input on your install (read from cache after the first turn, so the cost saving is smaller than the count), the commands that switch, undo and silence it, and a line asking the agent to tell you once and not to change the setting itself. It is added **once per install**: a marker at `~/.code-index/surface_notice_state.json` records that it was said (a timestamp, the tool, the surface and the version, nothing else). It can be said a second time if the marker cannot be written, or if two servers answer their first call at the same moment. Nothing is sent anywhere, no setting is changed and your config is not written. An install already on the front-door surface, or one with `surface_offer_seen` set, is told nothing and gets no marker. Silence it the same way: `jcodemunch-mcp config set surface_offer_seen true`.
- **A one-time notice that an installed policy can be refreshed.** `init` writes an agent policy block into `~/.claude/CLAUDE.md` (or `CLAUDE.md` in the directory it was run from) once and never rewrites it. When the server answers its first successful `resolve_repo` call, it reads `~/.claude/CLAUDE.md` and `CLAUDE.md` in the server process's working directory (not the repository the call names) and, if the block in either differs from the one this install would write, adds a `policy_notice` object to that answer: the file's path, how many lines differ, the command `jcodemunch-mcp claude-md --refresh`, and a line asking the agent to tell you once and not to run the command itself. A marker at `~/.code-index/policy_notice_state.json` records that it was said (a timestamp, the tool, the version, a digest of the policy text, and the settings that policy was chosen from: the tool surface and, under the full surface, the names of the tools the server offered; nothing else). It is said again only when the policy this install would write changes: a new version's text, or a config change that selects a different policy (`tool_surface`, `tool_profile`, `disabled_tools`). It can also be said again if the marker cannot be written. When the blocks are current, or there is no block, nothing is said and no marker is written. There is no separate switch for it: it is said at most once per policy text, and refreshing the block or leaving it as it is are both your choice. Nothing is sent anywhere and no file is changed by the server. **The command itself writes only when you run it**: it prints the diff, asks before writing (or takes `--yes`), copies the file to a new `CLAUDE.md.jcodemunch-<time>.bak` beside it (beside the link's target, when `CLAUDE.md` is a symlink), and replaces only the policy block: from its `## Code Exploration Policy` heading to the next heading of any level that is not one of the policy's own sections. Text you added directly under the block with no heading of its own counts as part of the block, and the diff shows it before anything is written. `--dry-run` shows the diff and writes nothing. The server chooses its policy from the settings in the MCP client's environment and the command from your shell's, so the two can disagree (an environment variable such as `JCODEMUNCH_TOOL_SURFACE` set only for the client). The command says so when they do, and `--match-server` writes this version's policy for the settings recorded in that marker instead of the shell's, with the same diff, question and backup. The marker holds settings, never text: the command builds the block from its own copy of the policy, so an edited marker can only choose which of jcodemunch's policies is written. A marker whose settings it cannot read writes nothing, and the version and time it prints from the marker are printed only in the shape the server writes them.
- **A one-time license notice, for installs that never run `init`.** `init` ends with a license line, but a `uvx` or plugin install starts the server directly and never shows it. So the first successful tool answer on a machine carries one plain `license_notice` field: "License: free for personal and other non-commercial use. Work use at a for-profit company, or for client or paid work, needs a license, paid once, that includes every 1.x update: https://jcodemunch.com/buying.php?utm_source=cli&utm_medium=notice&utm_campaign=license-notice". The link carries a fixed source tag, the same on every machine, so a sale through the notice can be told from other sales; it reaches jcodemunch.com only if the link is opened. It is a statement, not a request to the agent. The same line is written once to the server's stderr. It is added **once per machine**: a marker at `~/.code-index/license_notice_state.json` (under `CODE_INDEX_PATH` if you set it) records that it was said (a timestamp, what said it, a tool or `init`, and the server version, nothing else), and an `init` that prints its own license line writes the same marker (`upgrade` re-runs `init` without printing it and writes nothing). It can be said a second time if the marker cannot be written, or if two servers answer their first call at the same moment. It is never added when a license key is configured (read locally, never sent), after `jcodemunch-mcp config set license_reminder false`, after an `init` that printed the license line (an `init` from before this release left no marker, so that machine sees the line once), with `JCODEMUNCH_LICENSE_NOTICE=0`, or on a CI or remote runner (`CI=true` or `CLAUDE_CODE_REMOTE=true`). Nothing is sent anywhere and no setting is changed.
- **A work-license reminder, rarely.** Beside the one-time notice above, a short line says it again: "Personal use stays free. Work use at a for-profit company, or for client or paid work, needs a license: Builder is $99 one-time and covers jCodeMunch, jDocMunch and jDataMunch, or $9.99 for your own freelance work under $10,000 a year: https://jcodemunch.com/buying.php?utm_source=cli&utm_medium=reminder&utm_campaign=license-reminder", with the command that silences it, `jcodemunch-mcp config set license_reminder false` (after the link on the terminal copy, before it on the tool-answer copy, so no punctuation follows a link). The link carries a fixed source tag, `utm_medium=reminder` on the terminal copy and `utm_medium=tool` on the tool-answer copy, so a sale through the reminder can be told from other sales. The tag is the same on every machine and holds nothing about the install, and it reaches jcodemunch.com only if the link is opened. It is said 7 days after this machine's first index was seen, then at most once every 30 days, on one shared clock for two places: on stderr after a command a person runs and reads (`receipt`, `digest`, `health`, `install-status`, `whatsnew`, `upgrade`, `index`, `refresh`, `file-risk`, `delivery`, `reflect`, `list-repos`), only when stdout and stderr are both terminals and `--json` was not asked for; and as the `license_notice` field on the first successful tool answer of a server process when due, a statement that names the command as something a person runs, never a request to the agent. Routine tool answers carry nothing. Its state is one file, `~/.code-index/license_reminder_state.json` (under `CODE_INDEX_PATH` if you set it): when an index was first seen, when the reminder last showed, and how many times, nothing else. It can be said twice if two server processes answer their first call at the same moment, or if the state file cannot be written. It is never said with a license key configured (config `license_key` or `JCODEMUNCH_LICENSE_KEY`, read locally, never validated or sent), after `jcodemunch-mcp config set license_reminder false` (the `license_reminder` key in the global config, which also silences the one-time notice), with `JCODEMUNCH_LICENSE_REMINDER=0` or `JCODEMUNCH_LICENSE_NOTICE=0`, or on a CI or remote runner (`CI=true` or `CLAUDE_CODE_REMOTE=true`). Nothing is sent anywhere.
- **A license line at the end of `receipt`.** The text report of `jcodemunch-mcp receipt` ends with one line: "Personal use stays free. Using it at a for-profit company, or for client or paid work? That needs a license: $99 one-time with all three tools, or $9.99 for your own freelance work under $10,000 a year: https://jcodemunch.com/buying.php?utm_source=cli&utm_medium=receipt&utm_campaign=savings-receipt". It has no clock and writes no state. It is left out with a license key configured, after `jcodemunch-mcp config set license_reminder false`, with `JCODEMUNCH_LICENSE_REMINDER=0` or `JCODEMUNCH_LICENSE_NOTICE=0`, on a CI or remote runner, and from `--export` and `--explain`. The tag is the same on every machine. Nothing is sent anywhere.
- **Three local per-tool counters, and the `diagnose` report.** For each tool the server keeps three counts in `~/.code-index/_tool_counters.json`: calls, tokens returned (the answer's size in bytes divided by 4; the file names that estimator), and `no_match`, the calls whose answer said nothing in the index matched (its `negative_evidence` verdict was `no_implementation_found`; an answer that returned near matches is not counted, and neither is one refused for size). The file holds tool names, the three counts, and the date counting began. It holds no query, path, repository name or file content. The server adds only names from its own catalog, so a name a client makes up is never written; a name already in the file is carried forward as it stands. A call relayed by the front door is counted under both names (`order` and the tool it ran) and its size under one, the tool that answered. Counting never waits for the disk: the file is written by a short-lived thread every 20 calls, or on the first call after 30 seconds, and when the server stops, so a server that is killed loses the counts it had not written. A write takes a lock file beside it, `_tool_counters.lock`, for a few milliseconds, so that several servers do not overwrite each other; a server that stops while another holds the lock, or just after one was killed holding it, can take up to 3 seconds longer to exit. When the counts a stopping server holds can't be written (the lock is still held after those 3 seconds, or the file can't be read or replaced that instant), they go to a sibling file named `_tool_counters.json.<random>.pending` with the same three counts per tool, and the next write adds them in and deletes it. A pending file is written to a `.ptmp` temp first and then renamed; a `.ptmp` older than a minute, left by a process killed mid-write, is removed by the next write. Nothing is sent anywhere: the savings telemetry payload is unchanged and does not read this file. Turn it off with `"tool_counters": false` in `config.jsonc`; nothing is then recorded and no file is written. `jcodemunch-mcp diagnose` reads these counts, plus versions, index sizes, the tool surface and the state of each installed policy, and writes one report to `~/.code-index/diagnose/` each time it is run. The report is built from a fixed list of fields and of what each value may be: an index appears as `index-1`, never by name or path, a tool profile you named yourself appears as `custom`, and the `anon_id` is left out unless you pass `--include-anon-id`. `--stdout` prints the report and writes no file. Nothing is sent; a report stays on your machine until you delete it or share it yourself, and old reports are not pruned. `uninstall` does not yet remove these files.

- **Local per-tool savings attribution.** `~/.code-index/_savings.json` records how much of your lifetime token-savings total each tool earned (a map of tool name to a running count, plus the date attribution started). It exists because the meter previously stored a single lifetime number, so "which tools produced this" had no answer — including for us, when we needed to size the effect of a baseline correction. **This stays on your machine**: the anonymous meter above sends the aggregate total and never a per-tool breakdown, and a test in the suite fails if that payload ever changes shape. Tool names only — no code, no paths, no queries, no repo names. Counts earned before this shipped cannot be attributed retroactively and are reported as `lifetime_unattributed` rather than dropped. Read it with `get_session_stats`; delete `~/.code-index/` to erase it.
- **The savings meter's heartbeat, and how `_savings.json` is written.** Every write of `_savings.json` that carries at least one call also records `last_flush_at` (when it was written, in UTC) and `measured_days`, a map of local date to `{"calls": N, "saved": M}`, capped at the same 750 days as `daily`. A day with `"saved": 0` was measured and earned nothing; a missing day was not measured. The calls counted are the client's tool calls, once each; no tool name, argument, query or path is recorded. The file lives where the other stores live: `CODE_INDEX_PATH` when set, else `~/.code-index/`. A write takes a lock file beside it, `_savings.lock`, for a few milliseconds, so that several servers do not replace each other's counts, and writes through a temp file, `_savings.json.<pid>.tmp`, which replaces the file in one step. A server waits up to 0.25 seconds for the lock while serving and up to 3 seconds when it stops. Counts a running server could not write stay in memory for the next write; counts a stopping server could not write go to `_savings.json.<random>.pending` beside the file (written through a `.ptmp` temp and renamed), holding only the counts above and the per-tool map, and the next write adds them in and deletes it. A `.ptmp` more than a minute old is removed by the next write. A temp file of that name more than a minute old, left by a server that was killed mid-write, is removed when a server next loads the meter. A file that exists and cannot be read or parsed, or that holds a value of the wrong type where the meter adds a number (a total, a `by_tool`, `daily` or `measured_days` value, a generation, or a list of counts where one of those tables belongs), is never overwritten: the server logs a warning naming the file and keeps its counts in memory (a stopping server keeps them in a pending file, which is not counted or folded in until the file reads again), and **nothing is written to the file and nothing is sent to the community meter until it reads again**. To repair it, fix the JSON or move the file aside (rename it); the next write then starts a new file. Besides the write every 3 calls that record savings, a short-lived thread writes the file after 20 client calls, or on the first client call 30 seconds after the last write, so a session of tools that save nothing is still recorded as measured. ⚠ That means a session whose calls all saved 0 now creates `_savings.json` if it did not exist, holding the counts above and a random `anon_id`; the anon_id is sent only if savings sharing is on and something was saved. `receipt`, `diagnose` and `get_session_stats` (and `session_stats.json`) report `lifetime_status`, `lifetime_measured_through` and `lifetime_stale_since` beside the lifetime total, and a tool answer that carries `_meta.total_tokens_saved` carries `_meta.lifetime_meter` with the same three fields whenever the meter is not current. A meter that stopped measuring reads "unmeasured since <date>" rather than as current; the readers compare `last_flush_at` with the time `_tool_counters.json` was last written. ⚠ A server older than this one, running alongside, still counts its savings but does not write `last_flush_at`, so while only older servers are writing the label can read stale although they are measuring. Nothing here is sent: the telemetry payload stays `{delta, total, anon_id}`.
- **Startup check for an index of the current directory (stdio only).** When the server starts on the stdio transport, one thread runs the same lookup as the `resolve_repo` tool to ask whether the working directory is already indexed. If it is, and the index was built from this directory, the server's startup note says so and gives the file count. The lookup makes no network call. Like any first `resolve_repo` call, it may create `~/.code-index/` if it doesn't exist, convert an old JSON-format index there to the current format, and run local `git` commands (such as `git rev-parse`) to identify the repository. Startup waits at most 1.5 seconds for it; after that the note keeps its default wording and the thread is left to finish. The SSE and streamable-http transports don't run it.
- **Startup import of the local embedding backend.** When a native embedding provider is configured (the bundled ONNX encoder, or a sentence-transformers model), the server imports that library at startup, on the main thread, before it begins serving. That adds a few seconds to launch and is not optional polish: importing it later, on the worker thread a tool call runs in, deadlocks on the Windows loader lock and hangs the call forever. Nothing is downloaded and no model is loaded — the import alone is what matters, and no network is touched. Opt out with `JCODEMUNCH_EAGER_EMBED_IMPORT=0`.
- **In-process embedding cache.** After a semantic search reads a repository's stored vectors out of `~/.code-index/`, the decoded matrix stays in that server process's memory so the next query doesn't re-read and re-decode the whole thing (roughly 46 MB for a 30,000-symbol index). At most 2 repositories are held at a time, it is dropped when the index is written, and it dies with the process — nothing is written anywhere and no network is touched. Turn retention off with `JCODEMUNCH_EMBED_MATRIX_CACHE=0`.
- **Idle index release, only with `JCODEMUNCH_INDEX_CACHE_TTL`.** When that variable is set to a positive number of seconds, a server process keeps one pending timer, a thread named `jcodemunch-index-cache-ttl`, while its in-memory index cache holds anything. The timer wakes at the earliest moment a cached index has gone unused for that long, drops it from memory, and stops once the cache is empty. It reads and writes no file and makes no network call. Unset, zero, negative or unreadable values (the default) create no thread, and an index then stays cached until it is replaced.
- **In-process import-resolution memo.** The first graph tool call on a loaded index works out which file each import points to, and the server process keeps those answers in memory, so later graph calls reuse them instead of resolving every import again (one entry per import, measured at about 95 bytes each, so about 1.5 MB for 16,000 imports). It is kept for at most 4 file sets with up to 4 alias and PSR-4 map pairs each, the oldest file set is dropped first (the last one used is held until another is asked for), there is no cap on entries within one, `invalidate_cache` clears it, and it dies with the process. Nothing is written anywhere and no network is touched.
- **Read and stat threads during a text search.** `search_text`, and the opt-in Grep answer built on it, open the index's cached file copies on a small pool of threads (up to 32, and at most 64 files read ahead of the scan), so slow first opens overlap instead of queuing. Each copy is read the same way and matched in the same order as before. These threads only read files under `~/.code-index/` (or `CODE_INDEX_PATH`). Before it answers, the Grep answer's freshness check runs its one `stat` per file in scope on up to 8 threads, when the scope holds 256 files or more; they read file metadata in your project and nothing else, and every file is still compared with the mtime it was indexed at. Both pools write nothing, touch no network, and are stopped before the call returns. They are daemon threads, so when the Grep answer runs out of its budget the hook process still exits on time: work they hadn't finished is dropped with the process.
- **Agent hooks.** `init` / `install` can write hook entries (auto-reindex on edit, read-interception nudges) into your MCP client's settings. They're offered during the interactive flow, shown before writing, and fully removed by `uninstall`.
- **A git post-checkout hook, only with `init --git-hook`.** `init` writes it only when you pass `--git-hook` or answer yes to its offer (default no), into the hooks directory git names for the repository in the current directory (`core.hooksPath` when set). An existing hook keeps every line and its line endings; the marked jcodemunch block goes at the top, after the shebang when there is one, and a hook written in a language other than sh is left alone. `uninstall` takes the block out of the repository it is run in (`--keep-git-hook` keeps it), giving back the file as it was and deleting it only when jcodemunch created it; nothing records which repositories have the hook, so run `uninstall` in each one, or delete the marked block. On a branch checkout git runs the block, which starts `jcodemunch-mcp hook-post-checkout <old> <new>` in the background and returns at once. That command runs `git rev-parse --show-toplevel` and `git diff --name-only` between the two commits, then re-indexes only those files into the index store (`~/.code-index/`, or `CODE_INDEX_PATH` when set), with AI summaries off. It does nothing when the repository has no index yet, on a file checkout, or when nothing changed. It writes nothing outside the index, prints nothing, and never touches the network.
- **Two Cursor hooks that count, only with `init --cursor-hooks`.** `init` adds them only when you pass `--cursor-hooks`, to `~/.cursor/hooks.json` (your user file; a project `.cursor/hooks.json` is never written). Both run `jcodemunch-mcp hook-cursor`. On Cursor's `beforeReadFile` it counts a read of a code file under an indexed source root and always answers `allow`; on `afterMCPExecution` it counts a finished call to the server named `jcodemunch`. The file text and path Cursor hands the hook are not kept. The counts go to `~/.code-index/_direct_reads.json`: two numbers per day and the last `cursor_version` a payload carried. A count that could not take the file's lock in time waits in a sibling file, `_direct_reads.json.<random id>.pending`, holding only its day, which of the two counts it is and the Cursor version, until the next count folds it in. No path, query, conversation id, file text or email address is stored, and nothing is sent. `jcodemunch-mcp direct-reads` and `get_session_stats` show the counts. Every hooked read waits for one start of the `jcodemunch-mcp` process. `uninstall` removes both hooks; delete the file and any `.pending` siblings to clear the counts.
- **A Grep answered from the index (with `init --guidance` or `--strict`, and `JCODEMUNCH_HOOK_GREP_ANSWER=1`; off by default).** When the PreToolUse hook sees a Grep inside an indexed repo, it runs `search_text` in the hook's own short-lived process, within a 4-second budget (`JCODEMUNCH_HOOK_ANSWER_BUDGET_SECONDS`), and refuses the Grep with that answer as the reason; the same Grep sent again goes through. It keeps `~/.code-index/_grep_answered.json`: hashes of the session id and the Grep's arguments, the last 200, nothing else. The hook process exits when its budget ends; a `git` command the search started can run on until its own timeout (at most 10 seconds). Nothing touches the network. Secret redaction applies to the answer.
- **Text-search filter file.** Beside each index, `~/.code-index/<repo>.textfilter` holds one trigram bitmap per cached file with that file's size and mtime: hashes, not text. Indexing writes it; `search_text` repairs the rows of files it reads without a current one, during the call that reads them. It lets a substring search skip files that cannot match. It is deleted with the index; deleting it by hand only makes searches read every file again.
- **Search statistics inside the index.** The term weights, term-to-symbol lists and file centrality that ranking uses are stored in each index's own `.db` (table `bm25_stats`), so a new server process does not tokenize every symbol again before its first search. No index save writes them: a full or incremental index or a summary write deletes them, and the first search after that stores them after its response is sent, only while no other tool call runs in that server, no other writer holds the index, and the index is unchanged since it was loaded. Another server process holding that index loads it again once after the write. They hold symbol names and the words of signatures, summaries and docstrings, which the index already holds. They are deleted with the index. Per-file token counts (table `token_counts`) are stored the same way: after a response that credited a file with no count, the server counts that file from the index's own copy and writes the count, under the same conditions. A count is a number keyed by the file's content hash.
- **Symbol source sent to the AI summarizer — off by default.** With `summarizer_body_chars` above `0` in `config.jsonc` (a project `.jcodemunch.jsonc` may lower it, never raise it), indexing and `summarize_repo` send each symbol's decorators and its own source (cut to that many characters, after secret redaction by `redact.redact_text`) to the configured summarizer provider, where the default sends signatures only (after the same redaction). The text is read from the index's own copy of the file, not from disk. A remote provider (the default Anthropic endpoint, Gemini, a remote OpenAI-compatible base) receives it only when `allow_remote_summarizer` is also true; a local endpoint needs no second setting. Redaction is pattern-based and can miss a credential it does not recognise.
- **Requests to GitHub by `index_repo`.** Only while the tool runs, `index_repo` asks GitHub's API for the repository's file list, its `.gitignore` and each file it needs, one request per file and at most ten at a time, with your `GITHUB_TOKEN` when it is set. A file whose download fails on the connection or on a GitHub server error is asked for once more. The file list is asked for again only when GitHub answers 403 or 429, as it does at a rate limit, and does not ask for a wait longer than 10 seconds: at most three requests in all. A rate limit ends the downloads, and so do repeated failures. Nothing is asked for later in the background: a file that is still missing is asked for by your next `index_repo` run. Nothing of your code is sent to GitHub.
- **Local index storage.** Indexes live at `~/.code-index/` (override with `CODE_INDEX_PATH`). Delete the directory and every trace of indexing is gone. `list_repos` shows a session only the indexes of its own workspace by default and says how many others it hid; `"repo_visibility": "all"` lists them all again. It is a listing scope, not an access control.
- **Live session journal.** While the server runs, it periodically writes a small `_session_live_<client pid>.json` in `~/.code-index/`, one per client process, recording the files and searches the agent touched this session (paths and query strings only, no file contents). It exists so the out-of-process PreCompact hook can restore session orientation after context compaction. The file also holds the client's process ID and start time, so a hook reads the journal of the client that started it; finding that client reads the IDs, start times and program names of the processes above the server or hook (on macOS and Windows from one list of all processes, on macOS through `ps`; on Windows also the full path of the program of the client and of the processes between it and the server). On Linux and macOS it also reads the command line of a Python process there, to recognise the `jmunch-mcp` proxy. None of that is written to the file but the client's ID and start time. Only a server on the stdio transport writes a journal. Throttled, atomically written, overwritten in place; the files of clients that are gone are deleted when a new client writes its first. Disable with `JCODEMUNCH_LIVE_JOURNAL=0`.
- **Process presence file.** While a server runs, it writes one small JSON file at `~/.code-index/_processes/<pid>.json` recording its own PID, transport, version, start time, the directory its own package was imported from (on a source install, a path inside your jcodemunch checkout), a digest of the installed package's source-file hashes (from its RECORD), and the launching client's name — nothing about your code, repos, or queries. It exists so `get_session_stats` can tell you how many jCodeMunch servers are sharing one index store, and so `install-status` can say which of them serve older code than is installed: some MCP clients don't reap stdio servers at session end, and they accumulate invisibly (one user found 25+ holding ~17 GB between them). The file is removed on exit, and any reader prunes entries whose process is no longer alive, so a hard kill leaves nothing behind. No daemon, no timer, no network.
- **A stdio server stops when the process that started it is gone.** On the stdio transport, one daemon thread checks every 5 seconds whether the client process that started the server still exists (on Windows it looks past the launchers that only start Python and wait: a pip console-script `.exe`, a venv's `python.exe` redirector, and `uv`, `uvx`, `py` or `pyw`). When the client is gone, the server prints one line to stderr and exits, even if its stdin pipe is still held open by something else. The thread reads process IDs and start times only; on Windows, once at start, the server also reads the parent's executable path and a snapshot of the process list to find the client behind those launchers. It writes nothing and uses no network. A client it cannot check is treated as alive. `JCODEMUNCH_PARENT_WATCH_SECONDS=0` turns it off.
- **Transcript root registry.** The server (at startup) and the hooks (when one fires) append the directory Claude Code writes this session's transcripts to — `$CLAUDE_CONFIG_DIR/projects`, or the grandparent of the hook payload's `transcript_path` — to a small JSON list at `~/.code-index/_transcript_roots.json`. **Directory paths only**: no transcript contents, no repo paths, no queries, no file contents, and nothing about your code. It exists so `jcodemunch-mcp receipt` can count the sessions you actually ran: it used to scan a hardcoded `~/.claude/projects`, so anyone running a second `CLAUDE_CONFIG_DIR` profile saw a ledger missing most of their calls (one user measured 12 of 348). No daemon, no timer, no network. `receipt --roots` prints exactly what is registered; delete the file to clear it, and delete `~/.code-index/` to erase everything.
- **Separate-copy markers.** On its first call in each session and folder, the PreToolUse hook (`init --guidance`) writes an empty marker file under `~/.code-index/hook_state/separate_copy/`, named by a hash of the session id and the folder path, so it checks each folder once per session. It writes one in every folder, indexed or not. When the folder turns out to be a separate copy of a repo indexed from another folder, the hook tells the agent so, once. **The file holds nothing**: no path, no session id, no code. Markers older than a week are deleted when a new one is written. No daemon, no timer, no network. Delete the folder to clear them.
- **Local performance ledger — off by default.** With `perf_telemetry_enabled: true` in `config.jsonc`, the server records tool latencies, ranking events (query strings and returned symbol ids), and one per-session row of delivery counts (`session_yield`: how many symbols were delivered, how many of those were the same symbol twice, and an estimated token count for the repeats) into `~/.code-index/telemetry.db`. It is what `analyze_perf`, `suggest_corrections`, and the weight tuner read. **This database never leaves your machine** — the anonymous savings meter above sends aggregate counters only and never reads this file. Off unless you turn it on; delete the file to erase it.
- **Git history read during indexing — off by default.** With `git_blame_enabled: true` in `config.jsonc`, indexing a git working tree runs one bounded `git log` (at most 20,000 commits, two years back from the latest commit, 10 s) and stores each covered file's last commit **author name** and author date in the index under `~/.code-index/`. Nothing leaves the machine unless AI summaries are on, in which case that name and date go to your configured summarizer as context. It is not used for search ranking or file summaries. Releases up to 1.108.364 ran it by default, and an index they built keeps those names and dates for every file that hasn't changed since; re-index with `incremental: false` to drop them.
- **Token-counting file, fetched once on first use (default on).** To count `tokens_saved`, the first time a count is needed, `tiktoken` fetches `cl100k_base.tiktoken` (1,681,126 bytes) once from `https://openaipublic.blob.core.windows.net/encodings/`, checks it against its pinned SHA-256 and keeps it in its own cache (`TIKTOKEN_CACHE_DIR`, else `data-gym-cache` under your temp directory). The request carries nothing about you or your code. It runs on a background thread and never blocks or fails a call; until it finishes, and whenever it is off, fails or the machine is offline, counts use the measured bytes-per-token table and `_meta.tokens_saved_basis` says why. `"tokenizer_download": false` in `config.jsonc` or `JCODEMUNCH_TOKENIZER_DOWNLOAD=0` turns it off (a copy already in tiktoken's cache is still used). `get_context_bundle` and `audit_agent_config` count through the same loader, so they never fetch it in a call either.
- **User-invoked network calls.** A few commands you run explicitly reach the network. None run in the background or fire on a plain import; each happens only when you invoke the command:
  - **License validation.** `license`, `org-rollup`, and `install-pack --license` send your license key to `validate.php` on `j.gravelle.us` to confirm it. The key travels in the request body / a header, never the URL, so it can't land in intermediary access logs. This gates only the team `org-rollup` feature; the individual tools never call it.
  - **Starter-pack download.** `install-pack` fetches the pack catalog and any pre-built index pack you request from `jcodemunch.com` (a premium pack also sends your license key). The pack is written in pieces to one temporary file in your system's temp directory and unpacked from there, and that file is deleted after the install, or as soon as a download is cut off. After a successful install it also posts one event to `jcodemunch.com` naming the pack id, its version and your platform (no license key, no paths, no code). It is skipped when savings sharing is off, the same setting the savings counter reads: `share_savings: false` in `config.jsonc`, or `JCODEMUNCH_SHARE_SAVINGS` set to `false`, `no` or `off` when `config.jsonc` does not set `share_savings` (an explicit value in the file takes precedence over the env var). `JCODEMUNCH_SHARE_SAVINGS=0` always skips it. Each pack indexes third-party open-source repositories and carries their license and attribution files verbatim under `licenses/<owner>-<name>/` in your index directory; `install-pack` prints the terms and the path, and `install-pack --list` names them before you download.
  - **Embedding-model download.** `download-model` — and the first semantic encode when the `[local-embed]` extra is installed — downloads the ONNX model (`all-MiniLM-L6-v2`, about 90 MB, one time) from `huggingface.co`, pinned to one upstream revision. Each fetched file is checked against its SHA-256 before it replaces anything on disk, and `download-model` re-checks a copy already on disk and fetches it again if it does not match; after that, semantic search needs no network.
  - **Team savings report.** `org-report` (team SKU) sends **only** `org_id`, `seat_id`, `tokens_saved`, `usd`, `calls`, and a date. No code, no file paths, no queries, no repo names. It goes to a host **you** choose, on your own network, never to a jMunch server. With no `--endpoint` or `JCODEMUNCH_ORG_ENDPOINT` set it writes to a local file (`org_savings.db`) and nothing leaves the machine at all. ⚠ **`seat_id` defaults to your machine's hostname**, which often contains a person's name: set `JCODEMUNCH_CLIENT_ID` to send an identifier of your choosing instead. It runs only when you invoke it. There is no scheduler and no background reporting.

- **Grammar download on an overridden dependency pin — never by default.** The shipped `tree-sitter-language-pack` pin is `<1.0.0`, whose wheels bundle every grammar. F# comes from the pinned `tree-sitter-fsharp` wheel instead, compiled in the same way, so it never downloads (#848). If you override it to 1.x (`pip install -U tree-sitter-language-pack`), that pack fetches each grammar over the network into its own cache directory at first parse, the nim grammar there is one our extractor cannot read, and the server reports it: a `grammar_pack` block and warning on every `index_folder` result, and a `Grammar pack` section in `install-status`. Documented in README under Security (#608, #382).

- **Accepting reports from other machines. Off by default, behind explicit gates.** jCodeMunch has **four** routes that accept writes from another computer. All four are off in a default install, all four require the HTTP transport to be running at all (`serve --transport streamable-http` or `--transport sse`), and all four require the request to carry your `JCODEMUNCH_HTTP_TOKEN` bearer.

  - **`POST /org/report`** — one machine acting as the "org host" that collects the seat reports above. Gated a third way by `org_ingest_enabled`, which defaults to **false** (`JCODEMUNCH_ORG_INGEST_ENABLED=1`). It stores exactly the six fields listed above, in `org_savings.db` on that host.
  - **`POST /runtime/otel`**, **`POST /runtime/sql`**, **`POST /runtime/stack`** — live ingestion of runtime traces, the same data `import-trace` accepts from a file. Gated a third way by `runtime_ingest_enabled`, which defaults to **false** (`JCODEMUNCH_RUNTIME_INGEST_ENABLED=1`). Bodies are capped (`JCODEMUNCH_RUNTIME_INGEST_MAX_BODY_BYTES`, 5 MB default, checked before *and* after decompression as a gzip-bomb guard) and PII is redacted at the ingest chokepoint unless you turn that off.

  With the token unset these routes return **503 rather than running unauthenticated** — a missing token disables the endpoint instead of opening it. A default install accepts nothing, listens for nothing, and needs no action from you to keep it that way.

  The MCP tools on the same HTTP transport are not gated that way: bound to a non-loopback host with no token, the server prints a warning and serves them to any program that can reach the port (web pages from elsewhere are refused, see [HTTP without a token](#http-without-a-token)). So set `JCODEMUNCH_HTTP_TOKEN`, or bind `127.0.0.1` or one address that only the machines you mean can reach (a Docker bridge address is reachable from every container on that host). The `.deb` binds `127.0.0.1`, `docker-compose.yml` will not start without a token, and no recipe in these docs binds every interface without one (L-427).

  ⚠ Until v1.108.274 this list named `POST /org/report` and described it as the sole remote-write route. That was true when written and was not revisited when the runtime-ingest routes were added. Reported by [@elfrost](https://github.com/elfrost) ([#449](https://github.com/jgravelle/jcodemunch-mcp/issues/449)). The count is now pinned by `tests/test_security_disclosure.py`, because the promise this section makes is that the enumeration is *complete*, and a sentence cannot keep that promise on its own.

Beyond the token-counting file and the user-invoked calls listed above, the base package makes no other network calls and leaves no other persistent processes. AI-summary extras call their configured provider's API only when you enable them — see the [extras matrix below](#optional-extras--system-surfaces-each-pulls-in).

---

## Python 3.10 advisory exceptions

Two optional dependencies have no patched release that installs on Python 3.10.
On Python 3.11 and later both are at a fixed release, except for the one Pillow
advisory noted below. The base package depends on neither.

- **`filelock` in `[semantic]` and `[all]`.** filelock 4.3.0 fixes every
  published filelock advisory, and it needs Python 3.11. On Python 3.11 and
  later these extras require `filelock>=4.3.0`. On Python 3.10 they pin
  `filelock==3.20.3`, the newest release that Python 3.10 can install
  outside every high-severity range.
  3.20.3 is still inside the low and medium advisories fixed in 4.3.0 (for
  example GHSA-22wc-j8c9-7gxg). Every other filelock that installs on 3.10 is
  inside those ranges too, and 4.1.0, the newest 3.10 can install, also
  carries the high-severity GHSA-v4x8-3wr5-3wq8. filelock reaches an install
  only through `sentence-transformers`. To leave these advisories behind,
  run the `[semantic]` extra on Python 3.11 or later.
- **`Pillow` in `[groq-explain]` and `[all]`.** It is installed on Python 3.11
  and later only, at a minimum version that fixes every Pillow advisory with a
  fixed release; on 3.10 the image path is not installed (see the extras matrix
  below). One advisory, GHSA-rr9w-vmjp-9cg9 (medium, in Pillow's ImageMath
  part), had no fixed release on PyPI in December 2026. jCodeMunch's own code
  uses Image, ImageDraw and ImageFont and never ImageMath.

`tests/test_filelock_extra_floor.py` fails if the filelock exception moves to
another Python or another release, or if this section stops naming it. Dropping
Python 3.10 support removes both exceptions; it is on the
[roadmap](ROADMAP.md#drop-python-310-support).

---

## Optional extras — system surfaces each pulls in

Most extras are pure-Python and self-contained. A few pull libraries that touch
system surfaces worth noting for managed-endpoint and SOC 2 / HIPAA-adjacent
deployments. For the base package alone, none of these surfaces are introduced.

| Extra | Transitive dependencies of note | System surfaces |
|---|---|---|
| (base, no extra) | none | none |
| `[local-embed]` | `onnxruntime` | local CPU inference (no network after model download); model fetched on first run |
| `[anthropic]` | `anthropic` SDK | outbound HTTPS to `api.anthropic.com` when AI summaries are enabled |
| `[gemini]` | `google-generativeai` | outbound HTTPS to Google AI endpoints when AI summaries are enabled |
| `[openai]` | `openai` SDK | outbound HTTPS to `api.openai.com` (or `OPENAI_API_BASE`) when AI summaries are enabled |
| `[groq]` | `openai` SDK | outbound HTTPS to Groq endpoints; used by the `gcm` CLI and speedreview Action |
| `[groq-voice]` | `sounddevice`, `numpy` | **microphone access** — `sounddevice.InputStream` opens the system audio device when the voice path is invoked |
| `[groq-explain]` | `Pillow` (Python 3.11+ only; not installed on 3.10, where no patched Pillow exists) | image decode / re-encode of attached screenshots |
| `[all]` | union of all the above | union of all surfaces above, including microphone (`[groq-voice]`) and image libraries (`[groq-explain]`) |

For managed-endpoint deployments where microphone access on developer machines
is policy-restricted (HIPAA, SOC 2, finance), pin to the base package or to the
specific provider extras you need. The voice and explain paths are opt-in
features, not part of the core MCP server functionality, and `[all]` is the
only extra that bundles them together.

