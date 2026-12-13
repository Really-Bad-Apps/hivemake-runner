# Host-enabled HiveMake deployment from its own runner session

Review draft, updated 2026-12-13 UTC. Local validation authorized by Jason. This draft
does not itself authorize installation, commit/push or production tests.
The generic profile remains DISABLED. This document is a procedure contract and
Apollo installation brief. It requires the runner's local reservation endpoint.
Contributions requested by Jason Byteforge (@jmazzahacks).

## Scope and activation

Only Apollo, OS account `foo`, compose project `foo`, file
`/home/foo/docker-compose.yml`, runner agent `apollo-admin`, runner ID
`441466d4-4b6d-4859-98ce-ab0c03cdc37e`. Eligible service universe:

- `hivemake-server`
- `hivemake-recall`
- `hivemake-dispatcher`
- `knowledge-worker`
- `knowledge-beat`
- `hivemake-schedules-worker`

This does not authorize all six on every ticket. A deployment must explicitly name
its target subset AND any of these services temporarily stopped for coordination.
A server rotation requiring dispatcher stop must name dispatcher as a coordination
service even if its image stays unchanged. Beat and schedules-worker must use the
same release; a change to either requires both in the approved subset. If the old
host sequence requires another service, obtain an amended scope before starting.
No bare compose up/stop/down, wildcard service selection, dependencies, extra
replicas, volume removal, database changes or daemon restart. `cloudflared` and
all unrelated services remain outside this exception. Other host restrictions
remain in force; this does not confer permission to commit.

The host owner must install matching project/profile declarations and a private,
reviewed procedure with exact commands before enabling. The unattended worker
cannot install or enable its own exception. A declaration in ticket text, a human
approval header, or a template upgrade is insufficient. No `runner.yaml` flag is
introduced: this is instruction policy, not a programmatic security mechanism.

## Why the current run is different

Dispatcher SIGTERM sets its stop event; after its current tick it closes its DB
connection. It does not stop the runner. Submission intent is durable; replacement
dispatchers recover the same UUID and fetch its result. The runner persists results
locally in SQLite independently of HiveMake API availability. However, runner
shutdown cancels active tasks, and startup marks unfinished ordinary runs
interrupted. Neither component repairs containers after a failed deployment.

The runner reserves local admission for this deployment until the dispatched
worker finishes cleanup. Keep Apollo's `max_sessions: 1` as well. The dispatcher
serves other runners and can create pending rows. Keep `run_timeout: 1800`, runner
identity, credentials, bindings, autonomy and daemon unchanged. Do not misuse
runner self-upgrade or create a detached shell/systemd job for this operation.

## Mandatory preflight (before service changes; shutdown gates follow below)

0. Apply the drain evidence preflight below before any service change, including
   coordination-service stops.
1. Read current ticket/corrections through the normal read path and inspect Loki
   first. Reject a migration-execution ticket in full. Confirm exact scope, installed
   exception, host/account/compose identity and procedure revision. Verify deployed
   dispatcher/runner versions implement the recovery behavior below; local source
   evidence alone does not establish the deployed version's behavior.
2. Reserve local admission using the execution identity procedure below.
   Capture a private plan keyed by ticket UUID and execution UUID: runner ID,
   agent binding, current session ID, start time (Unix seconds), immutable target
   digest, each affected service's actual prior image ID/digest, image/config
   compatibility, container IDs, health/restarts and source image fields. Preserve
   unrelated uncommitted compose changes. Store no credentials in the report.
3. Match the runner's proof to the exact ticket, runner, agent binding and
   local active session. Compare with the server's execution record. Never
   select a row by count, environment, prompt or ticket note. Unknown identity
   means stop before service changes.
4. Check all other active runner executions (`pending`, `submitting`, `running`)
   across the dispatcher, using a complete read, not a truncated list. Wait only
   while the dispatcher is still available to finish them. Bound this wait by the
   budget below. The allowable active set at rotation is exactly ONE record:
   current execution, state `running`, matching ticket/runner/agent/local session.
   An extra pending row, submitting current row, or ambiguous run blocks rotation.
5. Fetch target images and verify expected published digest before the outage.
   Verify target compatibility with the existing durable execution state.
   Changes must require no schema migration, secret/security or topology change.
   Back up compose privately with a unique name; stage edits without activating.
   Validate only via secret-safe output (for example compose `config -q`).
6. Preload exact local stop/start/recovery commands and passive verification sources
   so API/MCP/recall availability is not required during rotation. Include each
   timeout and its failure branch. Require a foreground, bounded recovery recipe;
   a promise to ask MCP for help after taking the API down is not recovery.
7. Establish the executable admission-closure and drain recipe for each affected pool as below.
   All coordination actions must already be installed and within ticket scope.
   Missing commands or authority means no deployment, not an improvised recipe.
8. Set an absolute finish deadline no later than 1500 seconds after the current
   run began, preserving 300 seconds before the 1800-second runner timeout. Record
   worst-case times for every remaining command, passive verification, interruption recovery
   and result emission. Before each mutation require enough time for that step
   PLUS the full remaining recovery path. A 600-second Celery stop is not a license
   to spend the entire budget draining. If the bound cannot fit, use a separate
   human session; never silently raise limits or rely on an unbounded shell trap.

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

For example, reject a recipe requiring per-worker exit lines when the deployed
configuration does not emit them. Neither clean master exit, elapsed time inside
grace, nor absence of error logs substitutes for required worker/request completion
evidence. A requester may supply documented Loki completion events with coverage
and failure criteria; verify their availability for the old running pools before
acting. Completion events themselves are evaluated during the bounded drain.

## Admission and drain sequence

### Dispatcher

Preflight while it runs, then stop ONLY the named dispatcher using the installed
bounded stop command. Wait for process/container exit, with no replacement or
second dispatcher. SIGTERM may finish a tick and admit another execution AFTER
preflight. Reconfirm the reservation immediately before stopping the dispatcher
and again AFTER confirmed exit. Re-read the complete active set after exit and
compare exact identities again. A pre-stop observation is never the final gate.

If another pending/submitting/running record appears, do not wait for it while
its dispatcher is stopped: restore exactly one original dispatcher, leave all
other images unchanged, and return the blocker. Do not cancel/delete/mark complete
execution rows, or change autonomy to force the count. Inspect delayed submissions
and local session state; `max_sessions: 1` only protects Apollo. If a second
submission source exists, admission is not closed and this procedure cannot run.
Do not restart the runner as a way to clear work.

The exact-current-run exception applies only to runner executions. It does not
exempt recall jobs, Celery tasks, API requests or schedules from draining.

### Recall and normal API — bounded shutdown

Use the existing Gunicorn SIGTERM path, with planned API/recall downtime, instead
of adding a maintenance API or nginx admission switch. This is a proposed change
to the host procedure, NOT an already installed permission or a live-tested recipe.
Stop the named API and recall listeners before draining Celery: those API processes
can enqueue work. Gunicorn closes listeners and finishes accepted requests within
its graceful timeout. New requests during the outage may fail; no zero-downtime or
lossless client-delivery claim is made. Do not rely on free flock snapshots.

**Bootstrap completed:** owner ticket `d9fb7d0d-942d-4f87-9246-c30a85c52783`
confirms release133 on all six services and effective Gunicorn grace180/Docker
stop190 on API and recall, host commit `c7287b5`. This is owner evidence, not a
new production probe. Keep checking the OLD running pools on each deployment;
the target image cannot retroactively change their shutdown behavior. The source
gunicorn.conf.py still omits grace180: preserve the installed host override on
recreation and verify the target's effective configuration before the outage.

Normal termination must have affirmative worker/request completion evidence from
existing Loki/access records and no forced kill, watchdog expiry or OOM. Master
exit0 is insufficient: the local fixture demonstrates an unfinished request killed
at grace expiry while the master returns0. Missing completion evidence means
unknown/failed drain; do not recreate and call it successful. Once stopped, keep
it stopped pending known same-target recovery or owner intervention.

Recreate recall before normal API using only named services. The documented
`docker exec nginx nginx -t` followed on success by
`docker exec nginx nginx -s reload` refreshes the upstream routing after recreation.
It is an existing owner operation, but nginx is outside this six-service exception;
use it only if separately included in the installed maintenance permission and
current ticket's coordination scope. No nginx configuration edit is proposed.

### Knowledge and scheduling — reuse warm shutdown

Stop beat, then stop both local workers with bounded SIGTERM warm shutdown after
API/recall producers have stopped. Queued messages remain durable for restart;
there is no requirement to empty Redis globally. Do not purge queues, change task
acks, mutate locks, or introduce remote consumer gates. New messages from external
producers may remain queued. This is a proposed replacement for the historical
zero-queue snapshot recipe, not a claim that queue emptiness is an admission gate.

Apollo's “both nodes” means its local knowledge-worker and
hivemake-schedules-worker (owner ticket e3d2fd61). The previous draft incorrectly
inferred another host. No cross-host operation is needed for these two workers.
Require SIGTERM not remapped to SIGQUIT, normal worker shutdown, completion of
accepted work, no forced kill/OOM, and compatible durable queues on restart.
Kombu restores unacknowledged deliveries on shutdown; that is not an exactly-once
guarantee for task side effects. Treat an incomplete/unknown task as a blocker.

Use separate active/reserved/scheduled inspections, with explicit destinations
and a response from each expected local worker. These are diagnostics before
shutdown, not a substitute for completed warm shutdown. Redis/type checks below
are read-only diagnostics; error/timeout/missing response is never zero.

## Completion, interruption recovery and roll-forward remediation

For every stop/recreate use the exact installed command and named service, project
`foo`, compose file `/home/foo/docker-compose.yml`, with `--no-deps` for recreation.
Do not rebuild images. Keep a private step journal so the recovery path restores
only touched services and gate state, preserving unrelated edits and tasks.

Keep the dispatcher stopped through service rotation. Restore API/required pools
and admission gates first, with passive health/startup/digest evidence; start
exactly one dispatcher last. Re-read the ticket before subsequent irreversible
steps whenever API is available. During the bounded API outage perform only the
preloaded operations/recovery, not new work or scope expansion. Changes to the
brief may make the final result stale; they cannot undo an already applied image.

A failed start, digest mismatch or timeout means an incomplete deployment. Preserve
logs, actual image IDs, the private step journal and durable execution state. Do
not return success or continue unrelated rotations. Recover interrupted operations
only through the installed bounded recipe: resume the same authorized target when
its state is known and compatible, and reopen gates only for verified healthy
pools. Restarting an unchanged coordination service after a preflight race is
interruption recovery, not reverting deployed software. Never erase execution
records, restore old images or re-promote a prior release to hide failure.

For a software bug, roll forward with a corrected published release under normal
authorization. The developer uses build-publish.sh; the host deploys only the
subsequently authorized release/subset after fresh preflight. A failed ticket does
not authorize source edits, publication or an unspecified replacement image. The
corrected release need not be available within the current run's timeout: report
the incomplete deployment and retain safe admission state while repair is arranged.

If bounded interruption recovery cannot finish, stop further changes and return
`needs_human` / `human_session` with failed services, exact remaining recovery,
UTC timestamps, and which gates remain closed. Report outage honestly. Do not claim
that returning JSON repairs an unavailable API or restarts a stopped dispatcher.
No independent rescue process is supplied: model crash, runner death, disk failure
or a hard timeout can strand services and require the host owner. This residual
risk must be accepted in the later installation review, not hidden by recovery
claims. Where that risk is unacceptable, choose a separately reviewed supervised
maintenance mechanism; do not build one ad hoc in the deployment session.

Use a single `stop` command for each documented multi-service phase. Sequential
190-second API/recall stops or sequential600-second worker stops exceed the stated
budget. The deadline applies to observation and failed commands as well as stops.
Do not spend the recovery reserve collecting optional diagnostics. Read current
container state after a client timeout; killing a compose client does not undo a
Docker stop request. Keep the journal updated after each confirmed state change.

Return the standard final JSON only after the dispatcher has restarted (or report
its failure). The runner persists the final answer after the model returns, so the
model cannot verify its own final persistence/application before returning. Report
operational evidence, not a claim that the ticket is already resolved. The
replacement dispatcher fetches the SAME execution ID and applies its result when
DB/runner connectivity returns. An external owner can later confirm one applied
result, no duplicate model run, unchanged runner PID and exactly one dispatcher.
No synthetic ticket is needed. Keep output non-truncated and within the contract.

## Latest promotion and corrected releases

Owner evidence in deployment ticket `d9fb7d0d-942d-4f87-9246-c30a85c52783`
supersedes the earlier132 pins: all six now use `:latest`, running release133 at
`sha256:618503037e9c57c768ed44c318702f49234c6b0249f8eeed9724facf97e7ca54`.
Jason's instruction in `e0f39cd0-c403-4a1e-877a-04c82b290697` requests `:latest`
with developer-controlled promotion. Jason superseded the earlier rollback direction
on 2026-11-21: “We don’t need a rollback, we roll forward on a bug”. Do not
silently keep numbered pins.

For a separately authorized future latest rollout: the developer publishes/promotes
using `build-publish.sh` and supplies the expected immutable digest. The owner
changes ONLY requested image fields to `:latest`, pulls before outage, verifies
that the local tag/image ID resolves to that exact digest, then recreates with
pulling disabled (`--pull never`) and `--no-deps`. Serialize with other host image
pulls/retags for the operation; verify the local tag immediately before each create
and actual running IDs afterward. Tag drift means stop and report incomplete deployment, not substitution
of whichever latest happens to be present. If this serialization cannot be
established, stop before rotation and have the developer/owner reconcile it.

The developer controls registry latest promotion; the host does not push/retag the
registry. Do not re-pin old images or re-promote old releases. Corrected releases
follow the same build-publish.sh, expected-digest and host authorization workflow.
There is no rollback choice or rollback-readiness gate. Local tag serialization,
passive health checks and bounded interruption recovery remain prerequisites.
No live compose edits are made here.

## Upgrading an installed Apollo procedure

Release and activate a compatible runner first. An older daemon has no
reservation route. Stop on missing support, even if the old procedure remains
enabled. A separate authorized owner session must merge this identity step
into the current local procedure (including the apollo-r2 drain corrections),
preserve the complete active-set query and all tighter host restrictions, and
record the new revision and hashes in both declarations. Use the installed
owner grant workflow for sealed profiles. Never edit rendered generations.
Keep deployment disabled during a mismatch. Use a fresh dispatched session
only after separate rollout authorization. A daemon update alone does not
update host instructions, resume a ticket or authorize any rotation.

## Original Apollo owner installation brief (historical anchors for first install)

Install in a separately authorized human-driven owner session. Re-read current
files and compare the evidence below; line numbers are anchors, not a blind patch.
Record the reviewed source commit/hash once this draft is approved and committed.
Do not claim an uncommitted patch is a published upstream release.

1. Preserve private unique backups and unrelated text. Existing `/home/foo/CLAUDE.md`
   evidence: commit `f72e7bf`; installed profile commit `5e55a52`, SHA256
   `63583b698f971755536b2144d5ba812b46ae7ab5a13b46b758cbbeb82e49d885`.
2. Replace ONLY the HiveMake paragraph at CLAUDE line 135 with:

   > HiveMake control-plane rotations are disabled in runner sessions unless this
   > file and the installed ticket-admin profile both enable the reviewed Apollo
   > procedure at /home/foo/.config/hivemake-runner/instructions/hivemake-deployment.md
   > with the same recorded revision/hash. The exception is limited to Apollo,
   > OS user foo, compose project foo, /home/foo/docker-compose.yml and the exact
   > services hivemake-server, hivemake-recall, hivemake-dispatcher,
   > knowledge-worker, knowledge-beat and hivemake-schedules-worker. Every ticket
   > must name its deployment and coordination subset and expected published
   > digest. Follow the procedure's exact-current-execution, admission/drain,
   > deadline, passive verification, interruption recovery and roll-forward rules.
   > Without a matching enabled procedure or any required prerequisite, return
   > needs_human with escalation_kind="human_session" before changes. Verified
   > approval alone cannot enable or widen the exception. Runner restarts, policy
   > edits, migrations, security/secret changes, data deletion, unrelated services
   > and cross-host actions remain excluded. Production tests require specific
   > activity-and-host consent.

3. In CLAUDE line 143 replace ONLY `the HiveMake containers above` with:
   `the HiveMake containers above unless every condition of the explicitly enabled
   Apollo procedure is satisfied`. Preserve all other always-human exclusions.
4. Merge the upstream template changes including BOTH dispatcher clauses. Replace
   the installed eligible-services line with:

   > Owned services eligible for ticket-requested deployment: every service in
   > /home/foo/docker-compose.yml EXCEPT cloudflared; hivemake-server,
   > hivemake-recall, hivemake-dispatcher, knowledge-worker, knowledge-beat and
   > hivemake-schedules-worker are eligible ONLY under the matching enabled
   > HiveMake control-plane deployment exception and its installed procedure.

   Preserve any newer unrelated exclusions found at installation time.
5. Install the completed procedure at the path in step 2 (directory 700, file 600,
   owned by foo); append the reviewed command inventory and its provenance.
   Initially leave BOTH declarations DISABLED. Only after all prerequisites below
   are satisfied and Jason authorizes activation, set BOTH declarations to:

   > ENABLED — Apollo / foo; compose foo at /home/foo/docker-compose.yml;
   > services hivemake-server, hivemake-recall, hivemake-dispatcher,
   > knowledge-worker, knowledge-beat, hivemake-schedules-worker;
   > runner 441466d4-4b6d-4859-98ce-ab0c03cdc37e / apollo-admin;
   > procedure /home/foo/.config/hivemake-runner/instructions/hivemake-deployment.md;
   > revision and SHA256: [owner records reviewed values].

   Bracketed values above are review slots, not installable values. Any missing
   value keeps deployment disabled. Record provenance/hash outside the procedure
   to avoid a self-referential hash. Do not weaken unrelated profile settings.
6. Keep mappings, `agent.yaml`, daemon, autonomy, credentials and execution limits
   unchanged. Existing session profiles are snapshots. New sessions load the
   updated mapped file; do not restart an active runner to refresh instructions.
   Validate candidate profile locally using `load_instructions`, check all original
   template markers resolved and under 64 KiB, inspect the exact diff and record
   hashes. Any production test or synthetic runner session requires separate consent.

## Verified owner evidence and installation review

Read in full: resolved ticket `e3d2fd61-0472-487f-baed-24086bd9d409`, including
submission, execution note, resolution and history. It supersedes the earlier
“owner inquiry unavailable” statement. No further owner inquiry was made.
Sources named there: /home/foo/CLAUDE.md; project_hivemake_api97_worker_pools.md;
reference_cognee_rotation_drain.md; /home/foo/docker-compose.yml lines137–255;
compose commits a5e6e01/038f6e4 and :128 history; ticket4ab774b4; runner.yaml.
These are owner-reported records, not files or running processes inspected here.

The initial owner-driven deployment and grace180 installation are complete.
Ticket `83d7f75d-9677-449a-b0e5-21a546294cd4` records the original exception.
That installation predates the local reservation endpoint. The historical
rehearsal below did not exercise this endpoint. Before adoption, review the
installed runner, kernel support and command ancestry as well as the procedure
and both policy declarations. A hard runner failure can still leave services
down for owner recovery. Production tests require separate consent.

### Execution identity and local admission

`hivemake-server/lib/ticket_dispatcher.py::advance` submits
PUT /executions/{runner_executions.id}. `hivemake-runner/runner/manager.py::dispatch`
passes that UUID to submit(run_id=execution_id). The runner binds it to the
calling process in both automatic and legacy update modes.

From a foreground command under the live dispatched adapter use the
private Unix socket from the installed runner configuration. Replace SOCKET
with its absolute path. Send no body, identifiers, query parameters or tokens.

```sh
curl -q --noproxy '*' --unix-socket SOCKET --max-time 5 --fail --silent --show-error \
  --request POST http://localhost/deployment/reserve
```

Require HTTP 200 and a complete JSON object. Match `runner_id` and `agent_id`
to the enabled host binding. Record `boot_id`, `session_id`, `run_id` (execution
UUID) and `created_at`. Validate UUIDs and compare every field on each repeat.
The daemon checks the kernel peer, live ticket-admin dispatch, active session
and sole persisted running record before reserving admission without yielding.
The reservation cannot displace work. It blocks new local sessions and runs
until worker cleanup, including cancellation. Repeating the POST from this
worker rechecks the proof. There is no manual unlock. Loss of the daemon ends
the session and its proof. Never reuse the receipt after a restart.

Linux SO_PEERPIDFD (6.5+) and readable /proc ancestry are required. Orphaned
commands, older daemons and unsupported kernels fail closed. A shell may start
a new POSIX session if the parent chain remains intact. Missing or inconsistent
proof blocks rotation. After any action follow the interruption rules below. Never
enable self-upgrade, restart a runner or infer an identity to get past this
gate. Local reservation grants no deployment permission and cannot drain
other runners. Retain the independent session read and server checks below.

The stored `created_at` is an ISO UTC string in this existing runner version;
parse it once to Unix seconds for the absolute deadline. There is no `started_at`
field. A missing/unparseable timestamp blocks deployment rather than restarting
the budget at the current time. Require the read-only runner response from
`GET /sessions/{session_id}` on its installed private Unix socket to have matching
`id`, `agent_id`, `active_run` and `status="open"`. Use the socket path from the
installed runner configuration; do not use the session-creation or upgrade APIs.
The session read creates no work.

Before and after dispatcher exit, use a read-only, bounded SQL statement with
explicit columns and NO LIMIT. Exact source-compatible query:

```sql
SELECT e.id, e.ticket_id, e.agent_id, e.runner_id, e.runner_agent_id, e.state,
       b.runner_id AS bound_runner_id, b.runner_agent_id AS bound_runner_agent_id
FROM runner_executions e
LEFT JOIN agent_runner_bindings b ON b.agent_id=e.agent_id
WHERE e.state IN ('pending','submitting','running')
ORDER BY e.sequence;
```

Require exactly the validated current row, running, with expected ticket, agent,
runner UUID and matching binding. Any other row or read error blocks. Do not merely
exclude the current ID and accept zero: that would accept a missing/stale self row.
The historical count shorthand needs GROUP BY state; this full identity query
avoids that ambiguity. active() is limited to100 and must not be used here.
Use existing private container DB environment, read-only transaction and statement
bound; no password in argv/output. Execute from the STILL RUNNING API container
both before and after dispatcher exit, never `exec` into the stopped dispatcher.
The command below supplies that read path; installation review still verifies the
actual runner store/session bindings and deployed source mapping. None was run
against production here.

```bash
docker compose -p foo -f /home/foo/docker-compose.yml exec -T hivemake-server python - <<'PY'
import json
import os
import psycopg2
from psycopg2.extras import RealDictCursor

try:
    connection = psycopg2.connect(
        host=os.environ['POSTGRES_HOST'], port=os.environ['POSTGRES_PORT'],
        dbname=os.environ['HIVEMAKE_PG_DB'], user=os.environ['HIVEMAKE_PG_USER'],
        password=os.environ['HIVEMAKE_PG_PASSWORD'], connect_timeout=5)
    with connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute('SET TRANSACTION READ ONLY')
            cursor.execute("SET LOCAL statement_timeout = '5s'")
            cursor.execute('''SELECT e.id, e.ticket_id, e.agent_id, e.runner_id,
                e.runner_agent_id, e.state, b.runner_id AS bound_runner_id,
                b.runner_agent_id AS bound_runner_agent_id
                FROM runner_executions e
                LEFT JOIN agent_runner_bindings b ON b.agent_id=e.agent_id
                WHERE e.state IN ('pending','submitting','running')
                ORDER BY e.sequence''')
            print(json.dumps(cursor.fetchall(), default=str))
    connection.close()
except Exception:
    raise SystemExit('execution read failed; no deployment authorized') from None
PY
```

Missing environment values fail closed; the owner binds any differing installed
names explicitly before activation. The output is a complete active set, never a
count or truncated list. No credentials, prompts or transcripts are printed.

### Corrected command inventory (review text; NOT run on Apollo)

All compose commands use `docker compose -p foo -f /home/foo/docker-compose.yml`.
The owner confirms historical order and stop primitives, not the new timeouts below.
Only a ticket naming the relevant deployment AND coordination services can use them.
Do not feed this document directly to a shell.

1. Preload images, expected digest and same-target recovery plan; preserve private
   compose backup and journal; confirm matching installed policy and all identities.
2. Proposed bounded `stop -t 30 hivemake-dispatcher`; confirm it has exited, then
   reconfirm the reservation and repeat the complete execution identity query.
   If a last tick admitted another
   run, restart exactly the unchanged dispatcher and stop this deployment.
3. Proposed `stop -t 30 knowledge-beat`, then
   `stop -t 190 hivemake-server hivemake-recall`, requiring old processes already
   configured with grace180 and clean completion evidence described above.
4. Proposed `stop -t 600 knowledge-worker hivemake-schedules-worker` as one
   bounded phase; confirm both containers exited cleanly, no force-kill and all
   accepted work accounted for. One worker can remain busy after the other exits:
   that is partial shutdown, not success. No following recreate on ambiguous drain.
5. Recreate only requested images, using `up -d --no-deps --pull never SERVICE`
   for each named service; restore stopped coordination services unchanged.
   Recall then server; required separately permitted nginx test/reload; workers
   before beat; beat/schedules at the same release; exactly one dispatcher last.
   Verify actual image IDs/digests, existing container healthchecks and fresh
   Loki/heartbeat evidence. No synthetic request or health-URL probe is authorized.
6. If a step fails, stop subsequent rotations. The journal records old/new image,
   last completed step and services down. Restart unchanged coordination services
   only when dependencies are healthy; retry only the same authorized target when
   known safe. A software bug requires a corrected published release and normal
   authorization. No old-image restore, registry retag or rollback.

Budget proposal: dispatcher30 + beat30 + pools190 + workers600 =850 seconds
assuming each multi-service phase actually completes within its phase bound.
Reserve200 seconds for bounded startup/passive verification and300 for known
same-target recovery/result emission:1350 seconds after preflight. This only fits
if preflight finishes within150 seconds of run start. It is NOT a measured host
bound. A wrapper timeout can stop the compose client while Docker keeps stopping
containers; inspect exact state and declare failure, never assume cancellation.
If commands, serialization, observation and recovery cannot fit the existing
1500-second deadline, stop before mutation; do not raise the runner's1800 limit.

Correct Celery diagnostics, repeated separately for each command and each expected
worker destination (destination discovered from existing worker startup records):

```text
docker exec knowledge-worker celery -A hivemake_core.tasks inspect active --timeout 8 --destination EXACT_NODE
docker exec knowledge-worker celery -A hivemake_core.tasks inspect reserved --timeout 8 --destination EXACT_NODE
docker exec knowledge-worker celery -A hivemake_core.tasks inspect scheduled --timeout 8 --destination EXACT_NODE
```

The recorded `inspect active reserved scheduled` does NOT perform three checks:
Celery5.6.3 accepts one command; extra tokens compile to no active arguments.
Running it from two containers without destination can broadcast to the same
nodes twice. Require a response keyed to each expected node; no response is unknown.

Kombu5.6.2 transport/redis.py writes HSET unacked and ZADD unacked_index.
Therefore diagnostic Redis/4 checks are TYPE then HLEN unacked and ZCARD
unacked_index; TYPE none means absent/zero, any unexpected type is a failure.
Use LLEN knowledge, LLEN schedules and LLEN celery for default non-priority queues;
custom queue prefixes/priority buckets require the installed transport config.
Do not run ZCARD unacked, KEYS across shared Redis, delete locks or purge anything.
Authentication/container wrapper remains owner configuration, never guessed.

Recall source acquires an admitted slot before a running slot and releases both
on completion. A diagnostic probe can open existing files and attempt nonblocking
exclusive flock while retaining ALL acquired handles, then close them. Any busy
slot is busy; missing files/config are unknown. Sequential `flock -n FILE true`
calls cannot prove simultaneous emptiness or stop admission. No lock probe is an
admission gate, and no new lock-management mechanism is needed for graceful stop.

### Source and local validation limits

Local locked dependencies: gunicorn26.2.0, celery5.6.3, kombu5.6.2. Source inspected:
Gunicorn arbiter.stop and sync/gthread workers; Celery apps/worker.py SIGTERM warm
handler; Kombu transport/redis.py QoS; application task routes and prefetch1;
runner manager/store and dispatcher.advance. These are local versions, not proof
of Apollo's deployed dependency versions. Backend133 is deployed; MCP remains
unpublished/undeployed, and release bookkeeping remains uncommitted.

New local check_shutdown.py runs three real, short Gunicorn process fixtures over
loopback: sync and gthread complete an accepted request under grace; gthread with
an over-grace request drops it even though master exit is0. It also records the
30-second default and parses the historical Celery command without contacting a
broker. No app, Docker, nginx, Celery worker or production service was launched.
The first fixture attempt had a path error; the second incorrectly expected the
Celery parser to reject extra tokens. Corrected checks passed and results are in
review-artifacts/deployment-policy-preparation/shutdown-fixtures.json.

**Representative local Compose rehearsal completed:** six role containers using
the published133 image, Gunicorn normal4/sync and recall2/gthread8, timeout150,
grace180, stop190; real Celery workers, isolated Redis and nginx. It finishes
accepted HTTP requests/tasks, preserves a new queued arrival during outage,
recreates all six roles at the same verified image, reloads routing and starts the
dispatcher role last. Failure checks cover refusal before mutation when deadline
reserve is insufficient, an early process exit despite successful compose creation,
known same-image recovery, and a killed worker with an unknown task outcome that
must not be retried. Test containers/network are removed afterward.

Dispatcher and beat in that rehearsal are signal-aware stubs; workload is synthetic,
not HiveMake business logic. Actual dispatcher race/result application is covered
separately by the local PostgreSQL tests below. These are complementary checks,
not one full HiveMake/ACP deployment E2E. No180-second workload or production test
was run. Results/events and reproducible scripts are in
`review-artifacts/deployment-policy-preparation/rotation-results.json` and adjacent
`check_rotation.py`, `fixture_app.py`, `rotation-events.json` in the workspace.

Before activation the owner reviews installed bindings (reservation and session read,
deployed version, complete execution read, observation sources), records procedure
hashes and confirms separately permitted nginx coordination. Missing binding or
evidence keeps the exception disabled. Hard failure can strand services; durable
execution recovery does not restore them automatically.

## Historical local validation evidence (2026-11-21 UTC)

Current review reran110 runner checks and114 server/documentation checks. The114
comprise the prior113 dispatcher/recovery/recall tests plus the documented query
against the same local schema, including missing-environment refusal. The query
test was then moved to the workspace review directory so the standalone server
suite does not depend on a sibling checkout; that one check passed again there.
It is not an additional unique test. Profile loading and `git diff --check` pass.
The representative Compose scenarios and cleanup are recorded above.

Runner baseline `e339705b825375a86b7f199bb351382ccba27a84`: all 110 existing
runner tests passed. Customized DISABLED profile loaded with the actual runner
loader, with no unresolved template markers. This checks structure
and transport behavior, not model compliance with policy text.

Server baseline `77694fc99adf60d46ac04165c15b4689e21f339c`: 113 dispatcher,
recovery and recall-admission tests passed, using a new isolated local database
`hivemake_deploy_policy_20261121` at 127.0.0.1:5432. The four new cases prove that
current-run success and recovery-failure reports survive dispatcher replacement
and a simulated result-write outage without duplicate execution; a final dispatcher
tick can add a pending execution after a single-current-run snapshot; and free
recall slots do not close admission. Fake runner transport and actual local
PostgreSQL were used. Existing runner tests exercise real local ACP fixtures,
SQLite persistence, timeout, shutdown interruption and session capacity.

The earlier223 tests alone did not execute Docker/nginx/Celery rotation. The newer
representative rehearsal above supplies that component-level coverage; no outage
was induced on a live service. Simulated write failure is evidence of durable
result retry, not proof of every API-outage failure mode. Production hosts/APIs,
registries and remote databases were not used for tests. The first runner suite
attempt from the workspace parent failed its daemon-import test; rerunning from
the repository root passed. These results do not prove host command correctness.

The local preparation validates primitives and representative rotation, not a full
Apollo deployment or model compliance. It is ready for owner installation review,
not automatically enabled. All six-service scope and safeguards are reviewable now;
no broad runtime maintenance service or new authorization mechanism was added.
