# HiveMake Runner

A host daemon that runs Codex and Claude through the Python Agent Client Protocol
SDK. Deploy it on machines containing your projects and provider logins.
The REST gateway lives in **HiveMake server**; this repository contains no Flask
API container or Docker image build.

Native-terminal attachment and reply injection have been retired. Ordinary ACP
execution remains supported. See [retirement notes](docs/TERMINAL_ATTACHMENTS.md)
for compatibility behavior and preservation of delivery history. Runner-owned
persistent sessions are a separate future feature, not enabled by this cleanup.

```text
Client → HiveMake API → Tailscale HTTP → runner daemon → Codex / Claude
                         ↑
             Owner-key registration + heartbeat
```

## Install

Follow the [reusable installation guide](docs/INSTALL.md) for a complete,
per-user systemd installation, credential setup, agent binding, acceptance,
troubleshooting and upgrades. It includes the provider-token environment fix
validated on Vulcan and commands suitable for handing to another host agent.

Linux, Python 3.12+ and Node.js 22+ are required; the guide uses Python 3.13.
Agents execute as the runner's OS user. Different execution accounts need
separate instances, state directories, sockets and listener ports. Provider
authentication must be available to the service, not only the interactive shell.

The alternative `deploy/hivemake-runner.service` template is a **system unit**;
the installation guide instead creates a **user unit** with lingering enabled.
Choose one deployment method for an instance. Preserve its `identity.json` and
`runs.sqlite3` across upgrades, and never clone its identity to another instance.

## Logging

The daemon uses `byteforge-loki-logging` with the automatic Loki label
`application="hivemake-runner-<hostname>"`, using the system's `socket.gethostname()`.
For example: `hivemake-runner-vulcan`, `hivemake-runner-apollo`,
`hivemake-runner-zeus`. No per-host application-name setting is needed.
JSON records include `hostname` and the effective OS account's `os_user`;
multiple user runners on one host share the application label. Run lifecycle
events include `run_id`, `session_id`, `agent_id`, and completion status/error
metadata. `runner_ready` includes `runner_id`.

Local console mode remains the default (`DEBUG_LOCAL=true`) so upgrading an
existing runner does not require credentials before it can start. To enable
Loki, configure the service's private environment file:

```dotenv
DEBUG_LOCAL=false
LOG_LEVEL=INFO
LOKI_ENDPOINT=https://YOUR_LOKI_HOST/loki/api/v1/push
LOKI_USER=YOUR_LOKI_USER
LOKI_PASSWORD=YOUR_LOKI_PASSWORD
LOKI_CA_BUNDLE_PATH=/absolute/path/to/ca-bundle.pem
```

All four `LOKI_*` settings are required. Use a CA file readable by the service
user (the system trust bundle for public certificates); never disable TLS
verification to bypass configuration problems. Do not copy a container's CA
path to the host without checking it. Keep `runner.env` mode 600 and credentials
out of Git and chat. Follow [installation and upgrades](docs/INSTALL.md) and
coordinate an idle window before restarting an existing runner.

Loki mode retains JSON stderr output for systemd's journal. Missing configuration
fails startup; an unreachable Loki endpoint at startup produces a warning and
falls back to console-only logging. That fallback stays local until a restart.
Shutdown attempts a bounded queue flush. Shipping is best-effort, not a durable
audit trail: inspect the journal for shipping failures.

Only runner-owned loggers ship remotely. Prompts, responses, raw ACP events,
adapter stderr and third-party protocol logs are not sent to Loki. Owner runner
credentials and `LOKI_*` variables are excluded from child-agent environments;
provider authentication still reaches the adapter.

Example read-only Loki queries:

```logql
{application="hivemake-runner-apollo"}
{application=~"hivemake-runner-.+"} | json | os_user="foo"
{application="hivemake-runner-vulcan"} | json | run_id="EXECUTION_UUID"
```

After an authorized rollout, inspect the ordinary `runner_logging_configured`
and `runner_ready` records; a synthetic test ticket is not necessary to inspect
startup logging. New production tests still need specific consent.

## Registration and availability

The daemon registers immediately after its listener starts, then every 30 seconds
with its ID, display name, endpoint and current project inventory. Registration
uses `Authorization: Bearer <owner-key>` and is scoped to that owner. The key is
removed from the environment before child agents start. Registration failures
are retried without logging the key or response body. No redirects are followed.
The HiveMake origin must use HTTPS or HTTP over a literal Tailscale IPv4 address.

HiveMake marks a runner offline after 90 seconds without a successful heartbeat.
New requests are rejected when offline or unreachable; there is no queue or
automatic retry of work submissions. Existing local runs continue if HiveMake
is unreachable. Revoking the registration key blocks registration and dispatch;
replace the key and restart the service to rotate it.

Omit `hivemake_url` only for standalone development without registration. The
Unix socket remains available for local diagnostics. It is owner-only.

## Discover projects

Place an `agent.yaml` in a project under one of the configured discovery roots:

```yaml
version: 1
id: example-developer
name: Example Developer
harness: codex  # or claude
```

The marker's directory is the workspace. Discovery runs at daemon startup and
every 60 seconds by default, and on explicit refresh. Set `discovery_interval`
in runner.yaml to a positive number of seconds (restart the daemon to change it).
The interval is measured from scan completion; filesystem scan time is additional.
Each completed refresh immediately schedules publication to HiveMake, without
waiting for the normal 30-second heartbeat. Network failures retry on heartbeats.
Scans run off the event loop and do not interrupt active sessions: existing sessions
retain their original agent and instruction snapshots; new sessions use the updated
inventory. Automatic discovery also runs in standalone mode. It scans nested projects, skips dependency directories and
virtual environments, and does not follow symlinks. Duplicate IDs on one host
are excluded with discovery errors. Different runner hosts can use the same
agent ID: API calls identify both the runner UUID and agent ID.

`ready` means the adapter executable exists, not that provider login was verified.
Project instructions and MCP configuration remain the harness's responsibility;
verify their loading before using real projects. A workspace is a working
directory, not an OS security boundary.

## Shared runner instruction profiles

Write invocation-specific instructions once in a shared UTF-8 Markdown file.
Register its name in the daemon's `runner.yaml`:

```yaml
instruction_profiles:
  ticket-read-only:
    file: /etc/hivemake-runner/instructions/ticket-read-only.md
```

Then reference it from each project's `agent.yaml` (the same syntax for either harness):

```yaml
version: 1
id: example-developer
harness: codex
runner:
  instruction_profile: ticket-read-only
```

Two example profiles are provided together:
[ticket-read-only](examples/instructions/ticket-read-only.md) for inspection,
and [ticket-admin](examples/instructions/ticket-admin.md) for explicitly scoped
host administration. Follow the [profile customization and rollout guide](docs/INSTRUCTION_PROFILES.md)
before installation. The admin template's placeholders must be filled manually;
the runner reads literal Markdown and does not substitute or validate them.
Copy the selected profile to the configured location. Profile paths must be
absolute; names use lowercase letters, digits, underscores and hyphens (up to 64
characters, beginning with a letter or digit). Missing profiles, unreadable files,
invalid UTF-8, empty content, NUL characters or files over 64 KiB prevent new
sessions for that project. Discovery reports the project as unavailable on refresh.
Files are checked again at session creation, even if discovery previously succeeded.
Projects without a profile retain their existing behavior.

The daemon reads and snapshots the file when a session is created, before an
adapter is launched. Editing the Markdown affects new sessions immediately;
existing sessions retain their original text, even if their first prompt has not
yet been sent. Close and recreate a session to adopt a revision. Restart the daemon
to change profile-name/path mappings; refresh discovery to change project references.
Session and persisted run responses include `instructions` with the profile name,
SHA-256 of the original file bytes, and delivery method, but not its path or text.
Private ACP transcripts may still include the instructions echoed by a harness.

Delivery is implemented inside the runner for the pinned adapters:

| Harness | Delivery | Existing project rules |
| --- | --- | --- |
| Claude | `session/new` metadata appends to the `claude_code` system-prompt preset | Normal project instruction loading remains enabled |
| Codex | A separate text block precedes the first request in the same ACP prompt | Normal `AGENTS.md` loading remains enabled |

For Codex this is **user-level conversation context**, not a system message; it
generates no extra initialization turn. Codex ACP 2.17.0 also accepts an appended
system prompt at session creation. The runner does not use it yet, because it would
change how strongly existing profiles bind. Follow-ups reuse the initialized
conversation. Claude uses its adapter's native append mechanism, not a replacement
system prompt. Keep the pinned adapter versions, and verify these integration paths
when upgrading them.

The runner never writes `CLAUDE.md`, `AGENTS.md`, or project configuration to inject
instructions. Direct human launches are unaffected. These profiles are behavioral
instructions, not filesystem restrictions or a sandbox. Existing permission handling
is unchanged; the agent is expected to follow the shared profile just as it follows
project instructions. Ticket routing and human escalation are separate features.

## Which Codex runs

The Codex ACP adapter bundles its own Codex, which may be older than the one the
service account uses. A model that only the installed Codex knows then fails. At the
start of each Codex session the runner therefore picks, in order:

1. `CODEX_PATH`, when the owner set it in the service environment.
2. The newest installed Codex, when it is newer than the bundled one. The runner looks
   in the service `PATH`, `~/.local/bin`, `$CODEX_HOME/packages/standalone/current/bin`,
   `~/.npm-global/bin`, `/opt/homebrew/bin` and `/usr/local/bin`.
3. The Codex bundled with the adapter.

An installed Codex is ignored if its version check fails or takes over five seconds,
if it is inside the agent's workspace, or if another user could replace it. Updating
Codex takes effect at the next session, without a runner restart. The runner never
downloads or updates Codex. The log line `codex_selected` names the source and version.

The runner also starts Codex in the adapter's `agent` mode, with no network access and
no extra writable folders. Codex ACP 2.1.1 always did this; later versions would
otherwise let a trusted project's `.codex/config.toml` widen it. An owner can still set
`INITIAL_AGENT_MODE` or `CODEX_CONFIG` in the service environment. For read-only runs set
`INITIAL_AGENT_MODE=read-only`; `sandbox_mode` in `CODEX_CONFIG` alone does not apply.

When Codex or its provider rejects a turn, the run fails with one of these errors:
`codex_model_unsupported`, `codex_authentication_required`, `codex_usage_limit` or
`codex_provider_error`. `error_detail` adds the Codex version and the provider's
message, shortened and with recognizable tokens removed. The message is left out of
owner-policy runs, and the whole detail out of private administrator runs.

### Unattended Codex runs

Commands in a dispatched Codex run cannot leave its sandbox. They can write in the workspace
and the temporary folders, including the shared `/tmp`, have no network, and cannot read the
runner's state directory or `~/.config/hivemake-runner/runner.env`. A request to run a
command outside, or for wider permissions, is refused at once and the agent carries on. MCP
tools such as HiveMake's run outside the sandbox and keep working; Codex's automatic
reviewer checks them.

So `psql`, `gh`, `curl`, `ssh`, Docker and Git over the network do not work in these runs.
`.git` and `.codex` in the workspace are read-only, so an agent cannot commit either. Work
that needs these must be driven by a person or go through an MCP tool. That includes the
[ticket-authorized runner upgrade](docs/SELF_UPGRADE.md). Interactive sessions and Claude
runs are unchanged.

Commands can still read other files the service account can read, such as `~/.codex/auth.json`
or a runner key kept anywhere but the path above. `.git` and `.codex` folders below the top
of the workspace stay writable. In a workspace that holds several repositories, a run could
leave a Git hook or Codex setting there that takes effect when something else uses that
folder later.

The runner passes these limits on the Codex command line, above user and project
configuration, and changes no Codex file. `allow` rules in `~/.codex/rules` or a project
do not skip the sandbox. `INITIAL_AGENT_MODE=read-only` still tightens a run; no other
value, and no access setting in `CODEX_CONFIG`, has an effect.

**Not contained:** programs that Codex starts itself from user or project
configuration, such as hooks and local (stdio) MCP servers, run outside the sandbox with the
service account's access. Review that configuration before dispatching work to an agent.

This needs Codex 0.179.0 or newer and a working Codex sandbox, both checked before the
first model request. Otherwise the run fails with `codex_version_unsupported` or
`codex_sandbox_unavailable`; it never continues without the limits.

#### Before every Codex or adapter upgrade

The limits rely on an experimental Codex setting and on details of the pinned adapter. The
runner uses the installed Codex when it is newer than the bundled one, so **Codex can change
without a runner release**. Install the new version where agents do not use it yet, put it
first on `PATH`, and run the containment tests on a host with a working Codex sandbox:

```bash
npm ci --prefix adapters --ignore-scripts
source bin/activate
python -m pytest -rs tests/test_codex_containment.py                          # Codex on PATH
HM_TEST_CODEX=bundled python -m pytest -rs tests/test_codex_containment.py    # bundled copy
```

Every test must pass and, on Linux, **none may be skipped**: without the pinned adapter or a
sandbox they all skip, which proves nothing. Run the two commands one after the other: Codex
0.180 and an older Codex can refuse to start their sandboxes side by side. The tests need no
login and send nothing to a real model or HiveMake. `HM_TEST_CODEX_ACP` can name another
copy of the pinned `codex-acp`.

## Use through HiveMake

Use your HiveMake origin and owner runner key (or a human login for dispatch).
The server returns a key's secret only once, at creation.

```bash
# List hosts; select a runner's generated id from the response.
curl "$HIVEMAKE_URL/api/runners" -H "Authorization: Bearer $HIVEMAKE_OWNER_API_KEY"

curl "$HIVEMAKE_URL/api/runners/$RUNNER_ID/agents" \
  -H "Authorization: Bearer $HIVEMAKE_OWNER_API_KEY"

curl -X POST "$HIVEMAKE_URL/api/runners/$RUNNER_ID/sessions" \
  -H "Authorization: Bearer $HIVEMAKE_OWNER_API_KEY" \
  -H 'Content-Type: application/json' -d '{"agent_id":"example-developer"}'

curl -X POST "$HIVEMAKE_URL/api/runners/$RUNNER_ID/sessions/$SESSION_ID/runs" \
  -H "Authorization: Bearer $HIVEMAKE_OWNER_API_KEY" \
  -H 'Content-Type: application/json' -d '{"prompt":"Explain this project."}'

curl "$HIVEMAKE_URL/api/runners/$RUNNER_ID/runs/$RUN_ID" \
  -H "Authorization: Bearer $HIVEMAKE_OWNER_API_KEY"
```

All execution endpoints are under `/api/runners/{runner_id}`:

| Method / suffix | Purpose |
| --- | --- |
| GET `/agents` | Current discovered projects, availability and errors |
| POST `/agents/refresh` | Rescan local roots and immediately schedule registry publication |
| POST `/sessions` | Fresh conversation, body `{"agent_id":"..."}` |
| GET `/sessions/{id}` | Session state and active run |
| DELETE `/sessions/{id}` | Close idle session (409 if busy) |
| POST `/sessions/{id}/runs` | Submit `{"prompt":"..."}`; returns 202 |
| GET `/runs/{id}` | Status, response, events, errors and stop reason |
| POST `/runs/{id}/cancel` | Cancel; poll until finished |

One run per agent may be active, across all sessions. Overlap returns
`409 agent_busy`. Follow-ups use the same live session. Timeout, failure or
cancellation expires the session. Close unused sessions to release capacity.
A timeout submitting work can mean it was accepted: inspect the session's
`active_run` before deciding to retry.

Restarting HiveMake does not affect local work. Restarting the daemon expires
sessions, retains results, and marks unfinished runs `interrupted`. SQLite uses
WAL and FULL synchronous writes. Failed result writes remain in memory with
`persistence_pending: true`; new submissions receive 503 until storage recovers.
Pending in-memory results are not durable across crashes. No transcript retention
policy is implemented; keep state files private.

## Listener trust boundary

**Legacy network listeners have no application authentication by default.**
Bind the daemon only to its Tailscale address and restrict tailnet access. Anyone
who can reach its listener can execute agents as the service account. The owner
key authenticates registration with HiveMake. It cannot sign dispatches.

The opt-in `authenticated_dispatch: true` requires HTTPS registration and a
separately confirmed import on the server. Keep private network restrictions.
The daemon holds a renewable 90-second signing lease in memory. The private
TCP listener authenticates requests and replies, accepts timestamps within
30 seconds and persists used nonces across restart. A rejected renewal or
expired lease blocks new network work. Removing the flag alone cannot reopen
a converted state directory. Revocation blocks server use immediately and
an offline daemon's existing lease expires within 90 seconds.

Keep the local owner socket, agent.yaml and old profiles. Imported markers
require signed snapshots even when approached through legacy session routes.
Other markers retain local instructions. Central policy and shared text are
applied once per execution. Local folders must already exist without aliases.
For signed read-only and workspace runs, the marker must name the approved
profile. Admission requires a matching sealed generation, a simple grant for
that profile and a verified active owner block. An active delegated block
replaces its original. A missing, changing or unsupported grant stops launch.
The runner appends only the private limits to the approved instructions and
folder scope. They can restrict work further and conflicts require human
review. The configured timeout notice is added once. The timer still applies.

Protocol 1 receipts retain the public policy hash. They do not attest to the
private block or prove that an imported folder list preserves local intent.
Exact retries recover the existing execution under the same enrollment.
Progress stays in memory. Only the final ticket result is forwarded, with
literal echoes of private restriction lines withheld. A free-form message can
still paraphrase sensitive information. No profile provides an OS sandbox.
Tailscale encrypts inter-host traffic. Do not expose the listener publicly.

ACP permission requests are automatically approved (`allow_once` preferred), except in
unattended Codex runs, where only MCP tool calls are. Harness sandbox settings are not
weakened. Future human approval through HiveMake escalation is not implemented. Provider subscription logins remain on
the host; the runner does not initiate login or fall back to API-key billing.
Prompts, responses and events can contain private data. Logs omit prompt content,
adapter stderr and registration credentials. Keep credentials, state and local
configuration out of Git.

## Private admin equivalence check

Unconverted admins keep their local profiles. The synthetic opt-in path requires a
confirmed per-marker `admin_scope_sha256`, signed admin capability and a sealed
installation. No release or registration enables this path. Drain attempts and
finish active decisions and recovery journals before any enrollment change.

The central `ticket-admin` revision holds the public operating procedure as
plain UTF-8 text. The verified owner can change procedures in HiveMake, for
example by requiring two stable health samples before maintenance. The next
new attempt uses the approved procedure. Rollback creates another central
revision. Neither operation writes a host policy file.

The runner verifies both documents and renders the sealed local profile using
installed grants, host and account checks and current private restrictions.
A Compose-derived grant still requires live discovery minus reservations.
A fixed grant instead requires the sole capability `ticket-admin`, a named
project (a Compose project name optionally preceded by a canonical absolute
file path) and an explicit list of unique, comma-separated service keys in
`OWNED_SERVICES`. Each key uses the Compose service-name syntax. The runner
preserves the list verbatim and never reads Compose membership for this grant.
Missing or malformed evidence, `NONE`, wildcards, unused grant fields,
resource grants and mixed reservation declarations defer central delivery.
Existing local sessions keep the established local rules.

The enrollment scope hash covers the exact effective local text, including
any active delegated restriction. Review the actual list and exclusions
locally before confirming it. A matching public hash cannot replace this
review. Conflicting base, loaded, current activation or reviewed hashes block
new work. A historical activation on another release is not a current receipt.
Keep disputed imports deferred until the owner reconciles the evidence.

Only the local profile supplies configuration. Central
prose never goes through grant substitution or service discovery. The runner
places the procedure verbatim before a fixed precedence statement and the
binding local profile. It rejects reserved delimiters, scope declarations and
placeholder syntax. The combined text must fit 65,536 UTF-8 bytes. The shared
lifecycle must still match the installed unattended instructions.

The owner reviews the meaning of the procedure. The runner cannot detect
contradictory prose or enforce an OS sandbox. Local limits remain binding and
conflicts require human handling. Changed service access, local policy or private
restrictions require separate scope review. Extra folders remain unsupported.
A signed preview returns only the effective text hash.
The runner recomputes it and checks the pinned value before launch.

At admission the runner freezes that text for the session. It persists the
received and effective policy hashes and a local enrollment binding. Recovery
uses the same execution and request, even after a restart or inventory change.
Interrupted attempts stay interrupted. New attempts must pass live checks.
The result contains IDs, status, bounded outcome and receipt only. The runner
discards private progress and free-form answers. Ambiguous output, clarification
or redirect requests go to human handling. The local harness sees the effective
instructions. Keep the harness and its own data under owner control.

For a private amendment, review the exact local diff in the owner terminal.
Use an owner-only file at `<update-root>/private-proposals/<proposal_id>.json`
with exactly `proposal_id`, `runner_id`, `ticket_id`, `base`, `profile`,
`before` and `after`. Verify the SHA-256 of the exact file bytes before approving
its UUID and digest in HiveMake. Keep the file local through activation. A file
alone grants nothing. The existing verified decision, idle checks, journal and
activation receipt still apply. A changed scope digest requires fresh review
before new work can start.

## Development

```bash
source bin/activate
uv pip install --python bin/python --override git-overrides.txt -r requirements.txt -r dev-requirements.txt
ruff check runner tests
pytest
```

Regenerate runtime pins with `uv pip compile requirements.in -c requirements.txt
--override git-overrides.txt -o requirements.txt`; preserve existing pins unless
deliberately updating a dependency. The override pins the logging library's
transitive Git dependency to an immutable commit.

Run uv from the repository root so it reads the seven-day registry release
cutoff in `uv.toml`. To upgrade one package, remove its pin from a temporary
copy of `requirements.txt`, use that copy for `-c` and add
`--upgrade-package NAME`. Review the resulting pins, then rerun the command
above to restore the reproducible header and constraint annotations.

The source lock combines exact registry versions and Git commits. The payload
builder checks those pins against the target wheels and generates
`requirements-runtime.txt` with a SHA-256 hash for each wheel. Offline updates
require those hashes.

Tests exercise real ACP subprocesses using a deterministic fake agent, including
permissions, cancellation, process cleanup, recovery, registration and identity.
They do not prove provider authentication or project MCP configuration. Verify
both real harnesses in disposable projects before directing production work.

The retired standalone Flask gateway remains in Git history at the prototype
release. Retire its deployment only after migrating clients to HiveMake and
verifying the new registration and dispatch path.

### Idempotent unattended executions

`PUT /executions/{execution_uuid}` accepts `agent_id` and `prompt`. The caller
chooses a UUID and persists it before submission. Repeating the same UUID and
payload returns its durable run, including after daemon restart; a different
payload returns 409. Admission still rejects a busy project. There is no queue.
Use `GET /runs/{execution_uuid}` to recover a lost response. Each new execution
gets a fresh session with the project's shared instruction profile. These
sessions close automatically when execution finishes. Existing interactive
session endpoints keep their original behavior.

## Automatic runtime and policy updates

Owner-enrolled systemd and launchd installations can use repository-trusted releases
covering Python runtime dependencies, Node adapters and vendor policy revisions.
Routine checks, deferrals, retries and rollback need no per-host approvals. Owner
scope stays separate; genuine expansions produce consolidated release-level reports.
See [AUTO_UPDATES.md](docs/AUTO_UPDATES.md) for packaging, enrollment, controls, recovery,
report collection and the explicit same-account trust/monitoring limitations.
For a binding restriction, approve the exact amendment once on the
[HiveMake ticket](docs/AUTO_UPDATES.md#automatic-ticket-amendment-of-a-binding-restriction).
Eligible stock Linux timers delegate activation and recovery without a manager reload.
[Manual grant maintenance](docs/AUTO_UPDATES.md#change-an-installed-grant) is separate.
Never edit the live enrollment or run this from a ticket session.
Nothing is enrolled or restarted by installing this code.

Normal automatic-update discovery uses GitHub Releases (`feed: github://Really-Bad-Apps/hivemake-runner`). Public downloads need no runner credentials. `build-publish.sh` packages checksum-bound release assets without signing keys; only explicit `--publish` uploads and publishes them. Git push alone never updates runners. See [automatic updates](docs/AUTO_UPDATES.md) for optional scoped authentication and publication controls.

### Runtime version inventory (pending server rollout)

The daemon snapshots `source.json` and, where present, `manifest.json` beside
its executing payload once at startup. Registration carries this `running_build`
(source SHA, artifact SHA256 build ID, release sequence, platform and channel)
independently of auto-update or self-upgrade enablement. Staging another payload
or changing a checkout does not change the running process's snapshot. Checkouts
without build metadata report an unknown version; git HEAD is not runtime proof.

Deploy additive database/API inventory support first, then upgrade existing
runners. Legacy reporters remain unknown until upgraded. The server must persist
null when a reporter omits metadata, so downgrading cannot leave an old version
displayed as current. Offline inventory retains last-reported build information
qualified by the server's Unix `last_seen_at` and online status.

An upgraded reporter sends metadata immediately on startup. Only an exact
unsupported-field validation response triggers legacy registration on the next
normal heartbeat. Successful registration advertises `running_build_supported:
true` when supported, allowing reporting to resume following a server upgrade.
Other validation and authentication errors do not trigger fallback. This is the
intended additive contract, not a claim of server or fleet deployment. Athena
owns production migration execution. Policy-adoption reporting is separate.
