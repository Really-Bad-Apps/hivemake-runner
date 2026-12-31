"""Choose which Codex the ACP adapter runs: the newer of the installed and bundled copies.

The model is configured for the Codex the owner installed and keeps up to date. The
adapter's bundled copy can be too old for that model, so it is only the fallback. The
choice is made per session: a Codex update applies to the next session without a restart.
The runner never installs or downloads Codex.
"""

import asyncio
import grp
import json
import logging
import os
import pwd
import re
import shutil
import signal
import stat
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

VERSION_TIMEOUT = 5.0
MAX_VERSION_OUTPUT = 4096
MAX_LINKS = 40
SYSTEM_FOLDERS = (Path("/opt/homebrew/bin"), Path("/usr/local/bin"))
VERSION = re.compile(
    r"codex-cli (?P<number>\d+\.\d+\.\d+)(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?"
)
# Codex ACP 2.1.1 always used this preset. Later versions otherwise take the session's
# access from Codex configuration, which a project can widen.
DEFAULT_MODE = "agent"
WORKSPACE_ACCESS = {
    "writable_roots": [],
    "network_access": False,
    "exclude_tmpdir_env_var": False,
    "exclude_slash_tmp": False,
}


class UnsafePath(ValueError):
    pass


@dataclass(frozen=True)
class CodexVersion:
    number: tuple[int, ...]
    prerelease: str = ""

    @classmethod
    def parse(cls, text: str) -> "CodexVersion | None":
        match = VERSION.fullmatch(text.strip())
        if match is None:
            return None
        number = tuple(int(part) for part in match["number"].split("."))
        return cls(number, match["pre"] or "")

    def newer_than(self, other: "CodexVersion") -> bool:
        return self._precedence() > other._precedence()

    def _precedence(self) -> tuple:
        """Semantic version order: a prerelease sorts before its release."""
        identifiers = []
        for part in self.prerelease.split(".") if self.prerelease else ():
            identifiers.append((0, int(part), "") if part.isdigit() else (1, 0, part))
        return (self.number, not self.prerelease, tuple(identifiers))

    def __str__(self) -> str:
        text = ".".join(str(part) for part in self.number)
        return f"{text}-{self.prerelease}" if self.prerelease else text


@dataclass(frozen=True)
class CodexChoice:
    """source is owner, installed, bundled or adapter; path is set only for installed."""

    source: str
    version: CodexVersion | None = None
    path: Path | None = None


def private_group(gid: int) -> bool:
    """Whether group write access adds nobody beyond this account and administrators."""
    if gid == 0 or (sys.platform == "darwin" and gid == 80):
        return True
    account = pwd.getpwuid(os.geteuid())
    if gid != account.pw_gid:
        return False
    try:
        group = grp.getgrgid(gid)
    except KeyError:
        return False
    if group.gr_name != account.pw_name or set(group.gr_mem) - {account.pw_name}:
        return False
    return all(user.pw_uid == account.pw_uid for user in pwd.getpwall() if user.pw_gid == gid)


def check_owned(info: os.stat_result) -> None:
    if info.st_uid not in (0, os.geteuid()):
        raise UnsafePath("unexpected_owner")
    if stat.S_ISLNK(info.st_mode) or (
        stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_ISVTX
    ):
        # Link modes mean nothing, and only an entry's owner can replace it in a sticky folder.
        return
    if info.st_mode & stat.S_IWOTH:
        raise UnsafePath("writable_by_others")
    if info.st_mode & stat.S_IWGRP and not private_group(info.st_gid):
        raise UnsafePath("writable_by_group")


def trusted_executable(path: Path, workspace: Path) -> Path:
    """Resolve every link, refusing any step another account or the workspace controls."""
    if not path.is_absolute():
        raise UnsafePath("relative_path")
    workspaces = {Path(os.path.abspath(workspace)), workspace.resolve()}
    identity = workspace.stat()
    pending = list(path.parts[1:])
    current = Path("/")
    links = 0
    while pending:
        check_owned(current.stat())
        part = pending.pop(0)
        if part == "..":
            current = current.parent
            continue
        step = current / part
        if any(step.is_relative_to(root) for root in workspaces):
            raise UnsafePath("inside_workspace")
        info = step.lstat()
        if os.path.samestat(info, identity):
            # The same folder under another spelling, as on a case-insensitive disk.
            raise UnsafePath("inside_workspace")
        check_owned(info)
        if not stat.S_ISLNK(info.st_mode):
            current = step
            continue
        links += 1
        if links > MAX_LINKS:
            raise UnsafePath("too_many_links")
        target = Path(os.readlink(step))
        if target.is_absolute():
            current = Path("/")
            pending = list(target.parts[1:]) + pending
        else:
            pending = list(target.parts) + pending
    info = current.stat()
    check_owned(info)
    if not stat.S_ISREG(info.st_mode) or not os.access(current, os.X_OK):
        raise UnsafePath("not_executable")
    return current


def installed_candidates() -> list[Path]:
    """Service managers usually omit ~/.local/bin, so also look where Codex installs itself."""
    home = Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    folders = [Path(entry) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    folders += [
        home / ".local/bin",
        codex_home / "packages/standalone/current/bin",
        home / ".npm-global/bin",
        *SYSTEM_FOLDERS,
    ]
    # The adapter's own node_modules/.bin holds the bundled copy, not an installed one.
    return [
        folder / "codex"
        for folder in dict.fromkeys(folders)
        if folder.is_absolute() and folder.parts[-2:] != ("node_modules", ".bin")
    ]


async def read_version(path: Path) -> CodexVersion | None:
    """Run --version with a deadline and without the service's credentials."""
    process = await asyncio.create_subprocess_exec(
        str(path),
        "--version",
        cwd="/",
        env={"PATH": os.environ.get("PATH", os.defpath), "HOME": str(Path.home())},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(VERSION_TIMEOUT):
            output = b""
            while chunk := await process.stdout.read(MAX_VERSION_OUTPUT):
                output += chunk
                if len(output) > MAX_VERSION_OUTPUT:
                    return None
            if await process.wait() != 0:
                return None
    finally:
        # Also stops children the binary left behind.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        # A full stdout pipe pauses asyncio reads. Even after SIGKILL, wait()
        # can then block on pipe closure. Discard buffered output in chunks,
        # bounding cleanup in case an escaped descendant still holds the pipe.
        async with asyncio.timeout(1):
            while await process.stdout.read(MAX_VERSION_OUTPUT):
                pass
            await process.wait()
    return CodexVersion.parse(output.decode(errors="replace"))


async def inspect_installed(candidate: Path, workspace: Path) -> CodexChoice | None:
    try:
        path = trusted_executable(candidate, workspace)
        version = await read_version(path)
        reason = "unreadable_version"
    except (FileNotFoundError, NotADirectoryError):
        return None
    except UnsafePath as exc:
        version, reason = None, str(exc)
    except (OSError, TimeoutError) as exc:
        version, reason = None, type(exc).__name__
    if version is None:
        log.warning("codex_install_ignored reason=%s", reason, extra={"reason": reason})
        return None
    return CodexChoice("installed", version, path)


def adapter_package(command: tuple[str, ...]) -> Path | None:
    """Find the @openai/codex package the adapter would load."""
    executable = shutil.which(command[0])
    if executable is None:
        return None
    for folder in Path(executable).resolve().parents:
        package = folder / "node_modules/@openai/codex"
        if (package / "package.json").is_file():
            return package
    return None


def bundled_version(command: tuple[str, ...]) -> CodexVersion | None:
    """Read the version of the @openai/codex package the adapter would load."""
    package = adapter_package(command)
    if package is None:
        return None
    try:
        version = json.loads((package / "package.json").read_text())["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return CodexVersion.parse(f"codex-cli {version}")


async def choose_codex(command: tuple[str, ...], workspace: Path) -> CodexChoice:
    if os.environ.get("CODEX_PATH"):
        return CodexChoice("owner")
    bundled = bundled_version(command)
    if bundled is None:
        # A custom adapter without a readable bundled copy decides for itself.
        return CodexChoice("adapter")
    checks = [inspect_installed(path, workspace) for path in installed_candidates()]
    best = CodexChoice("bundled", bundled)
    for choice in await asyncio.gather(*checks):
        if choice and choice.version.newer_than(best.version):
            best = choice
    return best


def pinned_config(owner_config: str | None) -> str | None:
    """Keep project configuration from widening workspace access; owner values win."""
    try:
        config = json.loads(owner_config) if owner_config else {}
    except ValueError:
        return owner_config
    if not isinstance(config, dict):
        return owner_config
    for key in config:
        if key.split(".")[0] == "sandbox_workspace_write":
            return owner_config
    return json.dumps({**config, "sandbox_workspace_write": WORKSPACE_ACCESS})


def adapter_environment(choice: CodexChoice) -> dict[str, str]:
    environment = {"INITIAL_AGENT_MODE": os.environ.get("INITIAL_AGENT_MODE") or DEFAULT_MODE}
    config = pinned_config(os.environ.get("CODEX_CONFIG"))
    if config is not None:
        environment["CODEX_CONFIG"] = config
    if choice.path is not None:
        environment["CODEX_PATH"] = str(choice.path)
    return environment


async def select_codex(command: tuple[str, ...], workspace: Path) -> CodexChoice:
    """Never fail a session over selection: the adapter's own copy remains usable."""
    try:
        choice = await choose_codex(command, workspace)
    except Exception as exc:
        log.warning("codex_selection_failed type=%s", type(exc).__name__)
        choice = CodexChoice("adapter")
    version = str(choice.version or "unknown")
    log.info(
        "codex_selected source=%s version=%s",
        choice.source,
        version,
        extra={"codex_source": choice.source, "codex_version": version},
    )
    return choice
