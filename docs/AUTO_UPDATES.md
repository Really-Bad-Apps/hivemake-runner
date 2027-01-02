# Automatic runner and policy updates (systemd and launchd)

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
  bootstrap.json               original launcher generation; keep permanently
  delegated-policy.json        private restriction state, pending rollback and receipt
  delegated-policy.bound       enrolled authority marker after first completed attempt
  policy-timer-status.json     last timer readiness transition and Unix timestamp
  current.json                 atomically replaced generation ID
  transaction.json             durable switch/rollback intent
  grant-change.json            private grant recovery data during an owner change
  schedule.json                daily deadline, trust rotations, sequence floor, quarantine
  status.json                  latest public receipt
  receipts/<release>.json      last evidence per release
  units/                       generated units, never installed by the CLI
  releases/<archive-sha256>/
    runner/                    Python source
    .venv/                     installed offline at its FINAL absolute path
    adapters/                  exact supplied npm tree and lock
    policies/                  vendor policy JSON
    rendered/                  sealed baseline profiles before delegated amendments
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
unreferenced generations outside active updates, retaining bootstrap/current/previous. Keep any generation a loaded updater still
names until the [override removal](#removing-the-stable-8-override-temporary) finishes.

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

### Compose-derived admin grant

First install a generation that supports this feature. For initial enrollment
or an [owner grant change](#change-an-installed-grant), add `compose-derived`
alongside `ticket-admin` in that profile's capabilities. Merge this example
into its existing `values` after adapting it to the local host.

```json
{
  "HOSTNAME": "example-host",
  "OS_USER": "foo",
  "COMPOSE_PROJECT": "/home/foo/docker-compose.yml foo",
  "OWNED_SERVICES": "NONE",
  "HOST_RESERVED_SERVICES": "nginx,proxy"
}
```

Review the [file, identity and reservation rules](INSTRUCTION_PROFILES.md#compose-derived-service-ownership)
and every eligible service before opting in. Preserve all other values, resources
and restrictions including Git approvals. The optional vendor section emits the
reservation line only for opted-in owners. The sealed policy and grant preview
show the declaration with NONE. The runner validates scope during staging and
grant preparation, then fills the list in memory at session start. File membership
changes affect the session hash without changing the installed policy hash or
authority. No refresh ticket or enrollment change is needed for those changes.
Use the owner procedure to change reservations or revert to a static list by
removing the capability and restoring explicit `OWNED_SERVICES`. Never edit the
installed enrollment or rendered file in place.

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

For first publication of already packaged CI/native assets, use
`./build-publish.sh --publish --publish-manifest /absolute/assets/<manifest>.json
--output /absolute/assets` (on one line). This verifies the existing manifest,
bundle checksum and repository binding and creates the draft before uploading;
it preserves the exact artifact bytes. `--resume-manifest` is only for a release
whose draft already exists after an interrupted publication. Supply
`--native-check /absolute/native-check.json` for a native build receipt.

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
remain mandatory. Discovery/metadata have 300-second outer deadlines; bundle transfers
larger than the manifest limit have a 1,800-second total budget, including redirects,
with 15-second connection and 30-second no-data read limits. Byte limits apply to
identity-encoded response bytes; automatic HTTP decompression and cookies are disabled.
Partials are deleted on failure or cancellation: there is no Range/resume support.
Every retry downloads afresh and must pass the full size/hash/inventory checks before staging.

Normal successful/no-release checks remain daily with up to two hours of jitter.
Transport timeouts, disconnects, incomplete bodies, HTTP 408/429/5xx and GitHub rate
limits retry after 5–6, 10–12, 20–24, 40–45, then 55–60 minutes. Retry-After (seconds
or HTTP date) and exhausted GitHub rate-limit reset times are minimum waits, even
when longer than the ordinary cap. The timer only acts when due and idle; there is
no in-process retry loop. A pre-network reservation survives process death. After
three transient failures the receipt becomes actionable/blocked but timed retries
continue. Trust, TLS validation, platform, configuration and other permanent errors
pause automatic attempts in `retry-status.json`; after correcting the cause, the
owner explicitly runs `tick --now` to recheck. Pins/quarantine remain enforced.

`update_schedule` structured Loki events report attempt, retry_scheduled, blocked,
up_to_date, transaction outcome and finished, with next_attempt Unix seconds and
failure count. Waiting/disabled/paused status is emitted at most hourly; repeated
busy receipts are also limited to hourly. `schedule.json`, `retry-status.json`,
`status.json` and `receipts/` retain local state. Worker logging initializes after
exec delegation, uses the existing enrolled environment, and flushes on exit (up
to five seconds). Loki remains best-effort: missing configuration, startup errors,
network outages or SIGKILL can prevent delivery; local state remains the fallback.
Existing bootstrap versions may still emit their old per-minute initialization
messages before delegation. Runtime events do not need a plist logging migration,
but these fixes only take effect once the new worker generation is installed;
older workers still govern downloading that first update.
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

Use a **human-driven session of the owning host agent**, outside the runner being
changed. Identify the actual OS account/UID, runner UUID, service, config, state,
socket, EnvironmentFile and agent/profile mappings before touching files. Do not
infer ownership from a hostname or assume `/home/foo`; enroll each installation
separately. Preserve role bindings, identity, credentials, SQLite/WAL and owner
restrictions. Choose the platform branch below: Linux x86-64 user-systemd or
macOS Apple Silicon per-user launchd, with standard adapters. Stop with a
compatibility report for other layouts rather than adapting them silently.

### Platform gate before bootstrap

| Platform / supervisor | Release | Required runtime |
|---|---|---|
| Linux x86-64 / user-systemd | `runner-stable-1-linux-x86_64` | Python 3.12, Node 24, uv |
| macOS Apple Silicon / user launchd | `runner-stable-1-darwin-arm64` | Python 3.13, Node 26, uv |

Python **minor** and Node **major** must match the manifest; these are not minimum
versions. Use native arm64 executables on Mac, not Rosetta/x86-64. Do not replace
host runtimes silently. A GUI LaunchAgent requires the user to log in after reboot.

The Mac bundle was built on native Apple Silicon with Python 3.13.17/Node 26.14.0.
Offline dependencies, runner imports and both ACP adapter initialization checks
passed. Helios subsequently reported successful enrollment, unchanged identity and
three ticket-read-only agents, and two normal updater runs on source `4472310d`.
Subsequent fixes still require native owner validation; Linux fixtures do not prove it.

### Bootstrap the published auto-update release

Existing checkouts may not contain `runner.updates`. Download the matching release:
[Linux sequence 1](https://github.com/Really-Bad-Apps/hivemake-runner/releases/tag/runner-stable-1-linux-x86_64)
(source `75b9a93149da28b90a442d1d4f4e1502f8c44234`) or
[Mac sequence 1](https://github.com/Really-Bad-Apps/hivemake-runner/releases/tag/runner-stable-1-darwin-arm64)
(source `4472310d08be9841793b87fda4bca6e19db65c1a`). These contain Python runtime,
adapters and policies, not standalone executables. No signing keys or GitHub
credentials are needed.

Run these commands in **Bash** as the identified account. Set `PREP` to a new
canonical absolute private directory, `PYTHON` to the canonical installed matching
Python executable, and `UV` to the canonical uv executable. The commands prepare
tooling without changing the running service:

```bash
set -euo pipefail
umask 077
: "${PREP:?Set a new private absolute preparation directory}"
: "${PYTHON:?Set the verified canonical Python executable for this platform}"
: "${UV:?Set the canonical uv executable}"
mkdir -m 700 "$PREP"
cd "$PREP"
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64)
    PLATFORM=linux-x86_64
    MANIFEST_SHA=56af7ad29c981df9441f0722aa5de1066121b69fb09c1ce0ef97889bf6ace887
    BUNDLE_SHA=bf89836c60305d2f669002d1de62e6c91e7e527058c461ba0b57ca0b75f33d85
    ;;
  Darwin-arm64)
    PLATFORM=darwin-arm64
    MANIFEST_SHA=e758423211ea407829a1a339d0aacd2125424374e1ababd2c16ba14288daee6b
    BUNDLE_SHA=d461300c373ea6402bc1916a39f3e8c28a49f614304d4bb0606b08afdc379e47
    ;;
  *) echo 'Unsupported platform; stop and report compatibility' >&2; exit 1 ;;
esac
RELEASE_BASE="https://github.com/Really-Bad-Apps/hivemake-runner/releases/download/runner-stable-1-$PLATFORM"
curl --fail --location --proto '=https' --proto-redir '=https' --max-time 300 "$RELEASE_BASE/hivemake-stable-$PLATFORM.manifest.json" -o manifest.json
curl --fail --location --proto '=https' --proto-redir '=https' --max-time 300 "$RELEASE_BASE/hivemake-stable-$PLATFORM.tar.gz" -o bundle.tar.gz
printf '%s\n' "$MANIFEST_SHA  manifest.json" "$BUNDLE_SHA  bundle.tar.gz" > SHA256SUMS
if [[ "$PLATFORM" == darwin-arm64 ]]; then
  shasum -a 256 --check SHA256SUMS
else
  sha256sum --check SHA256SUMS
fi
mkdir -m 700 source
tar -xzf bundle.tar.gz -C source
"$UV" venv --no-config --python "$PYTHON" "$PREP/bootstrap-venv"
"$UV" pip sync --no-config --python "$PREP/bootstrap-venv/bin/python" --offline --no-index --require-hashes --no-build --find-links "$PREP/source/wheels" "$PREP/source/requirements-runtime.txt"
"$UV" pip check --no-config --python "$PREP/bootstrap-venv/bin/python"
cd "$PREP/source"
source "$PREP/bootstrap-venv/bin/activate"
```

The exact archive above was checked for inventory, paths, links and checksums before
publication; do not extract if either checksum fails. Continue below from this
prepared source/venv. The guide is maintained in GitHub; the release bundle does not
contain later documentation edits.

### Preserve scope, prepare enrollment and activate

An owner-authorized installation session must first establish a real idle window,
inspect the exact user unit/PID, preserve its environment file/logging, reconcile the
current profile restrictions and prepare a backup of changed configuration files.
Use supported admission/drain controls or an owner-managed maintenance window to
prevent new work racing the idle check. Wait for active jobs, pending results and
cancellations; never force-stop active work. If safe draining is unavailable, leave
the installation unchanged. No database snapshot is required. Do not make a running
worker rewrite its own grant.
Custom adapter wrappers/flags and system-level services remain outside this procedure.
The documented literal-env macOS wrapper is replaced by the generated launchd
launcher while preserving its original environment file and installation identity.

In the owner runner.yaml set `auto_update: /absolute/private/update-root`, remove the
mutually exclusive legacy `self_upgrade` block, and retain roots, state, socket,
timeouts, mappings and all unrelated settings. Calculate this resulting owner
config's SHA-256 after those edits.
The CLI validates that digest and refuses subsequent silent configuration drift.

Create an enrollment JSON outside the new root with these fields:

- `runner_id`, `uid`, `service`, `config`, `config_sha256`, `state`, `socket`, `root`:
  exact existing installation identity and canonical absolute paths.
- On Mac add `supervisor: "launchd"` and `launchd_plist`: the exact canonical
  `~/Library/LaunchAgents/<existing-label>.plist` path; `service` is the actual
  existing label (for Helios, `ai.hivemake.runner`), not a systemd name.
  On Linux omit these fields and keep the existing `.service` name.
- `python`, `node`, `uv`: canonical absolute executable paths; supported baseline.
- `environment`: optional original runner EnvironmentFile path. Set it to preserve
  existing Loki configuration in the independent updater; no file is changed.
- `feed`, `channel`: explicitly `github://Really-Bad-Apps/hivemake-runner` and `stable`.
  Omit `keys`; `trust: "github"` is optional. Existing signed enrollments retain their keys.
- `github_token_env`: optional explicit token environment variable name; omit for public anonymous access.
- `profiles`: exact original profile-name map, each with capabilities, values, resources
  and restrictions; follow [Versioned policies and permission boundaries](#versioned-policies-and-permission-boundaries). Use empty resources only when no explicit resource requirement is
  needed; preserve actual host scope in values and restrictions.
- `enabled: true` for standing automatic authority; false prepares a held installation.
- `pin: null`, `protocol: 1`, `same_account_trust_acknowledged: true`.

Enrollment seals the entire profile grant, including the restrictions appendix.
Editing the installed `enrollment.json` directly can prevent the next launch,
including after a reboot. Use [Change an installed grant](#change-an-installed-grant)
for later edits. Keep a private copy of the approved original.

A single binding reference is sufficient when host rules already live in a project
instruction file. For example, set `restrictions` to
`"/home/foo/CLAUDE.md remains binding project policy. Where it is stricter, it wins."`
after reviewing that host's actual policy. Keep this field nonempty for compatibility
with retained bootstrap readers. The reference text is sealed. The updater neither
reads nor hashes the referenced file. Ensure each harness loads and follows that file
in the relevant workspace. Later file edits do not change the rendered hash.
Removing a duplicated restriction may expand what the agent can do. Review the
vendor policy and host rules before authorizing it.

For example, a read-only profile grant is:

```json
{"capabilities":["ticket-read-only"], "values":{}, "resources":{},
 "restrictions":"Remain read-only. Preserve project ownership and production-test consent rules."}
```

```
python -B -E -m runner.updates.cli prepare-enrollment --enrollment /absolute/owner-enrollment.json \
  --manifest "$PREP/manifest.json" --bundle "$PREP/bundle.tar.gz"
```

Use a baseline containing GitHub source support for new GitHub enrollments. An older
bootstrap that cannot parse this source/auth configuration needs an owner-authorized
bootstrap migration, not an in-place edit of its trust metadata.

The cached manifest/bundle above still require matching live repository metadata.
If a newer release supersedes the pinned baseline, stop and reconcile that release
before proceeding; do not silently change the expected hashes. Omitting these optional
inputs selects/downloads the current eligible release. Signed legacy enrollment
requires both local files.

Preparation rejects changes to the owner enrollment/configuration during staging and persists only the validated grant.

**Enrolling a Linux runner again:** preparation stops with `existing_updater_override`,
before creating or downloading anything, if the updater has a drop-in in
`~/.config/systemd/user/hivemake-update-<UUID>.service.d/` or the matching `.timer.d/`.
Updaters run their generated units without drop-ins. One left from an earlier enrollment
could start a release that no longer exists, while the runner itself stays online. Review
the file, move it to a private backup outside the systemd directories and prepare again.

This creates the new root, fetches and validates the selected GitHub baseline, stages it and generates units;
it does not stop the daemon or install/enable a unit. Review the staged policies and
configuration before either platform activation. **Mac owners now continue at
[Mac activation](#mac-activation)**; do not run the systemd steps below.

**Linux activation:** under the authorized idle window,
install `units/90-hivemake-generation.conf` as that exact service's user-unit drop-in,
retiring any conflicting `90-hivemake-upgrade.conf`; preserve the original EnvironmentFile.
Install the generated `hivemake-update-<UUID>.service` and `.timer` in the same account's
user-unit directory. Review staged rendered policies, config and units against the
owner grant before activation; profile names must match published policies/<name>.json.
Do not broaden grants or discard custom restrictions to make a profile fit. During
the established idle window, daemon-reload, restart only the exact enrolled service
and enable/start its timer. If startup fails, restore the saved prior config/unit
layout without replacing durable state; never leave a broken service unnecessarily.
Verify passive normal startup identity and generation. Ensure the user manager survives logout and
starts at boot (owner-installed linger where needed). The units are independent, with
no PartOf/BindsTo relationship to the runner. Do not enable them for a sibling installation.

For the enrollment receipt, read normal journal/service status and the local GET
`/update-maintenance` status without submitting work. Record new boot/PID, unchanged
UUID and agent/role inventory, expected generation and effective-policy hashes,
normal adapter readiness, no active maintenance transaction, active independent timer
and `schedule.json` next_check. CLI `status` alone is not daemon readiness evidence.
No synthetic tickets, forced updates/rollback, `tick --now`, production tests,
migrations or indexing are part of this procedure. Report any exact compatibility
or idle-window blocker. Ordinary compatible updates then run under standing authority.

The timer checks local recovery every minute; only the durable daily deadline permits
release network traffic. The timer delegates normal checks to the current generation’s worker. An
active or unreadable transaction keeps execution in the loaded timer generation.
The original launcher stays permanently available. Incompatible protocol changes
still require owner migration. The Linux transition below keeps protocol 1.

### Linux updater and policy recovery

Every Linux runner has the same updater: the two generated units, unchanged and without
drop-ins, running the bootstrap release. It delegates ordinary ticks to the current
release after verifying its seal and enrollment authority. Which release was installed
first makes no difference. Policy changes have their own journal, so an interrupted one
is always restored by the current release. An active `transaction.json` stays with the
bootstrap release, which recovers interrupted release switches. Enrollment and the
sealed generation remain unchanged by policy changes. Before publishing the first pending
journal, the worker retires any incompatible previous target in the terminal release
record. That also prevents older rollback commands from selecting a release that would
ignore the amended restrictions. All generation files are retained. Policy sync never
reloads the user manager, and unrelated pending units can stay pending.

1. On an idle tick the delegated worker checks the loaded timer and launcher,
   exact commands, updater PID, unit files, absence of conflicting overrides,
   bootstrap interpreter and code, current seal, accepted manifest, service
   identity, enrollment and holds. Keep the original bootstrap permanently.
   Pins, quarantine, disabled updates and retry holds prevent new activation, as does
   running an older release than the newest accepted one. Policy sync resumes after that.
2. An authenticated decision can replace one exact restriction in the current
   effective policy. The worker atomically writes private pending state under
   the installation and settings locks after closing admission and rechecking
   idle. The existing local maintenance request carries only the transaction
   ID. The daemon closes old idle sessions, composes profiles using the sealed
   vendor templates and unchanged capabilities, and reports effective hashes.
   New sessions remain blocked until the worker verifies identity, inventory,
   hashes, expiry and timer binding and commits the receipt atomically.
3. After interruption, the next delegated tick restores and verifies the prior
   restrictions before ordinary checks, even with updates disabled. Admission
   stays closed on an unreadable journal or an unconfirmed restoration. The
   daemon also loads policy state at startup. Keep both delegated files private
   and together. Their checksums detect corruption within the existing trusted
   account boundary. Only authenticated HiveMake decisions can initiate changes
   through the worker.
4. New vendor releases and compatible rollbacks recompose the effective
   restrictions with each generation. The updated worker refuses a runtime
   without delegated support once policy state exists. Do not use older
   tooling to downgrade or overwrite owner state. The separate manual grant
   editor refuses to overwrite an installation with delegated state. Continue
   using the ticket flow for restriction changes.
5. Check `policy_timer_status` or `policy-timer-status.json` for
   `delegated_recovery_verified`, then match a fresh HiveMake snapshot to
   the running release and effective hashes. `delegated_restore_pending`
   means admission remains closed. `delegated_policy_restored` means the
   attempt rolled back. `delegated_policy_committed` records local adoption.
   Use the ticket receipt to confirm delivery. Readiness and runtime version
   alone cannot prove adoption.

Changed unit files, any drop-in or an ambiguous binding stop policy synchronization
without affecting release updates. Launchd keeps its separate grant journal.

#### Removing the Stable 8 override (TEMPORARY)

Stable 8 gave some runners a `90-hivemake-recovery.conf` drop-in, which ran ordinary
ticks through a fixed newer release, and a `timer-recovery.json` record. Delete this
section with `runner/updates/retire_override.py` once every Linux runner has neither file.

The first idle tick of a release with that module checks that the file is exactly the
runner's own and that the bootstrap release is sealed and its updater command runs. It
then deletes the file, reloads the user manager and deletes the record. None of this
starts while any other unit has pending changes: `policy-timer-status.json` shows
`policy_timer_manager_dirty` and a tick after their own reload, or a reboot, does it.
Release updates continue meanwhile, but policy sync waits. Either the old or the
generated command works at every step, including after an interruption. Anything
unexpected leaves the files alone. Runners with updates disabled or held keep the file
until updates resume.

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
- `rollback` selects and pins a compatible previous release or retries a failed
  release recovery. Use `recover-grant` for a pending grant change.
- `apply-grant` and `recover-grant` require a separate interactive owner terminal.

## Automatic ticket amendment of a binding restriction

For normal vendor policy changes the existing release path above is sufficient.
A release preserves the binding appendix even if its template changes.
For a literal change to that appendix, the assigned developer posts a proposal
as described in HiveMake server RUNNERS.md. The owner reviews the runner,
profile and exact wording on the HiveMake ticket and selects **Approve policy
change** once. The independent timer handles delivery, activation and
reporting. No owner shell,
TTY, second approval, host ticket or escalation is involved. A ticket note
saying the owner agreed has no authority.

Linux runners use their [separate recoverable restriction state](#linux-updater-and-policy-recovery).
Mac runners need sealed grant recovery support in both the current release and loaded timer.
The worker checks the effective systemd or launchd binding before delivery
and activation. The enrolled HTTPS HiveMake origin becomes trusted
to convey human owner decisions. The timer needs the existing registration
key in its private service environment. HTTP-only registration, missing
credentials, disabled updates, and blocked workers do not activate decisions.
No new per-change secrets or host configuration are required. The existing
same-account trust assumption still applies. Release signatures and GitHub
provenance continue to govern bundles independently.

On enabled idle timer ticks, even between daily release checks, the worker
sends the release, effective profile hashes and an opaque base over HTTPS
without redirects. The base covers installation identity, sealed authority,
release, hashes, transaction and a private revision nonce. The server may
return a single authorized amendment. Only one exact occurrence may change.
Capabilities, resources, placeholder values, other restrictions and other
profiles are preserved. For example, replacing a File Friend URL prohibition
does not grant credential sharing, staging, transfers or database writes.

On launchd, the worker consumes the base durably in private `policy-attempt.json`, drains
and reseals the same release using the existing grant transaction, and checks
the restarted service and generation before reopening admission. A bundle pin
continues to govern the release. Interrupted automatic transactions restore
the prior state on the next recovery tick, including while updates are disabled.
A corrupt journal or failure to restore keeps admission closed. Manual grants
retain their own recovery path. The next successful idle sync supplies the
decision UUID and the hashes verified at activation, even if a vendor release
subsequently changed the live snapshot. Check the ticket for the recorded
outcome.
A missing receipt does not authorize resubmission with a different base.

## Change an installed grant

This separate manual CLI covers owner maintenance outside the automatic ticket
flow. Use it on systemd or launchd once the **current generation** contains
the commands. The owner must drive it outside any runner ticket session, even if
a ticket carries approval. Use the enrolled account and a private terminal.
The CLI checks UID, terminal input/output and unattended/legacy runner environment
markers. These checks prevent accidental use within the same-account trust model.
They cannot isolate a hostile process with the owner's filesystem access.

1. Identify the canonical root and current SHA from the installation. Use the
   current generation's CLI throughout, including for settings and recovery.
   Keep the exact path for interrupted-session recovery. Never run a stale
   bootstrap CLI by hand during a grant change. The automatic timer may stay on.
   The root and its active release must share a filesystem for atomic renames.
   Keep the original and edited copies outside the update root and out of Git.
   For example, in the same Bash session, substitute the verified paths and SHA.

   ```bash
   ROOT=/absolute/private/update-root
   ENROLLMENT="$ROOT/enrollment.json"
   RELEASE="$ROOT/releases/<current-sha256>"
   PRIVATE=$(mktemp -d)
   umask 077
   cp "$ENROLLMENT" "$PRIVATE/original.json"
   cp "$ENROLLMENT" "$PRIVATE/edited.json"
   chmod 600 "$PRIVATE/original.json" "$PRIVATE/edited.json"
   cd "$RELEASE"
   .venv/bin/python -B -E -m runner.updates.cli apply-grant --help
   ```

2. Edit only the existing profiles in `$PRIVATE/edited.json`. Review capabilities,
   exact resources, placeholder values and binding restrictions. Preserve profile
   names, service and identity, feed/trust, pin, enabled state and all other fields.
   Review the diff in the private terminal. It can contain sensitive host details.
   Never paste it into a ticket.

   ```bash
   .venv/bin/python -B -E -m runner.updates.cli apply-grant \
     --enrollment "$ENROLLMENT" --edited "$PRIVATE/edited.json"
   ```

3. Check both authority hashes, every changed grant field, effective policy diff
   and old/new policy hashes. A dormant capability can change authority even when
   policy text is identical. For an intended change, repeat with `--apply`, review
   again and type the displayed runner UUID when prompted. No unattended override
   is provided.

   ```bash
   .venv/bin/python -B -E -m runner.updates.cli apply-grant \
     --enrollment "$ENROLLMENT" --edited "$PRIVATE/edited.json" --apply
   ```

4. Expect `committed`, a new boot, the same UUID, release and agents, and the
   reviewed policy hashes. Check passive readiness as at enrollment. A busy
   installation, stale review, config drift, invalid grant or failed drain needs
   investigation or a later retry. Do not cancel work. The command takes the
   installation and settings locks, closes admission, drains and verifies the
   service binding. After stopping only that runner it replaces the rendered
   profiles, seal, metadata and enrollment under a durable recovery record.
   It verifies startup before reopening admission. The release SHA, vendor files,
   bootstrap, unit files, SQLite history, schedule, pin, quarantine and trust
   floor stay unchanged. A previously blocked feed still requires separate
   investigation and the normal owner retry procedure.

### Grant recovery and reversal

A failed start or verification attempts to restore the prior enrollment, profiles
and seal and verify a fresh boot. A `rolled_back` result means the edit failed.
If the command is interrupted, wait for it to exit and check `status` with the
same CLI in a separate owner terminal. An unfinished grant transaction reports
`needs_attention` with `grant_pending`. The original protocol-1 timer leaves
admission closed across reboots.

```bash
.venv/bin/python -B -E -m runner.updates.cli status --enrollment "$ENROLLMENT"
```

Only for a pending grant, restore the prior grant with the same CLI.

```bash
.venv/bin/python -B -E -m runner.updates.cli recover-grant --enrollment "$ENROLLMENT"
```

Confirm the runner UUID and restored hashes. Before stop intent, recovery
releases admission without a restart.
After stop intent it repeats restoration and verifies startup. If restoration fails
or the journal or installed files have unexpected changes, preserve the private
journal and investigate before retrying. Never delete the hold, hand-edit hashes,
force a release rollback or rerun enrollment. A terminal transaction takes precedence
over a stale receipt or leftover grant file after a reporting failure.

To reverse a committed change, copy the **current** enrollment again and transfer
only the desired prior grants from the saved original. Review and apply as above.
This change seals the active release only. It resets the release rollback target
so a rollback cannot silently reinstate former permissions. Earlier cached releases
retain their old authority and fail closed on reuse. Keep bootstrap and recovery
anchors. If a cached release blocks staging, request a compatible fresh release
instead of deleting a retained generation. Future releases use the new grant
and can roll back to the newly sealed generation.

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

Review the exact packaging/repository inputs before rollout. Sequence 1 has separate
Linux user-systemd and Apple Silicon launchd bundles. Helios reported successful sequence-1 launchd enrollment; changes made afterward
remain locally fixture-tested until an authorized owner retry. There is no separate
fixture canary prerequisite. System-level units, OS sandboxing,
automatic incompatible SQLite migrations and signing-secret provisioning remain
outside the supported scope.

## Mac activation

After the common bootstrap and `prepare-enrollment` steps above, use the generated
`units/<service>.plist` and `units/ai.hivemake.update.<runner-uuid>.plist`. Both run
the verified bootstrap Python. The independent updater revisits recovery/scheduling
every 60 seconds; normal feed checks retain the daily schedule.

Preserve the existing plist, wrapper and original config in the private recovery
copy prepared before changing `runner.yaml`. The old wrapper itself is not edited.
Keep the original environment file, including credentials, logging and the owner's
approved HOME/PATH; the CLI parses literal KEY=VALUE without shell evaluation.
Do not copy credentials into plists or the release. macOS launchd does not source
interactive shell startup files.

Under the owner-controlled idle window described above, set `ENROLLMENT` to the
prepared root's `enrollment.json`. Run in Bash from the bootstrap environment:

```bash
set -euo pipefail
: "${ENROLLMENT:?Set the canonical prepared enrollment.json path}"
ROOT=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["root"])' "$ENROLLMENT")
LABEL=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["service"])' "$ENROLLMENT")
PLIST=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["launchd_plist"])' "$ENROLLMENT")
RUNNER_ID=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["runner_id"])' "$ENROLLMENT")
OWNER_UID=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["uid"])' "$ENROLLMENT")
[[ "$OWNER_UID" == "$(id -u)" ]] || { echo 'Wrong account' >&2; exit 1; }
WORKER="ai.hivemake.update.$RUNNER_ID"
WORKER_PLIST="$HOME/Library/LaunchAgents/$WORKER.plist"
[[ ! -e "$WORKER_PLIST" ]] || { echo 'Updater already exists; reconcile before retry' >&2; exit 1; }
plutil -lint "$ROOT/units/$LABEL.plist" "$ROOT/units/$WORKER.plist"
launchctl print "gui/$OWNER_UID/$LABEL"
# Proceed only after the original config/plist recovery copies and idle window are confirmed.
launchctl bootout "gui/$OWNER_UID/$LABEL"
# bootout returns before asynchronous label teardown completes.
DEADLINE=$((SECONDS + 40))
while launchctl print "gui/$OWNER_UID/$LABEL" >/dev/null 2>&1; do
  (( SECONDS < DEADLINE )) || { echo 'Runner teardown timed out; stop' >&2; exit 1; }
  sleep 1
done
# A missing GUI domain is an error, not proof that teardown succeeded.
launchctl print "gui/$OWNER_UID" >/dev/null
install -m 600 "$ROOT/units/$LABEL.plist" "$PLIST"
install -m 600 "$ROOT/units/$WORKER.plist" "$WORKER_PLIST"
launchctl bootstrap "gui/$OWNER_UID" "$PLIST"
launchctl print "gui/$OWNER_UID/$LABEL"
```

Verify normal runner readiness and unchanged identity before continuing. If either
fails, use the recovery procedure below instead of starting the updater. In the
same Bash session after that verification:

```bash
launchctl bootstrap "gui/$OWNER_UID" "$WORKER_PLIST"
launchctl print "gui/$OWNER_UID/$WORKER"
python -B -E -m runner.updates.cli status --enrollment "$ENROLLMENT"
```

Check passive normal startup identity, new boot/PID, agent/role inventory, generation,
policy hashes and adapter readiness as described in the common enrollment receipt.
CLI `status` alone is not daemon readiness. No synthetic ticket, forced update or
rollback test is required. Report the exact failure if native launchd behavior does
not work; do not improvise broader permissions or a different service layout.

If activation fails, boot out only the newly loaded updater/runner labels, restore
the saved original plist and original runner config, and bootstrap the original
plist. Leave UUID, SQLite/WAL, credentials and sibling installations intact. Preserve
the failed preparation for diagnosis; do not rerun `prepare-enrollment` over its
existing root. GUI login is required after reboot; no linger behavior is promised.

### Native artifact and validation path

Helios reports Python 3.13 and Node 26. Build and validate a **darwin-arm64,
Python 3.13, Node 26** candidate against the pinned dependency locks before
claiming that combination is compatible. Do not replace Helios runtimes to fit
the Linux bundle. If native wheels or adapters reject that baseline, report the
specific dependency and seek an explicit runtime decision.

On an authorized native Apple Silicon build environment, prepare the reviewed
clean source, matching wheelhouse/provenance and native adapter `npm ci` tree
using the release preparation section above. Do not copy Linux node_modules or
wheels. Assemble the payload, then run from the project virtual environment:

```bash
python -m runner.updates.native --payload /absolute/payload \
  --uv /absolute/uv --node /absolute/node
./build-publish.sh --payload /absolute/payload --metadata /absolute/metadata.json \
  --native-check /absolute/payload.native-check.json --output /absolute/new-release
```

Set metadata platform to `darwin-arm64`, Python to `3.13`, Node major to `26`,
reviewed source revision and a new sequence for that channel/platform. The native
check binds the payload inventory to an actual offline wheel install, dependency
consistency and daemon/CLI imports under the native interpreter. Packaging rejects
mismatched evidence when `--native-check` is supplied. The native check is optional
build evidence, not a separate canary prerequisite. A platform-correct wheelhouse
and native adapter tree remain necessary: the runtime cannot use Linux artifacts.
Use `build-publish.sh --publish` with release approval to publish a new immutable
Mac release; ordinary packaging does not publish or enroll any host.

After publication, the host owner follows this guide when asked to retry. Check
plist syntax, then perform the idle activation described above and inspect updater
status and runner readiness. Report any native failure with the updater reason,
service state and logs without exposing credentials. Preserve the old manual
installation until this retry succeeds. Do not claim native verification from
Linux unit tests or require a separate fixture test before attempting enrollment.

Native build evidence: [run 48158563780](https://github.com/Really-Bad-Apps/hivemake-runner/actions/runs/48158563780),
successful attempt 2. The manual-only workflow is in `.github/workflows/build-macos-bundle.yml`.
It performs no release publication or host enrollment.

### Environment, logs and retained runtime prerequisites

Before Mac activation, explicitly review literal `HOME` and `PATH` entries in the
private owner EnvironmentFile. HOME must name the owning account; PATH must include
its approved tool directories (for example `/opt/homebrew/bin`) and system tools.
Do not source shell profiles or copy the entire interactive environment. Credentials
stay in the private environment file, never in plist arguments or release files.
The launcher prepends the selected generation's Node shim and preserves this PATH.

New source generates stdout/stderr destinations under `<update-root>/logs`, with
0700 directory and 0600 files for both runner and updater. Treat logs as private:
subprocess output can contain sensitive data; do not publish raw logs. Arrange owner
log retention separately. Sequence-1 immutable bundles still generate the old plists;
they need the existing Loki environment for log collection. Do not add fields to an
already enrolled sequence-1 plist: its retained bootstrap requires exact equality.
A later runtime update alone does not replace that bootstrap or its plists. New
logging enrollment needs a separately approved bootstrap migration/new baseline.

Python, Node and uv are external prerequisites, not bundled runtimes. Enrollment
binds canonical executable paths. A Homebrew Cellar path or uv-managed interpreter
must remain installed for bootstrap, current, previous and rollback generations.
Pin/retain the selected runtime versions through the owning host's normal process;
do not substitute a moving symlink or remove them during package-manager cleanup.
Changing these paths needs an owner-reviewed migration; editing enrollment metadata
invalidates its authority binding. A newer PATH does not repair a missing pinned
Python interpreter or Node shim target.

`status` is the latest update receipt, not a live supervisor probe: the initial
`enrolled/units_not_installed` receipt can remain until a scheduled check runs.
Use the passive readiness evidence above; do not force an update to change this label.
On older runners without admission controls, an idle snapshot alone is insufficient:
the owner must prevent new dispatch throughout activation or defer enrollment.
For activation recovery, wait for each removed label to disappear (bounded as above)
before bootstrapping its saved original plist, including when restoring after failure.

### Owner recovery for the macOS launchctl inspection failure

Ticket `503fbeac-7151-4480-a019-31554e767693`: macOS 27 rejects
`launchctl list -x <label>` with exit 113. Sequence 1 through 4 use that call,
so merely publishing a new bundle cannot update an affected installation: its
**current** worker performs the switch. A blocked pre-drain receipt does not
mean the staged generation is running. Do not edit a sealed release, current.json,
bootstrap.json, enrollment authority, pin or quarantine to work around this.

Fixed tooling checks the private on-disk plist and the loaded service's explicit
`launchctl print gui/<enrolled-uid>/<label>` binding. Print is diagnostic text,
not a stable API ([launchctl manual](https://man.freebsd.org/cgi/man.cgi?apropos=0&manpath=macOS+27.0&query=launchctl&sektion=1));
unknown, missing or duplicate fields fail closed. Paths, program, arguments and
working directory must match. Failure receipts include command/subcommand, exit
code and a bounded known stderr category; raw arguments, environment and stderr
are not logged because they can contain secrets.

This is an **explicit human-driven owner repair**, outside the affected runner.
Obtain approval for the concrete steps below. It retains normal installation
locking, enrollment/authority checks, trusted release discovery, anti-replay,
pin/quarantine checks, admission close/drain, startup verification and rollback.
`--now` requests a check outside the daily deadline; it does not permit cancelling
active work or bypassing a pin/quarantine. Do not broaden the installed grants.

1. Use the fixed Mac release and exact source/digests in the owner ticket. Prepare
   its verified bundle in a new private durable directory using the offline
   bootstrap steps above, substituting **all** release-specific hashes/URLs.
   Do not rerun prepare-enrollment against the existing root. Preserve this
   repair directory and its checksums for interrupted-switch recovery. Verify
   the account UID from enrollment; never assume 501. Confirm platform/runtime
   compatibility and unchanged owner config/identity before proceeding.
2. Back up the existing **updater** LaunchAgent plist and enrollment/settings.
   Locate it by label `ai.hivemake.update.<runner UUID>`, not a guessed path.
   Wait for any current updater invocation to finish; do not kill an active
   updater. Boot out that updater job only, preventing the old worker from
   attempting recovery. Leave the runner LaunchAgent loaded and serving.
   Retain a durable ROLLBACK.md with the verified tooling paths and commands.
3. From the verified fixed source directory with its offline venv active, run:

   ```bash
   python -B -E -m runner.updates.cli repair-launchd \
     --enrollment "$ENROLLMENT" --acknowledge-owner-recovery --now
   ```

   The owner sets ENROLLMENT to the existing canonical enrollment file found
   during inspection. This entry point intentionally does not delegate to the
   broken current worker. It applies through the normal engine. If busy, blocked,
   mismatched, or rolled back, stop and report its receipt; do not hand-switch.
   A lost session must resume using the **same fixed tooling**, without --now
   initially, to finish the durable transaction. If it restores the previous
   generation, inspect that receipt before any retry. `needs_attention` remains
   closed and requires owner investigation; do not delete the journal.
4. On confirmed activation, the command prints `recovery_unit`, a generated
   updater plist under the update root's units directory. It points to the
   verified newly active generation's ordinary `tick` entry point. Review and
   install that file at the same backed-up updater LaunchAgent location, then
   bootstrap that updater job in the enrolled GUI domain. This establishes a
   fixed retained recovery anchor for future interrupted updates. The runner's
   plist and bootstrap.json stay unchanged; no second runner restart is needed.
   Keep both original bootstrap and this recovery-anchor generation on disk.
5. Record passive startup/receipt evidence, unchanged UUID/agents/policies,
   actual heartbeat running_build and the updater's loaded arguments. A clean
   waiting timer tick is not a completed feed check. Preserve the existing
   backup and fixed repair tooling; only restore the old updater plist if the
   repair never switched and no active transaction remains, and record that
   the old launchctl defect remains. No synthetic tests or rollback exercise.

The fixed worker can restore the prior generation through the same engine if
activation fails. If recovery itself cannot complete, keep the updater disabled
and use the retained fixed tooling and owner's durable rollback procedure.
Never restart or abandon active work to finish this migration.
