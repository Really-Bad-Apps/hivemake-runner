# Automatic runner and policy updates (Linux user systemd)

Implementation authorization: Jason, b993035b-fe78-4fa9-b121-98a88be0c496.
Automation decision: f8c3e292-6e10-4a34-9b46-46c80adeca5c. One-time owner enrollment
provides standing authority for compatible signed runtime, adapter and vendor-policy
updates, idle deferral, retries and safe rollback. Routine updates never create
HiveMake tickets, ask a model for permission, or require per-host approval.

This implementation is opt-in. Merely installing its code enrolls nothing. Current
installation/deployment holds are unaffected. Publishing, provisioning signing keys,
installing units and enrolling any real host remain separately authorized operations.

## Layout and trust

An enrollment names one runner UUID, OS UID, exact user service, canonical config,
state and socket paths, and an independent update root. Never select by hostname.
Vulcan's foo installation and coding UUID 9044cdeb-1b6f-49eb-8f5d-bc23515bb9a6 need
separate enrollment files, state locks, sockets, units and roots.

```
updates/
  enrollment.json              owner authority and settings; no credentials
  bootstrap.json               first generation; keep permanently for recovery
  current.json                 atomically replaced generation ID
  transaction.json             durable switch/rollback intent
  schedule.json                daily deadline, trust rotations, sequence floor, quarantine
  status.json                  latest public receipt
  receipts/<release>.json      last evidence per release
  units/                       generated units, never installed by the CLI
  releases/<archive-sha256>/
    runner/                    Python source
    .venv/                     installed offline at its FINAL absolute path
    adapters/                  exact supplied npm tree and lock
    policies/                  vendor policy JSON
    rendered/                  effective policy snapshots
    runner.yaml                generated config preserving owner settings
    manifest.json
    generation.json
    generation-seal.json        local prepared-tree integrity (files, modes and links)
    node-bin/node               enrolled Node executable; original PATH follows it
```

The original runner configuration, identity.json, runs.sqlite3 (and WAL), credentials,
provider authentication, logs and agent.yaml files remain outside the generation.
The launcher chooses a generation once and execs its interpreter/config; it does not
resolve a changing symlink separately for runtime and policies. The previous generation
and bootstrap are retained. No automatic pruning is implemented; disk preflight refuses
an update before downtime if staging space is insufficient. Operators may remove old
unreferenced generations outside active updates, retaining bootstrap/current/previous.

V1 deliberately retains the existing **same-OS-account trust boundary**. Enrollment
requires `same_account_trust_acknowledged: true`. Files are private (0700 directories,
0600 metadata) and update controls are Unix-socket-only, but a process with that account's
filesystem access can modify its enrollment/code. This is not a model-resistant sandbox.
There is no sudo, root service manager or arbitrary remotely supplied command facility.
Use a separately protected updater account/permission broker in a later design if OS
isolation from the runner account becomes necessary. Signed publisher code is trusted
code; no signature system can make a malicious trusted publisher harmless.

The owner key is an Ed25519 **public** key, base64 raw 32 bytes, bootstrapped through an
owner-controlled channel. Signing secrets never go to hosts. The envelope signs exact
canonical UTF-8 JSON bytes (sorted keys, compact separators, no NaN) carried as base64.
HTTPS without redirects is required for manifests and bundles. Every file/link is listed
and hashed in the signed manifest; the tar.gz itself has a signed SHA-256 and byte count.
Extraction rejects duplicates, missing/unlisted members, traversal, special/hard-link
files, reserved generation paths and escaping symlinks. Downloads and expanded sizes
are bounded. The receiver binds source.json to the signed source revision. A local
prepared-tree seal detects changed source, installed dependencies, config, permissions
and symlink targets before reuse/launch/rollback. This seal detects accidental drift;
it is not an independent trust boundary against the same OS account. Cached generations
recheck the signed compatibility contract and current Python/Node prerequisites.

Channel, platform, Python minor/Node major, update protocol, policy schema and SQLite
compatibility are checked before stop. A monotonic signed sequence prevents replay;
a sequence cannot be reused for different metadata. Expired metadata leaves the current
installation running. Signing-key rotation/revocation is carried in a manifest signed
by an already trusted, unrevoked key. Revoking all keys fails closed. Normal rollback
only restores the transaction's recorded previous generation; it never lowers the
highest accepted feed sequence. Invalid rotations leave trust/sequence state unchanged;
a missing or corrupt schedule fails closed instead of resetting that state. Explicit
owner rollback pins the selected generation.

## Versioned policies and permission boundaries

`policies/*.json` contains reviewed vendor instruction sections. The initial three
profiles preserve the existing Markdown templates and have distinct baseline grants:
`ticket-read-only`, `ticket-admin`, `ticket-workspace-agent`. Enrollment reconciles
legacy customized copies once, including manually customized prose. It does not infer
permissions from a model or silently merge arbitrary Markdown.

A profile grant has `capabilities`, exact `resources` per capability, placeholder
`values`, and a nonempty binding `restrictions` appendix. Vendor documents declare
`required` capabilities and optional `resources` requirements. Each section has
`requires` and `text`. Required capabilities/resources must be subsets of the owner
grant. Optional sections with ungranted capabilities are omitted. Unknown capabilities
are not implicitly granted. Resources are exact identifiers, not glob expansion.

The versioned admin policy additionally parameterizes `STAGING_PATHS`,
`CONTROL_PLANE_EXCEPTION`, `GIT_COMMIT_PERMISSION` and `GIT_PUSH_PERMISSION`;
copy the actual installed owner choices at enrollment (normally NONE/DISABLED/
restricted commit scope/NOT ALLOWED), rather than resetting them to vendor defaults.
All existing template placeholders also require their owner-provided values.
Template substitution is literal and deterministic. Unknown/unfilled markers fail
before stop. Owner values and restrictions are never rewritten by a release. Profile
names/role references remain the same. No agent markers, remote bindings or autonomy
flags are changed. A scope addition reports the missing capability identifiers; a
resource addition is reported as `<capability>:resource-scope` without exposing private
paths. Consult the signed manifest/policy diff for the exact resource delta.

A new policy hash is normal: wording, outcome reporting and procedure corrections
within the grant update without approval. The release publisher reviews semantic
consistency once and signs the capability classification. Receivers do not ask every
host to reread prose. Required expansions hold the affected bundle; optional additions
stay disabled. No runtime claims that a JSON schema proves a model obeys Markdown.
For new operation classes, use new capability IDs/sections, not a silently broadened
meaning of a baseline ID. Existing project rules and production-test consent remain
binding.

## Build one exact offline bundle

Run all build tooling from the repository's virtual environment. No host fetches Git,
runs npm install or builds Python source during an update.

Prepare reviewed wheels for the exact target platform/Python from the repository's
pinned requirements, including wheels built from the exact private Git SHAs. Supply
`wheels/provenance.json` mapping private normalized package names to their exact
`git+https://...@<40-character-SHA>` requirement. This is publisher evidence, not a
cryptographic proof that a wheel was built honestly. The payload builder checks names,
versions and exact Git references against requirements.txt. The signed inventory binds
the supplied wheel bytes. Never package source credentials or authenticated URLs.

Prepare adapters using the repository's pinned `npm ci --ignore-scripts` procedure on
the publisher machine. The node_modules tree, package.json and package-lock.json are
signed together. Review/test that tree against its lock before signing (including
platform-native dependencies); a file signature does not reproduce npm's resolver.

```
python -m runner.updates.payload --source /absolute/reviewed-checkout \
  --wheels /absolute/reviewed-wheels --output /absolute/new-payload
./build-publish.sh --payload /absolute/new-payload --metadata /absolute/metadata.json \
  --key /absolute/existing-private-key --key-id release-1 --output /absolute/new-output
```

The repository build-publish.sh is the offline packaging entry point. Despite its
conventional name it currently **does not publish**: it emits bundle.tar.gz and signed
manifest.json only. No signing secret is generated. Publishing these reviewed files to
the configured HTTPS feed is a separate authorized release operation. No Docker image
or `latest` Docker tag exists for this host bundle. A feed is an owner-selected
platform/channel-specific manifest URL, not a platform-guessing redirect service.

Metadata example (Unix expiry; choose real reviewed values before publication):

```json
{
  "sequence": 1,
  "expires_at": 1900000000,
  "channel": "stable",
  "revision": "FULL_40_CHARACTER_SOURCE_SHA",
  "platform": "linux-x86_64",
  "python": "3.13",
  "node_major": 24,
  "url": "https://YOUR_RELEASE_ORIGIN/immutable/bundle.tar.gz",
  "policy_version": "1",
  "policy_schema": 1,
  "protocol": 1,
  "state_read": [1],
  "state_write": 1
}
```

The packer adds the archive checksum, size and full file inventory. Tar metadata and
gzip timestamps are normalized for repeatability. `requirements-runtime.txt` contains
wheel names/versions and hashes, never VCS install URLs; staging uses `uv pip sync`
with offline/no-index/no-build/require-hashes and then `uv pip check`. Install commands
ignore uv configuration and inherited UV_/PIP_/PYTHON* overrides. The staged interpreter
imports the daemon and updater before the generation is marked complete. Python and Node
are installed prerequisites, not silently upgraded host-wide. Unsupported prerequisites
produce one consolidated blocker, not an attempted host package-manager operation.

## One-time enrollment and migration

An owner-authorized installation session must first establish a real idle window,
inspect the exact user unit/PID, preserve its environment file/logging, reconcile the
current profile restrictions and prepare a backup of changed configuration files.
No database snapshot is required. Do not make a running worker rewrite its own grant.
Custom adapter wrappers/flags, system units and macOS launchd are manual-only in v1.

In the owner runner.yaml set `auto_update: /absolute/private/update-root`, remove the
mutually exclusive legacy `self_upgrade` block, and retain roots, state, socket,
timeouts, mappings and all unrelated settings. Calculate the original config's SHA-256.
The CLI validates that digest and refuses subsequent silent configuration drift.

Create an enrollment JSON outside the new root with these fields:

- `runner_id`, `uid`, `service`, `config`, `config_sha256`, `state`, `socket`, `root`:
  exact existing installation identity and canonical absolute paths.
- `python`, `node`, `uv`: canonical absolute executable paths; supported baseline.
- `environment`: optional original runner EnvironmentFile path. Set it to preserve
  existing Loki configuration in the independent updater; no file is changed.
- `feed`, `channel`, `keys`: HTTPS manifest URL, stable channel and key-ID/public-key map.
- `profiles`: exact original profile-name map, each with capabilities, values, resources
  and restrictions. Use empty resources only when no explicit resource requirement is
  needed; preserve actual host scope in values and restrictions.
- `enabled: true` for standing automatic authority; false prepares a held installation.
- `pin: null`, `protocol: 1`, `same_account_trust_acknowledged: true`.

For example, a read-only profile grant is:

```json
{"capabilities":["ticket-read-only"], "values":{}, "resources":{},
 "restrictions":"Remain read-only. Preserve project ownership and production-test consent rules."}
```

```
python -m runner.updates.cli prepare-enrollment --enrollment /absolute/owner-enrollment.json \
  --manifest /absolute/signed-baseline-manifest.json --bundle /absolute/baseline-bundle.tar.gz
```

This creates the new root, stages/validates the signed baseline and generates units;
it does not stop the daemon or install/enable a unit. Under the authorized idle window,
install `units/90-hivemake-generation.conf` as that exact service's user-unit drop-in,
retiring any conflicting `90-hivemake-upgrade.conf`; preserve the original EnvironmentFile.
Install the generated `hivemake-update-<UUID>.service` and `.timer` in the same account's
user-unit directory, daemon-reload, start the runner and enable/start the timer. Verify
its normal startup identity and generation. Ensure the user manager survives logout and
starts at boot (owner-installed linger where needed). The units are independent, with
no PartOf/BindsTo relationship to the runner. Do not enable them for a sibling installation.

The timer checks local recovery every minute; only the durable daily deadline permits
release network traffic. The timer bootstrap delegates normal checks to the current generation’s worker, so
worker fixes update with the runtime. It retains its protocol-1 recovery engine for
an interrupted switch. The bootstrap generation stays permanently available even if
new code cannot start. Protocol changes requiring a new bootstrap are manual migrations;
protocol-1 runtime/adapters/policy updates require no new enrollment.

## Operation, recovery and controls

A normal check happens while idle, at least 24 hours after the previous attempt plus
0–2 hours jitter. Failed checks back off to seven days maximum. Busy hosts defer without
fetching; offline hosts retain the working version. State survives restarts. Backward
clock jumps clamp excessive future waits rather than creating catch-up bursts.

The worker stages before closing admission. A durable transaction then blocks new
session/run/execution/discovery admission; final draining also checks pending results,
cancellations and existing discovery. Existing execution-ID lookups still return their
recorded results. Idle conversations close so old policy snapshots cannot survive.
Drain has a five-minute bound and never cancels work to force an update.

The worker verifies the unit’s exact enrolled launcher binding before stop and recovery,
as well as the live service MainPID during drain. The generated drop-in preserves the
existing PATH; launch prepends only the enrolled Node shim. Python launch ignores Python
environment overrides and disables bytecode writes.

After fsynced stop intent, the worker stops only the named service, atomically changes
current.json and starts it. It verifies a new boot, service PID, exact generation,
unchanged runner UUID and agent inventory, loaded effective-policy hashes, local state
startup and adapter availability. Admission stays closed until commit. Startup and
rollback readiness each have a 120-second outer deadline covering inner polling calls.
External HiveMake registration is observable but not a startup-success requirement;
an external outage must not force a healthy local runner into a rollback loop.

A normal candidate failure restores runtime/config/policies together and quarantines
that candidate; durable SQLite execution history is never restored from a snapshot.
V1 accepts only state format 1 read/write compatibility, with no automatic incompatible
migration. The signed compatibility assertion still needs publisher regression tests.

After a worker crash or reboot, the independent timer consults the journal. Pre-stop
intent releases admission; stop/switch/verify/restoring intent restores the recorded
previous generation idempotently. The worker does not have to survive machine power-off.
Recovery also runs when updates are disabled. Corrupt journal/changed authority or failed
rollback keeps admission closed and creates actionable evidence; there is no endless
restart loop. Recovery precedes schedule loading: damaged scheduling state cannot prevent
an attempted restoration of the recorded working release; admission stays closed if
quarantine persistence then fails. Permanent pre-stop defects are actionable blockers,
not unlimited quiet deferrals. A successful commit is never undone merely because receipt publication
fails. Healthy previous releases continue serving after a successful rollback.

Commands use `--enrollment /absolute/update-root/enrollment.json`:

- `status`: private latest receipt; no operational action.
- `tick`: normal automatic schedule/recovery; `--now` is an owner-requested check.
- `disable` / `enable`: atomic settings change; disable before stop defers, recovery
  after stop completes. Recovery is not cancelled midway.
- `pin --release SHA256` / `unpin`: hold to one bundle or resume the channel.
- `rollback`: owner-requested compatible previous-generation rollback, then pin it;
  also retries an explicitly requested failed recovery.

Hold settings change no role/path grants. Scope changes require explicit owner edits,
reconciliation and compatible generation preparation; never edit a hash to hide drift.
A release-level decision may authorize a named cohort, but distribution of that owner
grant is still an owner installation action; this implementation does not let a vendor
release grant new authority to hosts.

## One report per release, quiet per-host evidence

`GET /updates` exposes bounded recent receipts through the existing private runner
listener. Responses are byte-bounded; oversized policy-hash details remain in local
receipts/logs, with compact summaries sent to collectors. The collector validates receipt
shapes and skips malformed rows. It carries IDs, versions/hashes, phases/reasons and missing capability labels,
not credentials, profile contents or private paths. This inherits the current runner
listener's tailnet trust boundary; it is not a new public authenticated endpoint.
Maintenance mutation remains Unix-only. Do not expose the listener publicly.

On the owner monitoring machine, configure a JSON list of `{runner_id, url}` sources.
URLs must be HTTPS or HTTP on loopback/Tailscale. Run the collector periodically using
your existing authorized scheduler:

```
python -m runner.updates.cli collect --sources /absolute/runner-sources.json \
  --output /absolute/update-report.json
```

It collects sequentially with bounded timeouts, validates runner identity, retains local
receipt evidence offline and writes one grouped report per release. It prints only new
or materially changed actionable reports; timestamps and unrelated successful hosts do
not re-notify an existing failure. Output can feed an owner-selected notification sink;
none is provisioned or messaged by this feature. No central API/schema deployment is
required. Offline/due/busy/retry/committed states are quiet. Repeated connectivity errors
become actionable after three scheduled attempts; trust/permission/rollback failures
are grouped immediately. Lost connectivity retains existing evidence and uses the normal
runner online/offline signal rather than synthesizing escalations.

`report --receipts ... --output ...` provides the same grouping for locally exported
receipt files. Each report lists grouped causes, affected UUIDs, remaining action and
missing capabilities. Per-host hashes/results remain in retained evidence. Collect on
a short interval if prompt reporting of a failed recovery is required; no agent ticket
or escalation is created automatically. A failed daemon cannot serve HTTP receipts, so
the independent updater also emits the complete safe receipt as structured `update_receipt`
logs using the existing logging configuration when its EnvironmentFile is enrolled. These
remain available in Loki even when the runner daemon cannot start; normal offline alerts
and local updater journal remain fallbacks. HTTP collection resumes after recovery.
A configured Loki-based monitor can group these records by release; HTTP collection alone
cannot retrieve a stopped daemon’s receipt. This is an explicit monitoring limit.

## Local validation and rollout limits

Tests use ephemeral signing keys, offline wheel fixtures, temporary state, fake
supervisors and disposable standalone daemon processes. They cover signature tamper,
replay/expiry/rotation, archive integrity/path escape, policy subsets, two-installation
locks, idle/drain/disable races, startup/rollback failure, crash journal phases, SQLite
preservation, real offline staging and policy switching, and report deduplication for
40 hosts. The integration path runs the daily worker, signed fixture feed, actual offline
installation, generation launcher, daemon readiness and operator rollback/pinning.
Review regressions inject interruption after actual durable journal writes, reject
changed cached contracts/contents and service bindings, exercise missing/corrupt trust
state, and check bounded secret-safe reporting. Tests do not authenticate provider
logins or prove model policy compliance. The systemd interface is fixture-tested;
installed units have not been activated during development.
No production host, deployment, signing secret or enrollment was changed during development.

Before rollout, review the exact packaging/signing inputs, exercise the installed user
units in an authorized local canary and separately authorize any production activity.
The initial supported path is Linux user-systemd with standard adapters. macOS/system
units, native binary packaging, OS sandboxing, automatic incompatible SQLite migrations
and signing-secret provisioning are outside this release's supported scope.
