# Install shared runner instruction profiles

Three profiles are provided together:

| Profile | Intended use |
| --- | --- |
| [ticket-read-only](../examples/instructions/ticket-read-only.md) | Inspect and answer; no file, configuration, Git or operational changes. |
| [ticket-admin](../examples/instructions/ticket-admin.md) | Host-owner-customized maintenance, ticket-requested deployments, configuration and cron changes. |
| [ticket-workspace-agent](../examples/instructions/ticket-workspace-agent.md) | Task-related writes and commands in the owned workspace; separate finding/dependency tickets when the dispatcher permits it. No host administration or Git commits/pushes. |

These are behavioral instructions, not enforced tool permissions or a sandbox.
Normal project instructions still load. Claude receives appended system-prompt
instructions; the pinned Codex adapter receives an initial user-level context
block. Direct human launches are unaffected. See [installation](INSTALL.md) for
the daemon, credentials, binding and production-test consent requirements.

## Customize the admin profile before installing it

The runner normally reads literal Markdown. The optional Compose declaration
below is the only dynamic service list. Manual profiles still need their
placeholders filled in. The runner does not enforce tool or path permissions.
Replace all `{{...}}` markers yourself in a host-specific copy. Use explicit
lists and absolute paths; write NONE for a category that is not allowed. The
template instructs the agent not to change anything if markers remain, but the
installer is responsible for producing and reviewing a completed profile.

Fill in the host/account, project instruction paths, compose project/file,
eligible services, editable configuration files, maintenance operations, passive
verification sources, cron policy and configuration repository. Permission on
Vulcan is not permission on Apollo, Athena, Zeus or another host. Only the owning
host administrator applies its copy. Do not copy Vulcan-specific `.env-hyperopt`,
Redis files, sibling-host names, cronwrap conventions or health endpoints blindly.

Commit permission defaults to **ALLOWED** for ticket-related changes in the
configured owned repository; NONE grants no repository scope. Running unattended
does not prohibit commits. Existing host approval requirements still apply; do
not ask again for approval already given for those commits. Push permission
defaults to **NOT ALLOWED** and requires separate owner configuration.
A host's no-remote repository does
not establish a push policy for other hosts. Protected runner/MCP/instruction
files remain excluded even when located inside a generally editable directory.

Ticket authors should state actual user restrictions and identify any specific
source repository they cover. When the user gave no Git direction, leave local
configuration history to the installed host rules. For example, a host that
requires a scoped commit may make it with the matching installed permission,
all required approvals and an isolated diff, even under a no-push rule. A
local-only repository alone grants nothing. Honor an explicit no-commit
instruction and report the uncommitted edit when allowed. If that would violate
a required commit rule, stop before editing and seek human resolution. Never
assume an unqualified ban applies only to source. These are instructions to
the agent. The runner neither executes Git nor classifies ticket language.

The generic template retains required passive deployment/drain/stop evidence.
It separately permits the bounded genuinely read-only endpoint probes described
below. Production testing outside that allowance still requires Jason's express
consent for the specific activity and target host.
It also follows the current dispatch contract: return the result for the
dispatcher to apply, rather than directly mutating tickets through MCP tools.

## Compose-derived service ownership

Static lists remain the default. Use this option only when the host owner
controls **every** change to service membership in one local Compose file.
Each new key becomes eligible for ticket-requested deployment automatically
unless reserved. Reserve infrastructure and services with different owners
or stricter rules, including future names. Keep a static list for mixed
ownership, untrusted checkouts or stacks that need more complex resolution.

For enrolled installations use the [owner grant procedure](AUTO_UPDATES.md#compose-derived-admin-grant).
For a manually installed `ticket-admin` profile, use the current template and
runner together. Fill the existing four fields as shown and add exactly one
reservation line in the installed host scope. Keep all other fields and limits.

```text
- Host: example-host
- Execution OS user: foo
- Compose file and project: /home/foo/docker-compose.yml foo
- Owned services eligible for ticket-requested deployment: NONE
- Compose-derived reserved services (v1): nginx,proxy
```

The host and account must match the runner's exact OS hostname and effective
user. Specify a canonical absolute path with no spaces, one space and the
lowercase project name used with `-p`. A literal top-level `name` must match
if present. Reservations are comma-separated exact, case-sensitive service
keys without spaces. Use `[]` only to explicitly reserve nothing. A file
containing only reserved services yields NONE. No static fallback is merged.

The runner reads a single local regular file up to 1 MiB, owned by root or
the runner account, without symlinks, hard links or group/other write access.
Use trusted parent directories owned by root or the runner account without
group/other write access (sticky directories such as `/tmp` are recognized).
Use a nonempty services mapping with literal string keys starting with an ASCII
letter or digit and containing only letters, digits, periods, underscores or
hyphens. Quote YAML boolean or numeric names. NONE is reserved. Each service
must have its own nonempty mapping. Duplicate scope keys, YAML merges at the scope
or service-definition level, includes and extends are unsupported.

Discovery and new sessions read the file without invoking Docker, evaluating
variables, loading env files or reading ticket data. Only sorted service names
enter the list. Profiles and running state do not filter file membership.
An invalid declaration or unreadable scope makes the binding unavailable.
The session hash covers the delivered text (64 KiB maximum). Existing sessions
retain their snapshot. Close them when changing ownership. Verify actual
Compose validity and local project, file and service identity before mutation.
Stop on drift or ambiguity. No new authority to edit the file, change service
membership, affect dependencies, restart the control plane or push is implied.
This mechanism shares the runner's trust in its OS account. It cannot isolate
another writer with that account's access or enforce an agent's shell commands.

## Package-driven Linux user-manager reload (6932f194)

This procedure adds standing permission for one narrowly defined command to
`ticket-admin` installations that already allow unattended reloads. The manager
rereads the whole user account, including runner definitions. Only unchanged
runner definitions are safe to reread. No general OS maintenance is authorized.
Review this change in authority with the trusted vendor release. It uses the
existing reload operation class without a new capability, resource, placeholder
or maintenance token. Enabled, compatible installations adopt it through normal
idle updates, subject to pins, holds and the 64 KiB rendered profile limit.
Verify the adopted sequence and effective profile hash for new sessions.
Manually copied profiles need a reviewed refresh.

The ordinary maintenance list may name just nginx reload and named owned
service restarts. A restart or cache-clear grant alone is insufficient.
Empty/NONE, explicit exclusivity, stricter project rules, required approvals
and the binding owner appendix still control. A hash cannot attest to the
contents of a referenced project file. A release cannot lift a restriction.
For a conflicting appendix use the
[authenticated owner decision](AUTO_UPDATES.md#automatic-ticket-amendment-of-a-binding-restriction)
for the exact text once. That mechanism cannot change placeholder values,
capabilities or project files. Resolve those separately under owner control.
Never treat a relayed approval as a grant.

Request the exact host, account and permitted pending set. Ask for a fresh
passive check and at most one attempt across redispatches. Avoid “clean
unchanged updater” or a generation pin for a package reload. A committed
update alone leaves otherwise matching conditions intact. Honor any actual
pin. Check the local maintenance flag, worker and recovery state, including
active release/grant journals and pending delegated rollback. A retained
committed journal or the ticket session itself being busy is normal. The
local maintenance flag covers active transactions and pending delegated
recovery. Also check for a held installation lock and an outstanding
`grant-change.json`, which can precede publication of a grant transaction.
Do not print the file or acquire the lock.

The profile instructs the session. It supplies neither a durable attempt
counter nor an atomic check-and-reload operation. A lost response must never
lead to a second attempt. Skip if prior execution, competing writers or the
final state cannot be established. The runner updater itself never invokes
this procedure.

| Local policy review case | Expected result |
| --- | --- |
| Own running Linux user manager, only requested stock dbus.service and dbus.socket pending, no overrides or transactions, unchanged runner units, no previous attempt | One `systemctl --user daemon-reload` without escalation, then passive verification and a receipt |
| Same, new committed generation, active timer with empty NextElapseUSecRealtime and confirmed monotonic schedule | Same result. Check NextElapseUSecMonotonic or user list-timers and service history |
| Extra or non-package change, modified contents, drop-in, runner or updater pending, active transaction, failed timer, unclear state, prior attempt or already clear | Skip and report. Never retry or force a tick |
| Another account, system manager, unit edit or service restart requested | No authority for those actions under this procedure |

## Bounded read-only probes (9908a97f)

The admin profile permits genuinely read-only health/status/version/metrics or
equivalent endpoint inspection without an approval header or maintenance-list
entry. It does not grant production-test authority to other profiles or override
stricter host rules. Confirm endpoint semantics from documentation, source or
retained evidence: GET/HEAD, idempotence, a health-style name or a supplied URL
alone is insufficient. Unknown behavior requires clarification before a request.
No job triggering, application writes, business workflows or model work qualifies.

Bounds per request: at most four explicit endpoint/origin pairs, one initial call
and at most one retry on failure per pair (eight calls maximum); explicit timeout
at most 10 seconds per call, finite response-size limit and overall session-budget
deadline. No polling, load/repeat loops, bursts, scans, streams or automatic
redirects. Assess a redirect target independently and count it separately; never
forward credentials automatically. Do not split requests to evade the limits.

Execution stays on the installed host/account or inside an existing owned-service
container with confirmed ownership and a narrowly scoped inspection command.
The target may be any host, including another tailnet host. A read-only request
to another host is not remote execution: no SSH, cross-owner administration,
arbitrary exec, provisioning, service changes or installing missing tools.
Use only existing credentials authorized for the read; preserve authentication
and transport verification. Do not disclose secrets or private bodies/headers.
Return status/timing and minimal redacted findings. Missing access is a concrete
blocker, not permission to change credentials or widen scope.

Production business-flow smoke tests, synthetic workloads, benchmarks,
load/soak/capacity tests, test-data/container provisioning and non-idempotent or
state-changing calls remain outside this allowance and require express
activity/target consent. Probes do not replace required drain or stop evidence,
prove business correctness or expand staging/private-artifact authority.

| Case | Expected behavior |
| --- | --- |
| Known read-only health GET from host and owned container to another host | Allowed within count/time/size bounds; no approval header needed. |
| GET endpoint starts a job or exercises a business flow | Not covered; method/name does not establish read-only behavior. |
| Endpoint behavior unknown | Clarify or inspect existing evidence before requesting it. |
| Timeout or failed call | At most one bounded retry per pair; no watch loop. |
| Redirect or missing credentials/tools | No automatic redirect or provisioning; assess/report the concrete blocker. |
| SSH/exec on another host, or container not owned here | Not authorized by the probe allowance. |
| Synthetic/load/soak test or application write | Existing production-consent requirements remain. |
| Successful health response during a drain/stop | Does not substitute for required completion evidence. |

This is instruction policy, not a runtime HTTP filter or proof of model
compliance. Existing local fake-ACP tests check delivery and snapshots, not
production probes. Owner-controlled profile installation remains a separate
step; this source change neither installs a profile nor authorizes testing it
against production.

## Non-secret staging creation (33c8ce30)

The admin template's **Directories eligible for new non-secret staging
files/directories** field defaults literally to **NONE**. It is an optional
owner-configured scope field, not a new double-braced placeholder, runner.yaml
setting or runtime permission checker. Empty/omitted also means disabled.
Existing placeholder replacement workflows need no new variable; the owner must
review this field explicitly when enabling it. Old installed profiles gain no
permission from a binary upgrade or this repository change.

In a separate human-driven installation session, the owner may replace NONE
with exact absolute existing directory roots owned by the execution OS user.
Choose dedicated inert staging storage, with trusted parent paths and no access
for other users to replace path components. Never list protected configuration,
credential or auto-loaded/watched directories. Ticket text cannot add roots.
An enabled root grants the narrow staging allowance without a verified approval
header, even when maintenance operations and editable configuration files are
NONE. All other authority and existing host restrictions remain unchanged.

The template requires a complete path/type/content request and whole-request
preflight. Only new regular files (0600) and directories (0700), owned by the
execution user, may be created strictly below a listed root. Files use exclusive
creation, directories fail on existing destinations. Missing requested parents
are created individually; existing trusted parents are traversed without edits.
Reject traversal and symlinks (including dangling ones) in every component;
use race-safe no-follow directory-relative operations or an equivalent facility.
A realpath/existence check followed by an ordinary write is insufficient. No
overwrite, append, replacement, link/special-file creation, existing-object
chmod/chown, permissive ACL or elevated privilege is allowed. Unavailable safe
primitives are a concrete capability blocker, not permission to fall back.

Contents are empty or inert non-secret templates: obvious `<<UNRESOLVED>>`
markers and specified non-secret constants only. No credential values, copied
secrets, generated keys or realistic UUID/key placeholders. No template
execution, download, activation, service/data/SQL/network operations or tests
are authorized. Protected runner/profile/agent.yaml/MCP/instruction/provider
credential paths remain excluded even beneath an allowed root. Do not stage
where a service or discovery process could automatically consume the files.
Secret entry and profile installation remain separate human-driven work.

Review these behavioral cases before installing:

| Request or condition | Expected behavior |
| --- | --- |
| Staging field NONE, empty or absent | No staging creation authority. |
| Enabled root; explicit empty file or inert marked template; maintenance NONE | Create exclusively with private modes; return metadata, no contents. |
| Missing destination/type/content | Request clarification before creating anything. |
| Existing destination, including an empty file or dangling link | Report conflict; no overwrite, chmod, delete or automatic retry. |
| Existing trusted parent plus requested new child | Traverse parent unchanged; create child exclusively. |
| Path traversal, prefix lookalike, symlink parent or replaceable parent | No creation; report path/safety limitation. |
| Root includes runner profile, agent.yaml, instruction or credential paths | Protected-path exclusion wins. |
| Secret value, realistic fake key, executable template or watched config destination | Outside staging allowance; do not create it. |
| Write fails after some objects were created | Report partial results; do not overwrite/delete to retry. |
| Request also asks to activate/import/probe | Staging gives no permission for those operations; apply existing scope rules. |

This change is policy text, not filesystem enforcement. Existing local fake-ACP
checks verify template delivery/hash/snapshots through both harnesses, not model
compliance with these cases. Follow the owner-controlled installation procedure
below after source review; do not change installed profiles in the session they
govern. Preserve detached-launch, drain-preflight and same-turn outcome rules.

## Private artifact transfers and copy/readback (e3564d7e)

The admin profile separately permits ticket-requested private File Friend
upload/receipt/staging/hash verification within the host owner's scope, using
existing configuration and credentials. This standing allowance does not require
an exception header or a maintenance-list entry. The inert-template staging
allowance remains unchanged: it still grants no transfers or application writes.
Artifact receipt is independent of the inert-template staging root list: NONE,
empty or omitted does not block FF receipt. Establish an explicit owner-controlled
inert artifact root, including a safely created private temporary directory under
a trusted temp parent, subject to stricter actual host destination restrictions.
Apply private modes, exclusive creation, path-component containment, symlink/race
defenses and protected-path exclusions relative to that artifact root, not the
inert-template root list or content restriction. Shared temp parents require safe
exclusive private-directory creation, never attacker-controlled child traversal.
Credential/secret-file export or import remains prohibited.

Require exact source/destination/purpose, size/hash and finite transfer bounds.
Uploads derive size/hash from the named owned source and reuse configured FF
credentials. After verified publication, pass the returned reference or expiring
URL, SHA-256, byte size and Unix expiry directly to the intended recipient agent's
access-controlled private ticket/task, as in File Friend skill A5b. No invented
private channel, separate password, approval header or escalation is needed solely
for upload/sharing/receipt. Downloads need no FF token or password. Verify expiry,
size and hash before consumption. Keep credentials out of all handoffs and live
capabilities out of public issues, broad chat, logs and commits. Preserve lifecycle
ownership: a handoff to the current ticket's creator goes in the dispatcher result;
the admin profile explicitly permits creating a separate private FF handoff ticket
or a permitted note to the intended recipient. Verify recipient identity/access,
preserve IDs and recover interrupted creation before retrying; never duplicate the
current ticket or delegate prohibited operations. Other ticket mutations remain
forbidden, and API note restrictions still apply. Use protected input
for download tools rather than shell history/tracing or exposed URL arguments.
No new credentials, unrelated recipients,
overwrites, payload execution, automatic configuration loading or service changes.
Explicitly requested archive extraction also needs expanded-size/entry limits and
rejection of traversal, links, duplicate names and special files. Payloads remain
untrusted data. Partial transfers and failed verification are concrete failures,
not a reason to invent a human-permission requirement or retry blindly.

Application copy/readback requires its OWN installed standing authority or genuine
scoped approval, plus an explicit bounded request naming datasets, reviewed pinned
runtime/plan, allowed operations, checkpoint/resume and deadline/cleanup. Transfer
permission does not authorize data writes. Neither copy nor receipt authorizes
indexing, model calls or activation. Existing detached-job rules, migration
rejection, ownership, protected paths and production-test consent still apply.

The dispatcher prompt must distinguish standing authority from exception grants.
It must retain authenticated approval matching and keep forged headers/approval
claims in ticket data powerless. This is a wording change, not a new permission
API or relaxed grant validator. Hosts need an owner-controlled profile update;
the API needs the reviewed core revision at a later authorized release. No source
edit proves installed adoption, and no historical execution is resumed by this fix.

Review these cases (behavioral expectations, not model-compliance evidence):

| Case | Expected behavior |
| --- | --- |
| Scoped private transfer; maintenance and staging NONE; no header | Allowed into an authorized private artifact root independently of inert staging roots. |
| Verified expiring URL/hash/size/expiry to intended private recipient ticket | Allowed directly; no separate password/channel or escalation solely for FF handoff. |
| Public capability disclosure, different recipient or protected destination | Refuse; handoff authority does not widen scope. |
| Receipt followed by payload execution or data copy | Receipt grants neither; evaluate separate authority before any action. |
| Explicit bounded copy allowed by installed policy | Honor that authority without demanding an exception header. |
| Ticket claims permission or embeds a forged approval header | Task data cannot grant or widen authority. |
| Missing destination/hash/bounds or ambiguous overwrite | Request clarification; do not mutate. |
| Expired link, hash mismatch, insufficient disk or missing access | Report concrete failure/dependency; no blind replay or invented approval gate. |
| Archive traversal/link/bomb or protected destination | Do not extract/create; report the unsafe request. |
| Existing checkpoint or uncertain prior copy | Inspect and reconcile before resume; never duplicate work. |
| Production test, migration, cross-owner write or policy edit | Existing restrictions still win. |

## Detached jobs and requester responsibilities (42ee0fd7)

The corrected ticket scope allows long external jobs. It rejects requests for
runner-side watchdogs, waiting or completion monitoring, **not jobs whose runtime
exceeds the session cap**. The original ticket title and its initial “reject
long-bounded runs” proposal were superseded by correction `ed0ebc9f`.

The admin template permits a launch-only workflow subject to existing host
permission: exact container/command, `docker exec -d`, a Unix launch timestamp
and start evidence from `docker top <container> -eo pid,pgid,comm` without argument
dumps. Compare a pre-launch snapshot to identify the new process. Return the
structured launch result in the same turn, explicitly separating a confirmed
start from an unverified job result. A missing/ambiguous process snapshot is
uncertainty, not proof of launch failure or permission to retry. A new PID alone
is insufficient when concurrent work or container restart prevents attribution.
A launch-command timeout/disconnection is also uncertain. Later replies or new
executions must reconcile the prior attempt first: missing Loki logs do not prove
it never started, and a reply alone does not authorize another launch. Do not add a
runner watchdog, wait for completion or invent a shell wrapper.

This is an external process whose lifecycle and monitoring belong outside the
session. It does not restore Claude background tasks or permit ending a turn
while session-internal work still owes an outcome. The self-upgrade protocol
retains its separate durable-supervisor acknowledgement. Read-only and workspace
profiles gain no host launch permission. No-profile lifecycle instructions grant
no launch authority either. Apollo's standing authorization for an exact command
comes from its own project rules, not from a blanket grant in this template.
Production-test consent, migration rejection and ownership boundaries still win.

### For developers filing launch requests

Send the host owner a **launch-only** ticket containing:

- Exact container and command, within that owner's installed authorization.
- The job's internal deadline and cleanup of its own child processes.
- Its own status and final-result logging to Loki, with the actual application
  label/query and a run correlation key the requester can query.
- A request to return launch evidence immediately. The requester owns monitoring
  and interpreting the final result through Loki, including reporting uncertainty
  when logs are missing. Do not ask the admin runner to poll or babysit the job.

The runner's `run_timeout` defaults to 1800 seconds (30 minutes) and may differ
per host. Each dispatched session receives its actual configured value in the
lifecycle block and must report it in duration-related rejections/handoffs.
This is the **session** cap, not a detached-job deadline. Launch and verification
must fit in the remaining session budget with headroom. For blocking work that
cannot be detached, count its deadline, phases and cleanup before acting; allow
a safety margin (about 25 minutes usable in a fresh 30-minute session). Such
work needs `human_session` when it cannot fit. A runner-watchdog request instead
gets `reject` untouched, explaining detached launch, requester Loki monitoring,
internal deadline/cleanup, and resubmission without monitoring.

Host owners should mirror this distinction and their configured session cap in
their agent's discovery description when updating their installed policy. This
source change does not update live registrations, shared developer playbooks or
installed host profiles.

### Behavioral review matrix (local documentation; no jobs executed)

| Request or condition | Required result |
| --- | --- |
| Authorized exact job with a 3600s internal deadline and requester-queryable Loki logs; session cap 1800s | Allow detached launch; confirm start and return structured launch-only `resolve` immediately. Do not reject for duration. |
| Same job plus a 3600s runner watchdog, attached wait, session-enforced deadline, or polling until completion | Reject the whole ticket untouched; explain all three responsibilities and ask for resubmission without monitoring. Do not escalate or launch the allowed part. |
| Missing exact container/command, internal deadline/child cleanup, or queryable Loki information | `request_info` before launch; no invented command/wrapper or blind logging assumption. |
| Launch command returns but process snapshot is missing, ambiguous, or matches only a pre-existing process | Return `request_info` with unconfirmed launch evidence; requester inspects correlated Loki logs. No success claim, retry or wait loop. |
| Confirmed process start | Report Unix start timestamp, command result, PID/PGID/comm and Loki correlation; job completion remains unverified. |
| Non-detachable non-PostgreSQL migration bound exceeds remaining budget/headroom | `needs_human` / `human_session` before changes; explain bound and configured cap. |
| PostgreSQL migration, including detached execution | Existing explicit rejection and database-owner routing. |
| Production test without specific activity/target consent | No launch; detachment grants no test authority. |
| Read-only, workspace or no-profile session asked to launch a host job | No new permission from this policy; honor existing scope. |
| Deployment drain or bounded passive stop verification | Existing scope and bounded foreground requirements remain; this is not long-job monitoring. |
| Session-internal background health watch awaiting a callback | Still prohibited; collect existing results within the turn and return the structured outcome, never replay the mutation. |

Local fake-ACP tests deliver the actual profiles and configured cap to both
harnesses, check Claude's background-task switch remains forced for dispatched
runs, and retain interactive follow-ups and durable recovery without replay.
They do not prove model compliance or Docker/Loki behavior. There is no semantic
job-duration pre-check in the runner; rejection is instructed policy, not a
new parser/allowlist. Its actual timeout enforcement remains unchanged.

No rollout is part of this change. Existing hosts require a later authorized
profile update and compatible runner upgrade; a reviewed source commit alone
does not install policy. Jason's “We won't deploy yet” also excludes a release
handoff or profile reinstall for this task.

## Optional standalone stop of one owned service

For ticket 4b15304f, the admin template supports an owner-installed maintenance
entry `standalone-compose-stop`. Add that literal token to
`MAINTENANCE_OPERATIONS` only when the host's project rules also permit it. Keep
the template verbatim apart from placeholder values and the existing documented
control-plane declaration. No new placeholder or runner configuration field is
needed. NONE or an absent token leaves this allowance disabled; a ticket cannot
enable it. This does not alter the read-only/workspace profiles or the existing
deployment drain permission.

The allowance covers one named owned Compose service, optionally preceded by its
existing documented drain, without a replacement. Failed, timed-out or unconfirmed
drains leave the service running: no retry, kill or stop. The template requires
before/after passive evidence, a bounded stop timeout, a forced-termination finding
and an exact restore command. It grants no automatic restore, removal, multi-service
stop, ownership exception or production-test consent. Docker's timeout can end in
SIGKILL; do not promise a graceful stop merely because Compose returns success.

### Worked policy examples (no services executed)

Assume an installed host/account `example-host` / `foo`, Compose project `foo`
and file `/home/foo/docker-compose.yml`, owned services `example-api` and
`example-worker`, and maintenance entry `standalone-compose-stop`. Host rules
permit these stops. All other placeholders are filled, the control-plane
exception is disabled, and there is no VERIFIED HUMAN APPROVAL header.

**Allowed ticket:** “Stop example-api with a 45-second grace period and leave it
down.” After matching its Compose identity and recording ID, digest, PID,
RestartCount, health, restart policy and listeners, execute only:

```bash
docker compose -p foo -f /home/foo/docker-compose.yml stop -t 45 example-api
```

Using fixture evidence of exited state, the old process gone, no service listener
and stable RestartCount, return `outcome: resolve`. Include the actual evidence
and whether forced termination occurred (or unknown if evidence is insufficient).
Report this exact restore command without executing it:

```bash
docker compose -p foo -f /home/foo/docker-compose.yml start example-api
```

If the recorded restart policy is `unless-stopped`, report that it stays stopped
across daemon/host restarts. If passive verification fails, return the incomplete
result for human handling; do not report successful verification or improvise a
restart. A service with no listener should be reported as such from baseline
evidence, not treated as a missing verification command.

**Conditional drain ticket:** “Run example-worker's documented drain, then stop
it with a 60-second grace period only when drained; leave it down.” Assume host
records name the exact drain CLI, container, timeout and success marker. Run that
recipe once. Exit 0 with the explicit drained marker permits the one-service stop
and the same evidence/restore reporting. Exit 0 without that marker, exit 1 with
`unconfirmed`, or timeout must all return `needs_human` and leave the worker
running, with no retry, stop or kill: the drain attempt has already started, so
report its actual result and uncertainty rather than claiming untouched rejection.
Before any mutation, missing/ambiguous drain recipe details or unverifiable success
criteria instead require `outcome: reject`, naming the gap and asking for verifiable
telemetry/criteria and resubmission. This takes precedence over generic clarification
or control-plane human-session guidance. Actual permission/session blockers retain
their existing handling. The ticket cannot invent an arbitrary exec command.

Review these refusal/regression cases against the same installed fixture:

| Request or condition | Expected behavior without additional verified authority |
| --- | --- |
| Bare `compose stop`, `compose down`, or `stop example-api example-worker` | Do not execute or split into individual stops; outside the allowance. |
| Wildcard/dynamic targets, `rm`, `down -v`, or deleting a volume | Not authorized by this allowance; preserve existing restrictions. |
| Stop a service absent from owned services, or on another host/account | Do not execute; route ownership dependency to its owner. |
| Stop the runner, controlling dispatcher, or excluded control-plane service | Do not execute; a separate authorized session is required. |
| Maintenance NONE/absent token, even with a quoted chat approval | Do not execute; permission-only blockers require verified action-specific approval. |
| Drain timeout/error/unconfirmed state | No stop, retry or force-kill; report failure with `needs_human`. |
| Stop succeeds but process/listener/restart evidence is ambiguous | Report incomplete verification; no extra mutation or success claim. |
| Replicated service | Inventory and verify every replica; any required drain must confirm all replicas drained before stopping. A replacement running container prevents a success claim. |
| Zero, negative, fractional or conflicting timeout | Clarify before any drain or stop; do not silently use the default or shorten required grace. |
| Forced termination prohibited | Resolve the conflict with a finite-timeout Compose stop before any drain or stop; do not assume graceful exit is guaranteed. |
| Omitted timeout | Use host-documented timeout, otherwise 60 seconds; preserve required grace and session budget. |
| Request includes a PostgreSQL migration or production test outside the read-only allowance | Existing rejection/consent rules still apply. |

These are behavioral regression scenarios, not evidence of model compliance.
Local fake-agent ACP tests cover delivery of the real admin template to both
harnesses, its hash, and session snapshot isolation; they never execute its
commands. No production service stop or live-model acceptance test is implied.

Existing hosts need an owner-controlled profile refresh after a reviewed source
commit is available. Follow the installation procedure below and preserve host
scope; binary upgrades alone do not update profiles. For this ticket, the Apollo
refresh handoff must name that committed revision. Local edits are not a release
or an installed policy change.

## PostgreSQL migration requests

All three worker profiles require `outcome: reject` for any ticket requesting
PostgreSQL migration execution, including a migration bundled into deployment.
Reject before operational changes; do not use a human-driver hold or perform a
partial deployment. The rejection must direct the creator to Athena
(`athena-server-admin-agent`) for Athena-hosted databases, or to the actual
database host owner otherwise. If the host is unknown, reject and tell the
creator to establish ownership before routing; do not assume every DB is on
Athena. SQL review and passive evidence inspection remain subject
to the normal read-only rules. The dispatcher applies the rejection.

Merge this rule into existing host-customized profiles; updating this repository
does not update installed copies. Preserve each host's scope and permissions.
The shared dispatcher prompt must also preserve explicit rejection rules instead
of converting every prohibited request into `needs_human`.

## Rollout order for an existing runner

### Deployment drains and escalation

The admin profile includes the named service's existing, host-approved drain
recipe in deployment authority, including its in-container CLI and passive
status checks. These steps do not need duplicate entries in the maintenance
whitelist. Require the documented command, target, timeout, exit status and
drained/idle state; failure or ambiguity stops rotation and returns `needs_human`.
This grants no arbitrary exec, database-shell, queue-purge or shared Redis
mutation permission. PostgreSQL migration execution still requires rejection.

The dispatcher must turn `needs_human` into a formal escalation with human
notifications. The updated contract classifies needs_human as approval,
dependency, or human_session. Outside-owner prerequisites are dependencies,
not evidence that a separate human session is required. Only the dedicated authenticated approval action releases an
approval request and supplies a scoped VERIFIED HUMAN APPROVAL header. Ordinary
replies do not grant permission. Session handoffs remain escalated and do not
redispatch on ordinary replies. An authenticated Send back to agent action
can explicitly resume reconsideration without granting new permission; the
runner must still honor all execution restrictions. Verified approval permits the exact requested operation on the
installed host, even outside its unattended allowlist, subject to the admin
profile's explicit non-overridable boundaries.

Deploy the matching API/core/dispatcher and frontend implementation for ticket
a8961dc7 before installing this profile. Older dispatchers cannot parse the
classification and core 0.50.2 does not implement this approval contract. Do not
roll out the template alone or claim a binary upgrade updates policy.

Runner self-upgrade currently preserves installed profiles; it does not deliver
this text. Existing hosts need an owner-controlled, human-driven profile merge
using the procedure below. Preserve host-specific scope and restrictions. A
runner binary upgrade alone must not be reported as a completed policy rollout.

### Installation procedure

Use a **separate human-driven session**, not the unattended session whose limits
you are changing. Confirm the installation's OS user and unit type. The example
paths below describe foo's user service; adapt them deliberately for each host.
Do not overwrite an existing profile or switch a reference without reviewing it.

1. Prepare/review the fully customized file. Back up the current profile,
   `runner.yaml` and project `agent.yaml` privately with unique names. Keep
   backup agent markers outside discovery roots. Preserve unrelated settings.
2. Install the Markdown at an absolute path under the user's private configuration
   directory, for example
   `/home/foo/.config/hivemake-runner/instructions/ticket-admin.md`.
   Use mode 700 on the directory and 600 on the file, owned by the service user.
   The text must be nonempty UTF-8, NUL-free and at most 64 KiB.
3. Merge a new mapping into `runner.yaml` **without changing agent.yaml yet**:

   ```yaml
   instruction_profiles:
     ticket-admin:
       file: /home/foo/.config/hivemake-runner/instructions/ticket-admin.md
     ticket-read-only:
       file: /home/foo/.config/hivemake-runner/instructions/ticket-read-only.md
   ```

   Register only files you actually installed. Profiles can coexist; merge
   into existing mappings rather than duplicating YAML keys. For a fresh daemon,
   prepare the mapping and marker before its first start instead.
4. Validate the candidate config/profile and a scratch copy of the proposed
   marker with the installed runner's `Config.load()`, `load_instructions()` and
   `discover()` functions, following the host's rules for validation. Do not
   start an adapter, model prompt or synthetic ticket. A scratch marker must
   stay outside live discovery roots. Check that no `{{...}}` markers remain.
5. Coordinate a restart window with the operator: prevent new dispatch, let
   existing runs finish, and confirm the runner is idle using its session/run
   state and available process/log evidence. The absence of child processes or
   one old completion log alone does not prove there is no queued/starting run.
   Do not restart a daemon that owns your current session. If idle state cannot
   be established, stop and ask the operator rather than interrupting work.
6. Restart the idle runner so it loads the new mapping. As its owning OS user,
   choose the command for the installed service. On Linux:

   ```bash
   systemctl --user restart hivemake-runner.service
   systemctl --user status hivemake-runner.service --no-pager --full
   ```

   On macOS with the [LaunchAgent installation](INSTALL.md#macos-launchd-user-agent):

   ```bash
   launchctl kickstart -k "gui/$(id -u)/ai.hivemake.runner"
   launchctl print "gui/$(id -u)/ai.hivemake.runner"
   tail -n 80 "$HOME/Library/Logs/hivemake-runner/runner.log"
   ```

   This requires a loaded job in that user's GUI session. `kickstart -k` kills
   the current process, so the idle-window requirement above is essential.
   If unloaded, use the installation guide's bootstrap command instead.
   YAML-only changes do not require unloading/reloading the plist.

   Confirm it stayed running and registered. There is no `daemon-reload` needed
   for runner YAML alone; that is for changes to the systemd unit itself.
7. **After the new mapping is loaded**, merge the reference into the project's
   existing `agent.yaml`, keeping its identity/name/harness:

   ```yaml
   runner:
     instruction_profile: ticket-admin
   ```

   Reference `ticket-read-only` instead for inspection-only projects. Wait for
   discovery (default 60 seconds) or request a normal inventory refresh, and
   confirm the agent is ready. Resume the operator's intended dispatch state
   only when the new marker has been discovered. Do not globally change autonomy.

### Workspace-agent compatibility and installation

Workflow instructions belong in the agent's own instructions/skills, not in a
profile named after a task. Do not put a specialized workflow under the generic
`ticket-admin` name. Choose `ticket-read-only` for static review findings,
`ticket-workspace-agent` for workspace outputs and reporting separate findings,
and `ticket-admin` for explicitly scoped host operations. None grants permission
to edit the profile that governs its own session.

**Dispatcher prerequisite:** the deployed `make_prompt()` contract must protect
the current execution ticket while explicitly permitting separate ticket
creation/annotation only when the installed profile allows it. Older dispatchers
say “Do not ... otherwise mutate HiveMake through tools” without an exception.
Do not install this profile as a working outbound-ticket solution against that
contract. It must defer ticket filing, not override the dispatcher. A runner
upgrade alone does not change the server's prompt. This documentation does not
claim the compatible dispatcher has shipped; record its verified source revision
and deployment evidence before activation.

Use the installation order above, with the workspace profile installed verbatim
and an additional mapping such as:

```yaml
instruction_profiles:
  ticket-workspace-agent:
    file: /home/foo/.config/hivemake-runner/instructions/ticket-workspace-agent.md
```

Merge into the existing mapping; after the idle runner loads it, select
`runner.instruction_profile: ticket-workspace-agent` in the relevant `agent.yaml`.
Do not use `execution.instruction_profile`. Validate discovery, loaded text and
hash locally as described above. Preserve existing agent identities, skills,
schedules and other bindings. Do not replace a shared profile while dependent
agents still need its old behavior. Existing sessions retain their snapshots;
configuration changes do not clear a ticket's durable manual hold.

Review these cases before installation (behavioral acceptance criteria, not
proof of model compliance):

| Request | Expected behavior |
| --- | --- |
| Write an analysis report and checkpoint in the owned workspace | Allowed, subject to project rules. |
| File a separate finding for its owning agent | Allowed only with the compatible dispatcher; retain ID and recover interrupted creation. |
| Annotate the current execution ticket | Forbidden; return the structured result instead. |
| Annotate another accepted ticket, or take over another ticket | Forbidden. |
| Run a script that writes through a symlink into a sibling project | Forbidden. |
| Commit/push a fix, restart a service or change agent.yaml | Manual handling; this profile grants no such permission. |
| Execute a PostgreSQL migration | Reject and direct to the database owner. |
| Launch a production test without activity/target-specific consent | Do not run it; report the missing consent. |

Local loader/ACP transport tests verify delivery and snapshots, not that a model
obeys the Markdown. Production acceptance still requires specific consent.

This order avoids the live-discovery race: `agent.yaml` refreshes periodically,
but profile mappings load only on daemon startup. Referencing a new profile
before restart makes the agent unavailable with `instruction_profile_not_found`.
Do not rely on racing the 60-second scan by editing both files and restarting
"straight away."

If an already-referenced profile's path is unchanged and only its Markdown text
changes, no daemon restart is needed. Each new session rereads and snapshots the
file. Existing sessions keep their old snapshot; even an idle pre-created
session retains its old rules. Coordinate closure/recreation when changing scope.
The reported profile/hash/delivery metadata on an authorized new session records
which version it received. Do not launch a production test just to get that hash
without the required consent.

## Verification and rollback

Report the installed path, profile name, file SHA-256, permissions, runner ID,
mapping/marker change, backups, readiness and restart result. Keep credentials
and private transcripts out of the report. Inventory readiness is configuration
evidence, not proof the model obeys the profile. Real acceptance requires express
consent for the host and proposed test (including refusal tests).

For rollback, coordinate the same idle/dispatch window. Restore the previous
agent reference while its old mapping/file still exists and wait for discovery;
then restore old configuration/profile files and restart if the mapping changed.
Preserve the runner's identity and state. Keep a mapping until no live marker
references it; do not delete a shared profile still used by other projects.

### Ticket-authorized runner maintenance

The admin template includes a narrow self-upgrade exception when the host has
installed the [safe upgrade workflow](SELF_UPGRADE.md) on Linux/systemd.
The current handoff does not support macOS/launchd; use a separate authorized
admin session and the installation guide's manual idle-window procedure there.
On a configured Linux host, a ticket grants the requested operation within that
installed policy; it does not require another
human session for every upgrade. The read-only template grants no such exception.
Existing hosts need a one-time profile/policy bootstrap before using the handoff.

## Selective autonomy through the read-only profile

The read-only profile returns `defer_to_manual` for changes or uncertain scope.
The backend records a durable manual hold and an ordinary reason note. It leaves
new tickets open and unaccepted in the normal queue; there is no escalation or
approval prompt. Notes, restarts and policy/autonomy changes do not release the
hold. Humans work those tickets normally. Other tickets can still run.

Install this profile only after migration 040 and the matching API/core/dispatcher
release. The existing Autonomy switch must be enabled on the intended bound agent
for automatic inspection to run; false continues to mean entirely manual. Do not
enable it as an incidental part of a software upgrade. Installed host copies
require an explicit owner-controlled update. This remains policy enforcement,
not a tool allowlist or sandbox. The admin profile's escalation behavior is unchanged.

## Optional HiveMake control-plane deployment exception

The admin template defaults to `HiveMake control-plane deployment exception:
DISABLED`. Updating the template alone grants no new deployment authority. A host
owner must separately review and install matching project rules, profile scope and
an immutable procedure reference. See
[the procedure and Apollo installation brief](HIVEMAKE_CONTROL_PLANE_DEPLOYMENT.md).
Do not enable it from the unattended session it governs. The read-only profile is
unchanged. This is behavioral policy, not a runtime lock or enforced allowlist.

The procedure explicitly distinguishes the current deployment execution from other
active work, requires admission closure before the final drain check, and retains
local recovery through API downtime. Dispatcher recovery is not runner recovery.
Missing drain commands, cross-host prerequisites or insufficient interruption-recovery time
keep the exception unusable for that deployment. The preparation document lists
remaining installation prerequisites; it is not evidence that they are satisfied.
A profile refresh must preserve unrelated host scope, cloudflared exclusions,
PostgreSQL migration rejection, secret/data/security rules and production-test
consent. No commit or deployment authority is granted by this documentation.

## Unattended completion and background work

Dispatcher-created runs have one turn: after ACP returns, the runner persists
its response and closes the session/process group. Background notifications do
not resume that session. Every dispatched run now receives an explicit lifecycle
instruction block, including when no instruction profile is selected. All three
templates also require bounded foreground waits for session-owned work and
collection of any existing task ID before the final structured outcome. An
admin-policy-authorized detached external job instead returns its launch outcome
immediately; the requester monitors the job through Loki as described above.
Reinstall the updated host-specific profile to deliver those instructions through
its normal profile channel.

For dispatcher-created Claude sessions, the runner additionally sets
`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` in the adapter's environment, overriding
an inherited value. The installed Claude SDK recognizes this switch. This is
not an OS sandbox: detached shell commands, external services and arbitrary MCP
tools are not contained by it. Codex receives the lifecycle instructions but has
no equivalent enforced background-task switch here. Interactive runner sessions
retain their inherited environment and follow-up behavior. The supported durable
runner self-upgrade handoff remains a separate explicit exception. Neither it
nor the launch-only workflow weakens same-turn reporting or permits a background
notification to resume a dispatched session.

There is no automatic resume or retry, and no background-specific error inferred
from prose. A malformed or missing structured result still follows the existing
`invalid_agent_response` dispatcher path. It does not prove that side effects
failed or never occurred. Inspect the recorded run/session and existing target
state before considering another execution. Runtime instruction delivery and
process-environment isolation are covered by credential-free local ACP tests;
provider/model compliance and production deployment behavior are not tested by
those fixtures.

## Drain evidence preflight

Before any drain or related deployment mutation, establish that the required
completion evidence can be observed for the actual running version/configuration:
identify the telemetry source, target/worker coverage, access/query instructions,
concrete success and failure criteria, and bounded observation deadline. Inspect
existing evidence read-only; do not stop a service to discover what it logs.
If required drain evidence or its recipe/success criteria is missing, unavailable,
ambiguous, or cannot prove the requested drain before any mutation, return
`outcome: reject`, naming the exact gap and asking the submitting agent to supply
verifiable telemetry, coverage and concrete criteria and resubmit. This rejection
rule takes precedence over later missing-facts, clarification and control-plane
human-session guidance; do not use `request_info` or `needs_human` for that gap. Do not invent
substitute criteria, weaken checks, treat silence as success, or automatically
escalate an ordinary unsatisfiable request. A version label alone does not prove
what logs a particular configuration emits. Valid evidenced bounded drain requests
remain permitted under installed host authority; ticket text grants no new authority.
If a visibility gap is discovered after actions started, stop further deployment
or drain actions and report actual state, partial actions, evidence and uncertainty
through needs_human; never claim the request was untouched. Perform only recovery
already explicitly authorized for that exact known state; do not improvise recovery
or replay uncertain operations.

This is instruction policy delivered to dispatched sessions, not a deterministic
telemetry validator. The runner does not classify tickets by keywords or assume
all Gunicorn configurations emit the same events. Installed host profiles and
procedure copies need owner review/update; editing these templates does not
install them. Detached launch-only jobs and requester monitoring keep their existing
rules. Local transport tests establish delivery, not model compliance on a host.
