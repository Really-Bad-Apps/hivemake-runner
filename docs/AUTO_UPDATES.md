# Automatic runner and policy updates (Linux user systemd)

Implementation authorization: Jason, b993035b-fe78-4fa9-b121-98a88be0c496.
Automation decision: f8c3e292-6e10-4a34-9b46-46c80adeca5c. One-time owner enrollment
provides standing authority for compatible repository-trusted runtime, adapter and vendor-policy
updates, idle deferral, retries and safe rollback. Routine updates never create
HiveMake tickets, ask a model for permission, or require per-host approval.

This implementation is opt-in. Merely installing its code enrolls nothing. Current
installation/deployment holds are unaffected. Publishing releases and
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
isolation from the runner account becomes necessary. Repository publisher code is trusted code; checksums cannot make a malicious trusted publisher harmless.

Jason's accepted trust decision (ae7bdb58-6561-42ec-952b-6f4e60781595): **GitHub access trust is enough**.
Normal enrollment explicitly names `feed: "github://Really-Bad-Apps/hivemake-runner"`;
omit `keys` (and optionally set `trust: "github"`). No signing key or public-key
provisioning is required for packaging, publication, enrollment or updates.
The trusted boundary is that repository's publisher access and HTTPS GitHub API/asset
provenance. The canonical manifest's exact size and SHA-256 must match GitHub asset
metadata; its bundle hash/size must match the selected bundle asset. The release tag
must resolve to the manifest's exact source SHA. Missing GitHub digests fail closed.
SHA-256 supplies integrity relative to trusted GitHub metadata, **not independent
publisher authentication**. Compromise of repository write access can publish trusted code.
Asset redirects are bounded to approved GitHub asset hosts and receive no Authorization
header. Every file/link is inventoried and hashed; the archive has a SHA-256 and byte count.

Existing nonempty `keys` configurations infer `trust: "signed"` and continue requiring
Ed25519 signatures; no unsigned fallback exists. Generic HTTPS feeds remain signed-only
and reject redirects. Signed mode retains canonical envelope verification and trusted
key rotation/revocation. Explicit `--key`/`--key-id` packaging supports these installations.
An unsigned release will not update a signed installation. Changing trust mode or
repository requires owner-authorized baseline/bootstrap migration, preserving the
accepted sequence floor; deleting keys or resetting schedule state is not a migration.
Existing signed authority hashes and serialized state remain backward-compatible.
New GitHub generations bind repository identity into authority hashes and durable trust
state. Use a baseline containing this keyless implementation for new enrollment.

Extraction rejects duplicates, missing/unlisted members, traversal, special/hard-link
files, reserved generation paths and escaping symlinks. Downloads and expanded sizes
are bounded. The receiver binds source.json to the declared source revision. A local
prepared-tree seal detects changed source, installed dependencies, config, permissions
and symlink targets before reuse/launch/rollback. This seal detects accidental drift;
it is not an independent trust boundary against the same OS account. Cached generations
recheck the release compatibility contract and current Python/Node prerequisites.

Channel, platform, Python minor/Node major, update protocol, policy schema and SQLite
compatibility are checked before stop. A monotonic release sequence prevents replay;
a sequence cannot be reused for different metadata. Expired metadata leaves the current
installation running. In retained signed mode, signing-key rotation/revocation is carried in a manifest signed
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
paths. Consult the release manifest/policy diff for the exact resource delta.

A new policy hash is normal: wording, outcome reporting and procedure corrections
within the grant update without approval. The release publisher reviews semantic
consistency once and publishes the capability classification. Receivers do not ask every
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
versions and exact Git references against requirements.txt. The checksummed inventory binds
the supplied wheel bytes. Never package source credentials or authenticated URLs.

Prepare adapters using the repository's pinned `npm ci --ignore-scripts` procedure on
the publisher machine. The node_modules tree, package.json and package-lock.json are
inventoried together. Review/test that tree against its lock before publication (including
platform-native dependencies); a file checksum does not reproduce npm's resolver.

```
python -m runner.updates.payload --source /absolute/reviewed-checkout \
  --wheels /absolute/reviewed-wheels --output /absolute/new-payload
./build-publish.sh --payload /absolute/new-payload --metadata /absolute/metadata.json \
  --output /absolute/new-output
```

The repository build-publish.sh packages for GitHub Releases by default. It emits
`hivemake-<channel>-<platform>.manifest.json` and `.tar.gz`, binding the manifest URL to
`https://github.com/<repo>/releases/download/runner-<channel>-<sequence>-<platform>/<bundle>`.
The default repository is `Really-Bad-Apps/hivemake-runner`; override with `--github-repo`.
Use a new monotonically increasing sequence for every release of a channel/platform.
Metadata `url` is generated by the packer; no separate feed hosting is required.

Packaging alone has no network/publication side effects. After separate release approval,
append `--publish` to the same build-publish.sh command. The script uses the publisher's
`gh` authentication, verifies/creates a tag at the exact source SHA, creates a draft
with both assets, checks GitHub-reported asset sizes and SHA-256 digests, then publishes
it and promotes GitHub's latest marker. Publication failure stops the script; it never overwrites an
existing release or asset. An interrupted upload can leave a draft. Resume the exact existing release files through
the same script (after release authorization):

```
./build-publish.sh --publish --github-repo Really-Bad-Apps/hivemake-runner \
  --output /absolute/existing-output \
  --resume-manifest /absolute/existing-output/hivemake-stable-linux-x86_64.manifest.json
```

Resume verifies the existing canonical metadata/local bundle, tag SHA and every existing remote
asset digest/size. It uploads only missing assets; mismatches, incomplete starter assets
or unavailable digests fail closed for publisher investigation. It never deletes or
clobbers assets. An already published identical release is a no-op; a published
incomplete release is an error. Serialize publication per tag. This tooling does not
provision GitHub repository immutability settings: authorized repository writers can
still mutate mutable releases outside it. Repository access, HTTPS provenance and persisted sequence checks are the trust boundary. Expired manifests are refused for publication.
Publisher write credentials never belong on runners. Publishing a
release is distinct from pushing commits or tags; Git push alone triggers no update.

Discovery uses `feed: "github://Really-Bad-Apps/hivemake-runner"` in enrollment and the
existing `channel` field. It scans the bounded GitHub releases listing, skips drafts/prereleases and unrelated
tag names, and selects the highest numeric sequence in the canonical tag
`runner-<channel>-<sequence>-<platform>`. API order, commit date and latest markers do
not decide the update. The highest matching release must have exactly the two required
uploaded assets with valid IDs and sizes; a broken newest release fails closed rather
than silently choosing an older one. Pagination
is bounded to 1,000 entries, with an explicit blocker on overflow. No matching release
is a quiet daily deferral. The selected manifest must bind the exact repository,
tag and bundle filename. Manifest sequence and bundle size must match GitHub metadata;
its GitHub digest/source binding, expiry, sequence, platform and checksum checks
remain mandatory. Discovery and each complete redirect/download operation have a 300-second outer
deadline, rather than a fresh budget per redirect. Byte limits apply to identity-encoded
response bytes; automatic HTTP decompression and cookies are disabled. Recognized rate
limits defer with daily backoff and become actionable after three failed attempts.
GitHub's latest marker, release title and commit order cannot bypass
these checks. An invalid selected release fails closed instead of falling back
to potentially stale metadata. Existing direct HTTPS enrollment remains supported only with signatures.

### Runner read access

Read-only repository inspection on 2026-12-08 confirmed this repository is public.
Anonymous access is the default; no gh login or token provisioning is needed on runners.
The updater never reads gh credentials or silently consumes GH_TOKEN/GITHUB_TOKEN.
For private repositories or authenticated quota needs, optionally set
`github_token_env: "HIVEMAKE_RELEASE_TOKEN"` and supply that environment variable to the
independent worker through its owner-managed EnvironmentFile. It contains a dedicated
fine-grained token restricted to the selected repository, Contents: read. Enrollment
stores only the environment variable name. Missing/expired/revoked credentials fail
closed and enter the existing consolidated reporting/backoff path; the running release
continues. Authorization is attached only to the initial api.github.com request, never
forwarded to redirected/CDN destinations. Tokens, response bodies and signed redirect
URLs are not included in public failure reasons.

An interactive gh login is account/environment-specific (HOME/GH_CONFIG_DIR, accessible
credential store, GH_TOKEN/GITHUB_TOKEN precedence). Being logged in in a shell does not
establish service access. We deliberately avoid copying a broad personal login across
hosts. If scoped tokens are needed later, choose an expiry permitted by organization
policy and rotate the secret in the worker's EnvironmentFile before expiry; subsequent
oneshot invocations read it afresh. This requires owner credential provisioning outside
this implementation. For a future larger private fleet, a GitHub App could centralize
short-lived credential issuance; no such service is needed for this public repository.

Official references: [release asset permissions/download redirects](https://docs.github.com/en/rest/releases/assets#get-a-release-asset),
[gh environment](https://cli.github.com/manual/gh_help_environment),
[token scopes/expiry](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens).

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
- `feed`, `channel`: explicitly `github://Really-Bad-Apps/hivemake-runner` and `stable`.
  Omit `keys`; `trust: "github"` is optional. Existing signed enrollments retain their keys.
- `github_token_env`: optional explicit token environment variable name; omit for public anonymous access.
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
python -m runner.updates.cli prepare-enrollment --enrollment /absolute/owner-enrollment.json
```

Use a baseline containing GitHub source support for new GitHub enrollments. An older
bootstrap that cannot parse this source/auth configuration needs an owner-authorized
bootstrap migration, not an in-place edit of its trust metadata.

Optional cached --manifest/--bundle inputs still require matching live repository metadata. Signed legacy enrollment requires both local files.

Preparation rejects changes to the owner enrollment/configuration during staging and persists only the validated grant.

This creates the new root, fetches and validates the selected GitHub baseline, stages it and generates units;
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
migration. The publisher compatibility assertion still needs publisher regression tests.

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

Tests cover keyless GitHub enrollment and retained signed mode with ephemeral keys, offline wheel fixtures, temporary state, fake
supervisors and disposable standalone daemon processes. They cover signature tamper,
replay/expiry/rotation, archive integrity/path escape, policy subsets, two-installation
locks, idle/drain/disable races, startup/rollback failure, crash journal phases, SQLite
preservation, real offline staging and policy switching, and report deduplication for
40 hosts. The integration path runs the daily worker, keyless GitHub and signed fixture feeds, actual offline
installation, generation launcher, daemon readiness and operator rollback/pinning.
Review regressions inject interruption after actual durable journal writes, reject
changed cached contracts/contents and service bindings, exercise missing/corrupt trust
state, and check bounded secret-safe reporting. Tests do not authenticate provider
logins or prove model policy compliance. The systemd interface is fixture-tested;
installed units have not been activated during development.
No production host, deployment, signing secret or enrollment was changed during development.

Before rollout, review the exact packaging/repository inputs, exercise the installed user
units in an authorized local canary and separately authorize any production activity.
The initial supported path is Linux user-systemd with standard adapters. macOS/system
units, native binary packaging, OS sandboxing, automatic incompatible SQLite migrations
and signing-secret provisioning are outside this release's supported scope.
