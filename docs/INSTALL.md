# Install a HiveMake runner for an OS user

Reusable Linux/systemd and macOS/launchd installation guide for humans and
host-owning agents. Linux was validated on Vulcan as `foo` on 2026-10-29. The
macOS path is based on the Helios Apple Silicon installation reported in ticket
`092ec17f-82f3-4110-805c-990361af44f9` on 2026-11-19; acceptance ticket
`38ab4970-dde6-4a88-a205-7c2bf4a50db2` confirmed only `whoami`/`hostname`.
Run commands in **Bash** as the account that will execute agents. On macOS,
start `/bin/bash` before step 1 and keep that session open: the credential prompt
uses Bash `read -rsp`, which fails in the default zsh shell. Linux lingering
and optional administrator journal access use sudo;
missing OS prerequisites or network restrictions go through the host owner.
Run each command in order and stop on any error. This is a runbook, not an
unattended script; resolve placeholders and inspect existing installations first.

Install revision: `6ae5d1bd5693f176558af6dbfb2c2aa49450e330`.
Includes hostname-labelled Loki logging, both worker instruction templates and
ticket-authorized self-upgrades. The reviewed implementation passed 110 offline
tests and lint. Setup verification passed on Zeus, Apollo and Vulcan on
2026-10-30; the actual upgrade/restart handoff remains untested. Bragi still
needs its own setup verification. Use this reviewed
runbook throughout; the pinned checkout's bundled install guide predates this
release-pin update.
Earlier production installation used Python 3.13, Node 24, Claude ACP 0.87.0 and
Codex ACP 2.1.1. The lockfile now pins Codex ACP 2.17.0, which has not yet run a real
signed-in ticket. Real production acceptance on
the earlier runner code covered Claude executing `whoami` and `hostname`,
with the caller's blocking MCP request returning the dispatcher-applied result.
It did **not** prove the worker's outbound MCP connection or long-running jobs.

## What you are installing

One runner instance executes every agent it launches as **its own OS user**.
A runner owned by `jason` cannot become `foo` just because a project's files
belong to foo. Install a separate instance for each execution account. One
instance can discover multiple projects belonging to that account.

Each instance needs its own configuration, state directory, Unix socket and
TCP listener port. On the same machine, the users share a Tailscale IP but must
use different ports. Example: Vulcan/jason uses 7184; Vulcan/foo uses 7185.
Each has a separate generated runner UUID and a distinct display name.

Three different credentials are involved:

| Credential | Purpose | Location |
| --- | --- | --- |
| HiveMake **owner runner key** | Registers the runner with your HiveMake account | Private `runner.env` |
| Agent's HiveMake MCP bearer key | Identifies the agent when it calls HiveMake tools | Harness MCP configuration |
| Claude/Codex provider login | Allows the adapter to use the intended provider subscription | This OS user's provider configuration and/or service environment |

The MCP bearer key is **not** a runner key. The runner strips the owner runner
key from child-agent environments; provider credentials must reach the adapter.

### Current operational limits

- The Tailscale listener has **no application authentication** in this version.
  Tailnet ACLs/firewall rules must restrict access to approved dispatch sources.
  Anyone able to reach the listener can execute agents as this OS user. Never
  bind it publicly or use `0.0.0.0`. Registration credentials do not secure it.
- ACP permission requests are automatically approved (`allow_once` preferred).
  Project instructions and working directories are not OS isolation. Use the
  intended account and permissions; do not run the daemon as root.
- The runner requires a positive, finite `run_timeout`; this guide uses its
  existing 1800-second default. It cannot currently express unlimited execution.
  Blocking MCP's lack of an application wait deadline does not remove this limit
  or intermediary/client limits. Address this before long deployment jobs.
- Restarting the runner interrupts active runs and expires in-memory sessions.
  Preserve its state directory; do not clone another instance's `identity.json`.

## 1. Gather the installation values

Before changing anything, confirm the target host/account, project directory,
provider, available port, and authority to install. Follow that host's ownership
rules. Do not change another project's code or silently take over its admin work.
If guiding a human interactively, give one command at a time and wait for output.

Use a separately launched human-driven host-admin session. Confirm the target
host's actual execution account, workspace and existing services; do not copy
another host's account, port or profile scope. This guide does not authorize
changing the target host's application stack, dispatcher or other agents.
If the installation session is itself runner-managed, do not change or restart
its own runner from that session.

Read-only checks:

```bash
whoami
hostname
test "$(id -u)" -ne 0 || { echo 'Use the intended non-root execution account'; exit 1; }
command -v git curl node npm claude codex
node --version
tailscale ip -4
```

Requirements: Linux with systemd user services or macOS with a GUI login
session for the LaunchAgent below, Git access to the runner repo,
Node **22 or newer**, npm, Tailscale, and provider authentication for this account.
Missing `codex` is not a blocker for a Claude-only setup. Installing adapters
does not authenticate either provider. Have the host owner install missing OS
prerequisites through its normal process.

On macOS, Tailscale may be on PATH through Homebrew; for the app distribution,
use `/Applications/Tailscale.app/Contents/MacOS/Tailscale ip -4` if needed.

Choose values below. Replace the example workspace, agent identity, display
name and Tailscale IP. Keep this Bash session open: subsequent commands use
these variables. Paths must be absolute. The agent ID must match
`[a-z0-9][a-z0-9_-]{0,63}`; it is a local discovery ID, not the HiveMake UUID.

```bash
export HM_RUNNER_ROOT="$HOME/hivemake-runner"
export HM_RUNNER_CONFIG="$HOME/.config/hivemake-runner"
export HM_RUNNER_STATE="$HOME/.local/state/hivemake-runner"
export HM_RUNNER_WORKSPACE='/absolute/path/to/agent-project'
export HM_RUNNER_AGENT_ID='server-admin'
export HM_RUNNER_AGENT_NAME='Server Admin'
export HM_RUNNER_HARNESS='claude'
export HM_RUNNER_DISPLAY='REPLACE_WITH_HOST — USER'
export HM_RUNNER_IP='REPLACE_WITH_TAILSCALE_IPV4'
export HM_RUNNER_PORT='7185'
export HM_RUNNER_ORIGIN='https://api.hivemake.ai'
export HM_RUNNER_REV='6ae5d1bd5693f176558af6dbfb2c2aa49450e330'
```

Inspect the selected port before continuing:

```bash
if [ "$(uname -s)" = Darwin ]; then
  lsof -nP -iTCP:"$HM_RUNNER_PORT" -sTCP:LISTEN
else
  ss -ltn "sport = :$HM_RUNNER_PORT"
fi
```

No listener row should appear (`lsof` normally exits 1 when none match).
If occupied, choose another port and arrange
access from the HiveMake dispatch host through the host/network owner. Do not
stop an existing runner to free its port. This guide assumes a **fresh install**;
if the checkout, configuration or service already exists, inspect it first and
use the upgrade section instead of overwriting it.

## 2. Install the pinned code and dependencies

If `uv` is absent, install it for this account without sudo. This uses Astral's
[official standalone installer](https://docs.astral.sh/uv/getting-started/installation/):

```bash
curl -LsSf https://astral.sh/uv/0.13.6/install.sh | sh
```

Resolve uv from PATH, including an existing Homebrew install (commonly
`/opt/homebrew/bin/uv` on Apple Silicon). After the standalone install, add
`$HOME/.local/bin` to PATH if needed. Confirm `command -v uv` succeeds before
continuing. Never install runner packages into system Python.

```bash
git clone https://github.com/Really-Bad-Apps/hivemake-runner.git "$HM_RUNNER_ROOT"
git -C "$HM_RUNNER_ROOT" checkout --detach "$HM_RUNNER_REV"
"$(command -v uv)" venv --python 3.13 "$HM_RUNNER_ROOT/.venv"
hm_dependency_options=()
if [ -f "$HM_RUNNER_ROOT/git-overrides.txt" ]; then
  hm_dependency_options=(--override "$HM_RUNNER_ROOT/git-overrides.txt")
fi
"$(command -v uv)" pip install --python "$HM_RUNNER_ROOT/.venv/bin/python" "${hm_dependency_options[@]}" -r "$HM_RUNNER_ROOT/requirements.txt"
npm ci --prefix "$HM_RUNNER_ROOT/adapters" --ignore-scripts
```

Use the committed lockfile. It pins both adapter versions and a Zod 4.6.6 override.
On 2026-12-31 npm audit reported two moderate findings, both from the transitive
`hono` package; later advisory results may differ.
If npm reports vulnerabilities, inspect `npm audit --prefix
"$HM_RUNNER_ROOT/adapters"` and send findings to the runner owner. Do not run
`npm audit fix --force`: it can replace the adapter with an unreviewed version.
Do not create a lockfile in your home directory to work around an `ENOLOCK` error.

## 3. Define the project and runner

Projects that already hold a HiveMake agent key need no `agent.yaml` for
read-only work. See [Projects without agent.yaml](../README.md#projects-without-agentyaml).

The directory containing `agent.yaml` is the agent's workspace. Use the
existing project with its harness configuration and project instructions.
Do not create a new empty directory merely to give the runner a discovery root.
The directory must already exist and must not be a symlink.

The installer and runner leave project instructions alone. Agents connected
to HiveMake MCP call `sync_playbook` first each session. Only the calling
agent can update the managed section in the project's `./AGENTS.md`. When
authorized, it can create that file even if only `CLAUDE.md` exists. Leave
legacy files untouched. If the profile forbids instruction edits or the
target is linked or unsafe, use the returned playbook for the session and
sync again next time.

```bash
install -d -m 700 "$HM_RUNNER_CONFIG" "$HM_RUNNER_STATE"
```

Create the marker and configuration. This command validates the selected
identity and refuses to overwrite either existing file. If either exists,
inspect and merge it deliberately instead.

```bash
"$HM_RUNNER_ROOT/.venv/bin/python" <<'PY'
import ipaddress
import os
import re
from pathlib import Path
import yaml

env = os.environ
workspace = Path(env['HM_RUNNER_WORKSPACE'])
root = Path(env['HM_RUNNER_ROOT'])
config_dir = Path(env['HM_RUNNER_CONFIG'])
state = Path(env['HM_RUNNER_STATE'])
agent_id = env['HM_RUNNER_AGENT_ID']
harness = env['HM_RUNNER_HARNESS']
assert workspace.is_absolute() and workspace.is_dir() and not workspace.is_symlink()
assert re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', agent_id)
assert harness in ('claude', 'codex')
for path in (root, config_dir, state):
    assert path.is_absolute(), 'Installation paths must be absolute'
assert ipaddress.ip_address(env['HM_RUNNER_IP']) in ipaddress.ip_network('100.64.0.0/10')
assert 1024 <= int(env['HM_RUNNER_PORT']) <= 65535
assert env['HM_RUNNER_DISPLAY'] != 'REPLACE_WITH_HOST — USER'
assert 1 <= len(env['HM_RUNNER_AGENT_NAME'].strip()) <= 128
assert 1 <= len(env['HM_RUNNER_DISPLAY'].strip()) <= 200
marker = workspace / 'agent.yaml'
config_path = config_dir / 'runner.yaml'
assert not marker.exists() and not config_path.exists(), 'Inspect existing files first'
agent = dict(version=1, id=agent_id, name=env['HM_RUNNER_AGENT_NAME'], harness=harness)
adapter = 'claude-agent-acp' if harness == 'claude' else 'codex-acp'
config = {
    'roots': [str(workspace)],
    'socket': str(state / 'runner.sock'),
    'state_dir': str(state),
    'commands': {harness: [str(root / 'adapters/node_modules/.bin' / adapter)]},
    'listen_host': env['HM_RUNNER_IP'],
    'listen_port': int(env['HM_RUNNER_PORT']),
    'hivemake_url': env['HM_RUNNER_ORIGIN'],
    'display_name': env['HM_RUNNER_DISPLAY'],
    'max_sessions': 1,
    'discovery_interval': 60,
    'startup_timeout': 60,
    'run_timeout': 1800,
    'cancel_grace': 5,
}
with marker.open('x') as output:
    yaml.safe_dump(agent, output, sort_keys=False)
with config_path.open('x') as output:
    yaml.safe_dump(config, output, sort_keys=False)
print('Created', marker, 'and', config_path)
PY
```

This starts nothing. Discovery is recursive, skips dependency/venv directories
and symlinks, and refreshes about every 60 seconds. Use narrow roots where
possible: choosing a home directory also discovers nested project markers.
Duplicate local agent IDs within one runner make those entries unavailable.
Keep old marker copies outside discovery roots. `max_sessions: 1` is a
conservative starting capacity; increase deliberately for multi-project hosts.
To support both providers, add both adapter paths to `commands` and authenticate
both providers under the service account.

### Optional: restrict unattended sessions with a shared profile

The repository includes both `ticket-read-only` and a customizable `ticket-admin`
template in `examples/instructions/`. Choose the intended scope with the host
owner and follow [the profile installation guide](INSTRUCTION_PROFILES.md).
For a fresh installation, add its mapping and marker reference before first
startup. On an existing runner, load the mapping before publishing a new marker
reference. Profiles are behavioral instructions, not an enforced sandbox.
For a production admin agent, explicitly choose and review the scope before
enabling autonomy: `ticket-read-only` cannot deploy; `ticket-admin` needs a
host-specific completed copy. Leaving out a profile adds no runner-specific
restrictions. Do not treat installing the template as approving its placeholders.

### Validate configuration before starting

After any profile edits, run this read-only configuration/discovery inspection.
It does not start the daemon, an adapter, a model or a test ticket. It uses the
installed code from its checkout, disables bytecode writes, and requires the
intended workspace to be ready without discovery errors. Review all rows: any
additional discovered agent must be intentional before binding it.

```bash
(
  cd "$HM_RUNNER_ROOT" || exit 1
  PYTHONDONTWRITEBYTECODE=1 "$HM_RUNNER_ROOT/.venv/bin/python" <<'PY'
import os
from pathlib import Path
from runner.config import Config
from runner.discovery import discover

config = Config.load(Path(os.environ['HM_RUNNER_CONFIG']) / 'runner.yaml')
_, inventory = discover(config.roots, config.commands, config.instruction_profiles)
for row in inventory['agents']:
    print(row['id'], row['workspace'], row['ready'], row['unavailable_reason'])
if inventory['errors']:
    raise SystemExit(f"Fix discovery errors before starting: {inventory['errors']}")
matches = [row for row in inventory['agents']
           if row['id'] == os.environ['HM_RUNNER_AGENT_ID']]
if len(matches) != 1 or not matches[0]['ready']:
    raise SystemExit('Intended agent must be discovered and ready before starting')
if matches[0]['workspace'] != str(Path(os.environ['HM_RUNNER_WORKSPACE']).resolve()):
    raise SystemExit('Discovered workspace differs from the intended workspace')
print('Configuration and discovery are valid; no agent was launched.')
PY
)
```

This validates schema, executable availability and referenced profile files,
not provider login, MCP access, network restrictions or template substitution.
Review customized profiles for remaining `{{...}}` markers separately.

## 4. Give the service its credentials

In HiveMake **account settings → Runner keys**, create an owner runner key named
for this host and account. Save its once-displayed secret privately. Do not use
the agent bearer from `.mcp.json`, paste secrets into chat, or commit them.

Create a private environment file using a hidden prompt. The command refuses to
overwrite an existing file. Do not run it with shell tracing (`set -x`) enabled.

```bash
(
  set -eu
  umask 077
  set -C
  read -rsp 'HiveMake owner runner key: ' hm_owner_key
  printf '\n'
  test -n "$hm_owner_key"
  printf 'HIVEMAKE_OWNER_API_KEY=%s\n' "$hm_owner_key" > "$HM_RUNNER_CONFIG/runner.env"
)
```

### Claude

Check this account's provider authentication without launching a model prompt:

```bash
claude auth status
```

**Neither systemd nor launchd sources shell startup files or inherits your
interactive shell's token.** This includes `.zshrc` and `.zsh_secrets` on macOS.
On Vulcan, this reported `loggedIn: true` with `authMethod: oauth_token`, but the
runner still failed with `RequestError` because the token existed only in the
shell. Check presence without printing it:

```bash
if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
  echo 'Claude OAuth token is present in this shell'
else
  echo 'No Claude OAuth token in this shell; check the provider login method'
fi
```

If this is your intended authentication method, append the token **once**, with
shell tracing disabled. Confirm `runner.env` is the private file just created:

```bash
(
  set -eu
  test -n "${CLAUDE_CODE_OAUTH_TOKEN:-}"
  test -f "$HM_RUNNER_CONFIG/runner.env"
  test ! -L "$HM_RUNNER_CONFIG/runner.env"
  chmod 600 "$HM_RUNNER_CONFIG/runner.env"
  printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$CLAUDE_CODE_OAUTH_TOKEN" >> "$HM_RUNNER_CONFIG/runner.env"
)
```

These are raw keys/tokens, without a `Bearer ` prefix. Use the common subset
accepted by systemd and the macOS wrapper: one unquoted `KEY=VALUE` per line,
no whitespace around `=`, no multiline values, no `export`, shell substitutions,
or variable references. Blank lines and comments starting with `#` are allowed.
The macOS wrapper keeps everything after the first `=` literally (including
quotes, dollar signs and backslashes); it does not implement systemd quoting.
Do not source this file as shell code or copy all shell variables into it.
For a stored provider login, authenticate as this OS user and keep its HOME
correct in the service. Do not copy another user's credential files. Token
rotation requires updating the private environment file and restarting during
an idle window. Do not silently fall back to API-key billing.

### Codex

Use `harness: codex`, the `codex-acp` adapter path and the intended account's
existing provider login. Ensure its login/configuration is available under the
service HOME and explicitly provide any required environment via `runner.env`.
The Claude token step does not authenticate Codex. The real production
acceptance behind this guide validated Claude only; separately authorize and
verify Codex before calling that installation accepted.

### Loki logging

The pinned revision includes Loki support. The dependency commands in this
guide use `git-overrides.txt` to pin its transitive Git dependency as well.

Configure `DEBUG_LOCAL=false`, `LOG_LEVEL=INFO`, `LOKI_ENDPOINT`, `LOKI_USER`,
`LOKI_PASSWORD` and `LOKI_CA_BUNDLE_PATH` in the existing private `runner.env`.
Obtain the host's intended Loki credentials and host-readable CA path through
its normal private configuration process. Do not paste secrets into chat,
overwrite owner/provider credentials, duplicate existing keys, or copy a Docker
container's certificate path without checking the host path. All four Loki
settings are required; for public certificates use the system CA bundle.

The application label automatically becomes `hivemake-runner-<hostname>`.
No hostname substitution or application label setting is required. Logs include
the OS user and run IDs, but exclude prompt/response content and adapter stderr.
Loki credentials are not passed to agent subprocesses. See the repository
[logging configuration](../README.md#logging) for the full environment example.

Prepare this before first start, or use the idle-window upgrade procedure for
an existing daemon. `DEBUG_LOCAL=true` (the default) means console-only logging.
Missing Loki settings with `DEBUG_LOCAL=false` fail startup; an unreachable Loki
at startup causes a visible console-only fallback until restart. Inspect ordinary
startup records in Loki after rollout; do not send a synthetic test without
specific consent. Local service output remains available in the Linux journal
or macOS log file even when remote logging is enabled.

## 5. Check the project's MCP configuration

The runner does not copy another user's MCP setup into this workspace. Preserve
the existing agent-specific bearer key and other tools. For a Claude project,
the relevant `.mcp.json` entry should use this standard HTTP endpoint:

| Endpoint | Intended behavior |
| --- | --- |
| `https://mcp.hivemake.ai/mcp` | Wait for autonomous recipients; return promptly for manual recipients |

MCP63 enabled this behavior on the standard route. It depends on the recipient's
autonomous flag, not the caller's. Do not configure new installations with
`/blocking/mcp`: that compatibility route is scheduled for retirement on
2026-11-13 (Bragi ticket `e5e58b9a-d226-45a3-8fdc-a0bd38fa592b`).
If migrating an existing entry, update **only** its HiveMake URL to `/mcp`,
keeping `type: "http"` and its Authorization header. Make a backup
with mode 600 first; the backup contains the same secret. Do not use SSE or an
`/sse` URL. Do not print the whole configuration to chat. For Codex, configure
the equivalent HTTP MCP server through that harness's supported configuration;
do not assume Claude's `.mcp.json` is consumed by Codex.

Project loading, trust and MCP authorization remain harness responsibilities.
An inventory entry saying `ready` proves only that the adapter executable is
available. It does not prove provider authentication or MCP connectivity.
If the old agent used a five-minute cron poller, coordinate its retirement with
the host owner before autonomous binding; back up and disable only that job,
under its actual OS user. Do not remove unrelated cron entries.

## 6. Install the service

Choose exactly one platform path. Both start the same daemon with the
configuration, identity and credentials prepared above.

### Linux: persistent systemd user service

Enable lingering so the account's user services can start at boot and survive
logout. This changes the named account's service lifecycle, not its privileges.

```bash
install -d -m 700 "$HOME/.config/systemd/user"
sudo loginctl enable-linger "$(id -un)"
loginctl show-user "$(id -un)" -p Linger
```

Expect `Linger=yes`. Run the remaining commands as the target account, **without
sudo**. Use `systemctl --user`; do not accidentally control a same-named system
service or another user's runner. A normal login/SSH session supplies the user
service bus; if it is unavailable, have the host owner establish that session
instead of guessing another user's runtime directory.

Create the service without overwriting an existing unit. The unquoted heredoc
expands these known installation paths now, producing absolute paths in the unit.
If Node or your provider executable lives elsewhere (for example under nvm),
include its actual directory in PATH; systemd does not initialize shell managers.

```bash
(
  set -eu
  set -C
  cat > "$HOME/.config/systemd/user/hivemake-runner.service" <<EOF
[Unit]
Description=HiveMake Runner for $(id -un)

[Service]
Type=simple
WorkingDirectory=$HM_RUNNER_ROOT
Environment="HOME=$HOME"
Environment="PATH=$HM_RUNNER_ROOT/adapters/node_modules/.bin:$HOME/.npm-global/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
EnvironmentFile=$HM_RUNNER_CONFIG/runner.env
ExecStart=$HM_RUNNER_ROOT/.venv/bin/python -m runner.daemon --config $HM_RUNNER_CONFIG/runner.yaml
UMask=0077
KillMode=control-group
TimeoutStopSec=30
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
)
systemctl --user daemon-reload
```

For unusual installation paths containing spaces or systemd `%` specifiers,
have the host owner quote/escape the unit correctly before loading it. The
standard home-directory paths above avoid those cases.

Before starting: arrange the listener's tailnet access restrictions, confirm
credential files are private, and coordinate any existing binding/autonomy that
could dispatch work immediately when the runner registers. Then:

```bash
systemctl --user enable --now hivemake-runner.service
systemctl --user status hivemake-runner.service --no-pager --full
```

Expect `active (running)` and a `runner_ready` message with a runner UUID,
display name and discovered-agent count. Record the UUID; do not invent or
reuse one. If count is unexpected, inspect discovery before binding agents.

### macOS: launchd user agent

This LaunchAgent runs in `gui/<uid>` and requires that OS user's GUI login
session. It starts again at login, **not before login after a reboot**, and
stops at logout. There is no direct equivalent of Linux lingering. Do not enable
auto-login to work around this (FileVault can also prevent it). A boot-time
alternative is a root-owned `/Library/LaunchDaemons` plist with `UserName` set
to the execution account; that needs a separate host-owner setup and was not
validated on Helios. Do not run the runner as root. See Apple's
[launchd lifecycle guide](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)
for the distinction between user agents and system daemons.

launchd has no `EnvironmentFile`. Create a private Bash wrapper that reads the
literal assignments from step 4, then execs the daemon. This recipe uses Bash
in place of the Helios ticket's zsh wrapper and rejects lines missing `=`; it
does not load interactive shell files. The adapted wrapper and plist generator
have been checked locally on Linux, not run on macOS. The wrapper, plist and logs stay outside the checkout for upgrades.

```bash
(
  set -eu
  umask 077
  set -C
  cat > "$HM_RUNNER_CONFIG/start-runner.sh" <<'SH'
#!/bin/bash
set -eu
umask 077
runner_root=$1
runner_config=$2
while IFS= read -r line || [[ -n "$line" ]]; do
  [[ -z "$line" || "$line" == \#* ]] && continue
  key="${line%%=*}"
  if [[ "$line" != *=* || ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    printf 'runner.env: invalid assignment\n' >&2
    exit 78
  fi
  export "$key=${line#*=}"
done < "$runner_config/runner.env"
cd "$runner_root"
exec "$runner_root/.venv/bin/python" -m runner.daemon --config "$runner_config/runner.yaml"
SH
  chmod 700 "$HM_RUNNER_CONFIG/start-runner.sh"
)
```

Generate the plist using the runner venv, so paths are absolute and XML-escaped,
including paths containing spaces or `&`. Inspect existing files first; this
refuses to overwrite the plist. PATH includes Homebrew for Apple Silicon and
Intel Macs. If Node/provider tools use another directory (such as nvm), add the
actual directory to `service_path` before generation; launchd does not initialize
shell managers. Do not put credentials in the plist.

```bash
"$HM_RUNNER_ROOT/.venv/bin/python" <<'PY'
import os
import plistlib
from pathlib import Path

os.umask(0o077)
home = Path.home()
root = Path(os.environ['HM_RUNNER_ROOT'])
config = Path(os.environ['HM_RUNNER_CONFIG'])
for path in (root, config):
    assert path.is_absolute(), 'Installation paths must be absolute'
launch_agents = home / 'Library/LaunchAgents'
logs = home / 'Library/Logs/hivemake-runner'
launch_agents.mkdir(parents=True, exist_ok=True)
logs.mkdir(parents=True, exist_ok=True, mode=0o700)
service_path = ':'.join([
    str(root / 'adapters/node_modules/.bin'), str(home / '.npm-global/bin'),
    str(home / '.local/bin'), '/opt/homebrew/bin', '/usr/local/bin',
    '/usr/bin', '/bin', '/usr/sbin', '/sbin',
])
plist = {
    'Label': 'ai.hivemake.runner',
    'ProgramArguments': ['/bin/bash', str(config / 'start-runner.sh'), str(root), str(config)],
    'WorkingDirectory': str(root),
    'EnvironmentVariables': {'HOME': str(home), 'PATH': service_path},
    'Umask': 63,
    'RunAtLoad': True,
    'KeepAlive': {'SuccessfulExit': False},
    'ThrottleInterval': 10,
    'ExitTimeOut': 30,
    'ProcessType': 'Standard',
    'StandardOutPath': str(logs / 'runner.log'),
    'StandardErrorPath': str(logs / 'runner.log'),
}
with (launch_agents / 'ai.hivemake.runner.plist').open('xb') as output:
    plistlib.dump(plist, output)
PY
plutil -lint "$HOME/Library/LaunchAgents/ai.hivemake.runner.plist"
```

`Umask: 63` is octal 0077. The job starts on load and restarts after unsuccessful
exit, with a 10-second throttle. Before loading, apply the same tailnet access,
private credential and dispatch/binding checks as on Linux. From the target
user's GUI session, without sudo:

```bash
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/ai.hivemake.runner.plist"
launchctl print "gui/$(id -u)/ai.hivemake.runner"
tail -n 80 "$HOME/Library/Logs/hivemake-runner/runner.log"
```

Check `state = running`, the PID, and `runner_ready` with the expected inventory;
then verify registration in step 7. `launchctl print` also shows run/exit state.
If bootstrap fails, inspect the domain, plist and log before retrying; an already
loaded job must not be bootstrapped again. The file log is not automatically
rotated by this recipe; arrange retention through the host owner.

| Operation (after coordinating an idle window) | macOS command |
| --- | --- |
| Restart a loaded job after YAML/environment changes | `launchctl kickstart -k "gui/$(id -u)/ai.hivemake.runner"` |
| Stop and unload | `launchctl bootout "gui/$(id -u)/ai.hivemake.runner"` |
| Start again after unload | `launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/ai.hivemake.runner.plist"` |
| Reload a changed plist | Boot out, lint, then bootstrap again |

`kickstart -k` kills the running instance; never use it with active work or from
that runner's own session. Unloading leaves the plist installed for next login.

## 7. Register, bind and authorize acceptance

In HiveMake's runner list, confirm this account's display name is **online** and
the expected project is present. Startup logs alone do not prove registration
worked. Heartbeats normally run every 30 seconds; a runner without successful
heartbeats becomes offline after about 90 seconds.

Open the existing agent's page → **Runner binding**. Select the new runner and
the matching local project, then save. Automatic ticket handling requires both
a binding and **Autonomy enabled**. Saving a binding with autonomy already on
can immediately process eligible queued tickets. Prefer keeping autonomy off
until ready; if the operator deliberately controls incoming work and leaves it
on, respect that choice. Do not globally toggle other agents.

**Installation is not permission to run production tests.** Obtain Jason's
express consent naming the target host and exact test, including tests launched
locally against a production API. Do not silently run setup test prompts,
synthetic tickets, benchmarks or containers on production hosts.

A minimal first acceptance request is:

> May I send one ticket to this server agent asking it to run only `whoami` and
> `hostname`, return the output and resolve it, with no configuration changes?
> I will submit through `https://mcp.hivemake.ai/mcp` and verify it waits for the
> dispatcher-applied result.

After consent, submit exactly that test. Record the ticket ID, runner execution
ID, actual OS user/hostname, returned wait status and elapsed time. Progress
messages may expose the ticket ID before the result when the client supplies a
progress token. If interrupted, resume with `wait_for_ticket(ticket_id)`; use
`recover_outbound_tickets` with the original title if the ID was lost. Inspect
matches instead of creating duplicates.

A completed identity check does not prove the worker can call its own MCP
tools. Authorize that separately, as well as clarification/resume and long-run
tests. Keep the runner timeout and external proxy/client limits explicit.

## 8. Troubleshooting without exposing secrets

For HiveMake API/MCP failures, query Loki first through `loki-mcp`:
`{application="hivemake-server"}` and `{application="hivemake-mcp"}`; narrow
by ticket UUID and time. For logging-enabled runners, query
`{application="hivemake-runner-HOSTNAME"}` (replace HOSTNAME), then filter JSON
`run_id` using the runner execution UUID from the ticket. Older revisions without
`runner/logging_setup.py` have console logging only. The pinned release still
requires the service environment above to enable Loki. Adapter stderr remains
intentionally discarded, and error
messages are reduced to codes/types to avoid leaking provider credentials.

On macOS, use `launchctl print "gui/$(id -u)/ai.hivemake.runner"` and
`tail -n 80 "$HOME/Library/Logs/hivemake-runner/runner.log"`. For Linux, start with:

```bash
systemctl --user status hivemake-runner.service --no-pager --full
journalctl --user -u hivemake-runner.service -n 80 --no-pager
```

If the user journal is empty, an authorized host administrator can try:

```bash
sudo journalctl _UID="$(id -u)" _SYSTEMD_USER_UNIT=hivemake-runner.service -n 80 --no-pager
```

Both journal queries returned no entries during the Vulcan installation even
though `systemctl status` showed startup lines. Empty journal output is not
proof of successful execution. Inspect stored failure metadata read-only:

```bash
"$HM_RUNNER_ROOT/.venv/bin/python" <<'PY'
import json
import os
import sqlite3
from pathlib import Path

path = Path(os.environ['HM_RUNNER_STATE']) / 'runs.sqlite3'
with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
    rows = db.execute('SELECT body FROM runs ORDER BY rowid DESC LIMIT 5').fetchall()
    for (body,) in rows:
        run = json.loads(body)
        fields = ('id', 'status', 'error', 'error_type', 'stop_reason')
        print(json.dumps({key: run.get(key) for key in fields}, indent=2))
    if not rows:
        print('No saved runs.')
PY
```

Do not paste whole transcripts, `runner.env`, provider credential files or
`.mcp.json` into tickets/chat. `runs.sqlite3` contains private prompts/results.

| Symptom | Check next |
| --- | --- |
| `adapter_error`, `RequestError` | Provider credentials in the actual service environment. Shell login success is insufficient. On Vulcan, adding `CLAUDE_CODE_OAUTH_TOKEN` and restarting fixed it; this is not the only possible cause. |
| `run_not_completed_or_truncated` in ticket notes | Read the runner's saved status/error fields. This is the dispatcher's summary, not the adapter's detailed diagnosis. |
| Caller waits after a failed execution | The ticket may remain open. Stop that client wait if needed, inspect the failed execution, and obtain consent before another production test. Do not keep filing duplicates. |
| `runner_ready` but absent/offline in HiveMake | Correct owner runner key, API origin, outbound connectivity and registration diagnostics. Do not substitute the agent MCP key. |
| Online but dispatch cannot reach runner | Correct Tailscale IP/port and narrowly scoped inbound access from the dispatch host. Registration alone does not prove inbound reachability. |
| Agent missing/unavailable | Marker schema, absolute root, symlinks, duplicate IDs, adapter executable, instruction-profile errors; allow discovery refresh time. |
| Wrong OS user | Service ownership, HOME and selected runner binding. Changing workspace does not switch users. |
| Dies after logout / absent after boot | Linux: linger and user unit enabled. macOS: GUI login session required; no startup before login. Confirm the selected Tailscale address is available. |
| `Address already in use` or lock failure | Another instance owns the port/state/socket. Allocate separate paths/port; do not delete its lock/state. |

## 9. Upgrade and stop safely

Ask the runner owner for a reviewed revision. Coordinate an idle window: stop
new dispatch by disabling autonomy for affected bindings, let active work finish,
and confirm no active runs before restarting. Back up configuration, credentials
and the **whole state directory while stopped**, with restrictive permissions.
Do not copy only the SQLite main file while WAL writes are active. These backups
contain secrets and transcripts; never publish them.

After confirming an idle window:

```bash
if [ "$(uname -s)" = Darwin ]; then
  launchctl bootout "gui/$(id -u)/ai.hivemake.runner"
else
  systemctl --user stop hivemake-runner.service
fi
git -C "$HM_RUNNER_ROOT" status --short
```

Do not overwrite a dirty checkout. Set `HM_RUNNER_REV` to the approved commit;
fetch and select it, reinstall the pinned dependencies, then start and inspect:

```bash
git -C "$HM_RUNNER_ROOT" fetch origin
git -C "$HM_RUNNER_ROOT" checkout --detach "$HM_RUNNER_REV"
hm_dependency_options=()
if [ -f "$HM_RUNNER_ROOT/git-overrides.txt" ]; then
  hm_dependency_options=(--override "$HM_RUNNER_ROOT/git-overrides.txt")
fi
"$(command -v uv)" pip install --python "$HM_RUNNER_ROOT/.venv/bin/python" "${hm_dependency_options[@]}" -r "$HM_RUNNER_ROOT/requirements.txt"
npm ci --prefix "$HM_RUNNER_ROOT/adapters" --ignore-scripts
if [ "$(uname -s)" = Darwin ]; then
  launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/ai.hivemake.runner.plist"
  launchctl print "gui/$(id -u)/ai.hivemake.runner"
  tail -n 80 "$HOME/Library/Logs/hivemake-runner/runner.log"
else
  systemctl --user start hivemake-runner.service
  systemctl --user status hivemake-runner.service --no-pager --full
fi
```

On Linux, run `systemctl --user daemon-reload` first if the unit changed.
On macOS, lint an edited plist before bootstrap; the wrapper/plist must still
point to the intended checkout and configuration. Restore intended
autonomy only when ready for real work. Rollback also requires a coordinated
idle window and a compatible prior revision/state format; do not blindly
overwrite newer durable state with an old backup.

To retire an instance, first disable dispatch/remove its bindings and finish
active work, then on Linux use
`systemctl --user disable --now hivemake-runner.service`.
On macOS, boot out the job and remove only its `ai.hivemake.runner.plist` after
confirming it is unloaded, so it will not return at next login.
Retain private state/backups according to the owner's policy. Do not disable
lingering globally if other user services rely on it.

## Installation handoff record

Return this information to the operator, **without secrets**:

- Host, OS user, workspace(s), local agent ID(s), harness.
- Runner revision, provider/adapter versions, dependency audit date/result.
- Runner UUID and display name; Tailscale IP/port and access restriction owner.
- Install/config/state/socket paths; unit or launchd label; service status and
  Linux linger/macOS GUI-session status.
- Owner-key label only; provider authentication method and whether its required
  environment was explicitly supplied to the service.
- HiveMake agent binding, intended autonomy, and old-poller disposition.
- MCP endpoint and whether actual worker tool access was tested.
- Logging mode, hostname-derived application label and passive startup-log
  visibility; no Loki passwords or private configuration contents.
- Specifically authorized acceptance ticket IDs/results and outstanding limits.

Do not report “fully tested” based on registration or adapter discovery alone.

## Optional unattended runner upgrades

**Linux/systemd only.** The current implementation calls `systemctl` and
`systemd-run` and verifies the user unit MainPID/EnvironmentFile. It does not
support launchd. On macOS omit `self_upgrade` from runner.yaml and use the
manual idle-window procedure above from a separate authorized session.

Install the [safe self-upgrade workflow](SELF_UPGRADE.md) and merge the admin
profile's upgrade exception if this account's admin agent should handle runner
upgrade tickets. This requires one-time owner setup; existing installations
without it need a separate admin session for that bootstrap. Subsequent scoped
upgrades use an independent systemd job and preserve the ticket until restart
verification, without requiring a new human approval for already-authorized work.
