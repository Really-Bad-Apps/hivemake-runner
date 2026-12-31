"""Keep unattended Codex commands inside its sandbox, whatever Codex is configured to do.

Codex ACP has no mode that refuses to leave the sandbox: its own modes ask, and either a
model or this runner would answer yes. It does offer Codex permission profiles as modes
and takes their approval policy from CODEX_CONFIG. So the runner defines a profile for
one session and passes it on the Codex command line, which outranks user and project
configuration. No Codex configuration file is read or changed here.

The adapter starts a single executable, so a small launcher adds those arguments. It also
starts a hidden thread to invent a session title from the ticket's text. That thread does
not use the profile, so an `allow` rule there would still skip the sandbox. A session that
already has a name gets no such thread, so the runner names it before the first prompt.
"""

import asyncio
import json
import os
import secrets
import shutil
import signal
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from acp.client.connection import ClientSideConnection
from acp.exceptions import RequestError

from . import codex_failure
from .codex_binary import CodexChoice, CodexVersion, adapter_package, read_version

# The oldest version the end-to-end tests ran against.
MINIMUM_VERSION = CodexVersion((0, 179, 0))
PROBE_TIMEOUT = 15.0
MAX_PROBE_OUTPUT = 4096
SHELL = "/bin/sh"
# Requests to leave the sandbox are refused at once. MCP tool approvals stay allowed and
# go to Codex's automatic reviewer.
APPROVAL_POLICY = {
    "granular": {
        "sandbox_approval": False,
        "rules": False,
        "skill_approval": False,
        "request_permissions": False,
        "mcp_elicitations": True,
    }
}
OWNED_SETTINGS = frozenset(
    {
        "approval_policy",
        "approvals_reviewer",
        "default_permissions",
        "permissions",
        "sandbox_mode",
        "sandbox_workspace_write",
    }
)
LAUNCHER = f"""#!{SHELL}
# Written by HiveMake Runner. Adds the runner's limits to the Codex app server. Codex would
# pass these variables on to the agent's commands, which have no use for the profile's name.
if [ "$1" = app-server ]; then
    set -- "$@" -c "$HIVEMAKE_CODEX_PROFILE" -c "$HIVEMAKE_CODEX_APPROVAL"
fi
set -- "$HIVEMAKE_CODEX_PATH" "$@"
unset HIVEMAKE_CODEX_PATH HIVEMAKE_CODEX_PROFILE HIVEMAKE_CODEX_APPROVAL INITIAL_AGENT_MODE
exec "$@"
"""


@dataclass(frozen=True)
class CodexLimits:
    codex: Path
    launcher: Path
    profile: str
    parent: str
    denied: tuple[Path, ...]

    @property
    def mode(self) -> str:
        return f"permission-profile:{self.profile}"

    def profile_setting(self) -> str:
        """A denied path matters beyond its content: with one, Codex no longer lets
        `allow` rules in ~/.codex/rules or a project skip the sandbox."""
        paths = ",".join(f'{toml_string(str(path))}="deny"' for path in self.denied)
        return (
            f"permissions.{self.profile}={{extends={toml_string(self.parent)},"
            f"filesystem={{{paths}}},network={{enabled=false}}}}"
        )

    def environment(self) -> dict[str, str]:
        config = {**owner_settings(), "approval_policy": APPROVAL_POLICY}
        config["approvals_reviewer"] = "auto_review"
        return {
            "CODEX_PATH": str(self.launcher),
            "CODEX_CONFIG": json.dumps(config),
            "INITIAL_AGENT_MODE": self.mode,
            "HIVEMAKE_CODEX_PATH": str(self.codex),
            "HIVEMAKE_CODEX_PROFILE": self.profile_setting(),
            "HIVEMAKE_CODEX_APPROVAL": approval_setting(),
        }


def toml_string(text: str) -> str:
    """JSON escapes are valid in TOML strings once characters outside ASCII stay as they are."""
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def approval_setting() -> str:
    flags = ",".join(
        f"{name}={str(value).lower()}" for name, value in APPROVAL_POLICY["granular"].items()
    )
    return f"approval_policy={{granular={{{flags}}}}}"


def unavailable(message: str) -> codex_failure.CodexFailure:
    return codex_failure.CodexFailure(
        codex_failure.SANDBOX_UNAVAILABLE, codex_failure.sanitized(message)
    )


def owner_settings() -> dict[str, object]:
    """Keep the service's other CODEX_CONFIG settings, but none that decide access."""
    try:
        config = json.loads(os.environ.get("CODEX_CONFIG") or "{}")
    except ValueError:
        config = None
    if not isinstance(config, dict):
        raise unavailable("CODEX_CONFIG is not a JSON object")
    return {
        name: value for name, value in config.items() if name.split(".")[0] not in OWNED_SETTINGS
    }


def write_launcher(state_dir: Path) -> Path:
    """Sessions share one unchanging file, replaced as a whole so none sees half of it."""
    path = state_dir / "codex-launcher"
    draft = state_dir / f".codex-launcher-{secrets.token_hex(8)}"
    try:
        draft.write_text(LAUNCHER)
        draft.chmod(0o700)
        draft.replace(path)
    except OSError as exc:
        raise unavailable(f"The Codex launcher could not be written: {type(exc).__name__}") from exc
    finally:
        draft.unlink(missing_ok=True)
    return path


async def identify(choice: CodexChoice, command: tuple[str, ...]) -> CodexChoice:
    """Name the exact Codex the adapter would run, and its version."""
    version = choice.version
    if choice.source == "owner":
        found = shutil.which(os.environ["CODEX_PATH"])
        path = Path(found).absolute() if found else None
        if path is not None:
            with suppress(OSError, TimeoutError):
                version = await read_version(path)
    elif choice.source == "bundled":
        package = adapter_package(command)
        path = package / "bin/codex.js" if package else None
    else:
        path = choice.path
    return replace(choice, version=version, path=path)


def supported(choice: CodexChoice) -> Path:
    """Require an executable Codex of a version known to enforce the limits."""
    if choice.path is None or not os.access(choice.path, os.X_OK):
        raise unavailable("The runner could not tell which Codex the adapter would run")
    if choice.version is None or MINIMUM_VERSION.newer_than(choice.version):
        raise codex_failure.CodexFailure(
            codex_failure.VERSION_UNSUPPORTED, f"{MINIMUM_VERSION} or newer is required"
        )
    return choice.path


async def stop_group(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with suppress(TimeoutError):
        async with asyncio.timeout(1):
            while await process.stdout.read(MAX_PROBE_OUTPUT):
                pass
            await process.wait()


async def probe(limits: CodexLimits, workspace: Path, environment: dict[str, str]) -> None:
    """Start one harmless command in the session's own sandbox before any model turn."""
    process = await asyncio.create_subprocess_exec(
        str(limits.codex), "sandbox",
        "-c", limits.profile_setting(),
        "-P", limits.profile,
        "--", SHELL, "-c", ":",
        cwd=workspace,
        env=environment,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    output = b""
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            while chunk := await process.stdout.read(MAX_PROBE_OUTPUT):
                output = (output + chunk)[-MAX_PROBE_OUTPUT:]
            status = await process.wait()
    except TimeoutError:
        raise unavailable("The sandbox check did not finish") from None
    finally:
        await stop_group(process)
    if status != 0:
        lines = output.decode(errors="replace").strip().splitlines()
        raise unavailable(lines[-1] if lines else f"The sandbox check exited with {status}")


def prepare(choice: CodexChoice, state_dir: Path | None) -> CodexLimits:
    if state_dir is None:
        raise unavailable("The runner has no state directory for the Codex launcher")
    codex = supported(choice)
    key = Path.home() / ".config/hivemake-runner/runner.env"
    read_only = os.environ.get("INITIAL_AGENT_MODE") == "read-only"
    return CodexLimits(
        codex=codex,
        launcher=write_launcher(state_dir),
        # A project could widen a profile whose name it knew: Codex merges the two.
        profile=f"hivemake-{secrets.token_hex(8)}",
        parent=":read-only" if read_only else ":workspace",
        # Resolved, because the sandbox does not start with a symlink among these.
        denied=(state_dir.resolve(), key.resolve()),
    )


def verify_mode(limits: CodexLimits, current_mode: str | None) -> None:
    """The adapter silently uses its own asking mode when it does not know the profile."""
    if current_mode != limits.mode:
        raise unavailable("Codex did not apply the runner's permission profile")


async def name_session(connection: ClientSideConnection, session_id: str, agent_id: str) -> None:
    """Keep the adapter from starting its title thread, which the limits do not cover."""
    request = {"sessionId": session_id, "title": f"HiveMake run for {agent_id}"}
    try:
        # A standard ACP request that the pinned Python client has no method for yet.
        await connection._conn.send_request("session/set_title", request)
    except RequestError as exc:
        raise unavailable(f"The Codex session could not be named: {exc}") from exc


def approves(request_meta: dict[str, object]) -> bool:
    """Only MCP tool calls may still be approved; the adapter marks those and nothing else."""
    return request_meta.get("is_mcp_tool_approval") is True
