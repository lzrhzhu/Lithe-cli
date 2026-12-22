# Security policy

## Supported versions

Only the latest `0.x` line receives security fixes — currently the most
recent `0.4.x` release. Older lines are not patched: upgrade first, then
report if the problem persists.

## Reporting a vulnerability

Use the repository's private vulnerability reporting on GitHub: the
**Security** tab → **Report a vulnerability**. Please do not open a public
issue for anything that exposes an API key or lets a run escape its
workspace; a private report gives everyone a fix before the details are
public.

## Scope

lithe-cli is a thin host over the `lithe` agent kernel: it owns the
configuration, the endpoint and the front-ends, and reuses the kernel's
execution guards. The trust boundaries, and what sits on each:

- **Credentials.** `$LITHE_HOME/config.json` holds the saved profiles' API
  keys. It is written atomically (temp file + replace) with owner-only
  permissions — mode `0600`, or an ACL restricted to the current user on
  Windows — and the temp file is private from its first byte.
  `--api-key-file` / `--api-key-env` pin a key for one invocation without
  putting it in `argv`. Every request that carries the key (`lithe models`,
  the in-session `/models` fetch, the wizard's probe) goes through
  `_CredentialGuard`, which refuses to follow a redirect out of the
  request's origin, so a redirecting gateway or proxy never receives the
  key. `--api-key` itself does put the secret in `argv`; that is documented,
  not a bug.
- **Command execution is a speed bump, not a sandbox.** The kernel's
  dangerous-command classifier blocks the obvious catastrophic commands
  before `run_command` runs, but it is a classifier: `run_command` runs
  with the host user's authority, is **not sandboxed** and is **not
  undoable**. `run_code` runs under bubblewrap where `bwrap` is installed
  and **unsandboxed** otherwise (`lithe doctor` shows which backend is in
  effect). **Both are on by default** — a coding turn needs its
  verification loop — so run lithe-cli only on a host and workspace you
  trust, and pass `--no-shell` / `--no-code` (or `/set shell off` in a
  session) on one you were merely asked to read.
- **Workspace and downloads.** Workspace path sandboxing (every tool path
  resolves strictly inside the workspace) and the default deny set (`.env`,
  `.ssh`, `*.pem`, ...) come from the kernel (`lithe>=0.2.2` is the floor
  for exactly that reason). `download_file` re-validates every redirect hop
  against its SSRF rules.
- **Undo** reverts the file and todo mutations a run recorded. It is a
  convenience, not a transaction, and it never covers `run_command` or
  `run_code` side effects.
- **Diagnostics.** The opt-in log (`LITHE_LOG`) never records message
  contents, task text or API keys; endpoint lines carry the profile, model,
  host and a masked key (`sk-ab…wxyz`, presence only for a short key).

Model output is untrusted by design — the guards above are what keeps it
from touching anything outside the workspace. A bug in the kernel's own
guards is fixed in the kernel (`lithe`) and reaches the CLI through its
dependency floor; reports found by way of the CLI are welcome here all the
same.

### Out of scope

- Anything that requires local access to the user's own account or machine
  (reading `~/.lithe` directly, a malicious workspace the user was talked
  into running lithe-cli in — `run_command` / `run_code` are on by
  default — or a compromised endpoint answering with hostile tool calls on
  an unsandboxed host).

## Response

Best effort: a report is acknowledged within 7 days. A fix, when one is
warranted, ships in the next patch release.
