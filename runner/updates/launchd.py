"""Per-user launchd enrollment and recovery; never installs host files."""

import asyncio
import json
import os
import platform
import plistlib
import re
from dataclasses import dataclass
from pathlib import Path

from ..upgrade_state import atomic_write
from .bundle import command
from .integrity import generation_path, verify_generation
from .models import ACTIVE, Enrollment, UpdateError
from .state import current, installation_lock, transaction
from .supervisor import Supervisor


def arguments(owner: Enrollment, bootstrap: Path, action: str) -> list[str]:
    return [
        str(bootstrap / ".venv/bin/python"),
        "-B",
        "-E",
        "-m",
        "runner.updates.cli",
        action,
        "--enrollment",
        str(Path(owner.root) / "enrollment.json"),
    ]


def definition(owner: Enrollment, bootstrap: Path, action: str) -> dict:
    result = {
        "Label": owner.service if action == "launch" else "ai.hivemake.update." + owner.runner_id,
        "ProgramArguments": arguments(owner, bootstrap, action),
        "WorkingDirectory": str(bootstrap),
        "StandardOutPath": str(Path(owner.root) / "logs" / (action + ".stdout.log")),
        "StandardErrorPath": str(Path(owner.root) / "logs" / (action + ".stderr.log")),
        "Umask": 63,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PYTHONDONTWRITEBYTECODE": "1"},
    }
    if action == "launch":
        result.update(KeepAlive={"SuccessfulExit": False}, ThrottleInterval=10, ExitTimeOut=30)
    else:
        result["StartInterval"] = 60
    return result


def prepare_units(owner: Enrollment, bootstrap: Path) -> None:
    logs = Path(owner.root) / "logs"
    logs.mkdir(mode=0o700, exist_ok=True)
    if logs.is_symlink() or logs.stat().st_uid != owner.uid:
        raise UpdateError("invalid_log_directory")
    logs.chmod(0o700)
    for action in ("launch", "tick"):
        for stream in ("stdout", "stderr"):
            path = logs / f"{action}.{stream}.log"
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
    directory = Path(owner.root) / "units"
    directory.mkdir(mode=0o700, exist_ok=True)
    for action in ("launch", "tick"):
        data = definition(owner, bootstrap, action)
        atomic_write(directory / (data["Label"] + ".plist"), plistlib.dumps(data).decode())


def prepare_recovery_unit(owner: Enrollment) -> Path:
    """Prepare (never install) a fixed recovery timer anchor after owner repair."""
    root = Path(owner.root)
    with installation_lock(owner):
        intent = transaction(root)
        if intent and intent.phase in ACTIVE:
            raise UpdateError("repair_transaction_incomplete")
        release = generation_path(root, current(root))
        metadata = verify_generation(release, owner)
        tooling = json.loads((Path(__file__).resolve().parents[2] / "source.json").read_text())
        if metadata["revision"] != tooling.get("revision"):
            raise UpdateError("repair_not_activated")
        directory = root / "units"
        if directory.is_symlink() or directory.stat().st_uid != owner.uid:
            raise UpdateError("invalid_units_directory")
        definition_data = definition(owner, release, "tick")
        path = directory / (definition_data["Label"] + ".plist")
        atomic_write(path, plistlib.dumps(definition_data).decode())
        return path


def load_environment(owner: Enrollment) -> None:
    """Literal KEY=VALUE semantics; no shell evaluation or shell startup files."""
    if owner.supervisor != "launchd" or owner.environment is None:
        return
    values = {}
    for line in Path(owner.environment).read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or "\x00" in value:
            raise UpdateError("invalid_environment_file")
        values[key] = value
    os.environ.update(values)


@dataclass(frozen=True)
class LoadedBinding:
    path: str
    program: str
    arguments: list[str]
    working_directory: str


def loaded_binding(output: str, target: str) -> LoadedBinding:
    """Read only known top-level print fields; unknown/ambiguous layouts fail closed.

    launchctl print is diagnostic text, not a stable API. Never fall back to the
    disk plist alone if its loaded-service representation changes.
    """
    lines = output.strip().splitlines()
    if not lines or lines[0].strip() != target + " = {":
        raise UpdateError("launchd_binding_output_unrecognized")
    fields: dict[str, str | list[str]] = {}
    depth = 1
    in_arguments = False
    for line in lines[1:]:
        value = line.strip()
        if not value:
            continue
        if depth == 0:
            raise UpdateError("launchd_binding_output_unrecognized")
        if value == "}":
            depth -= 1
            in_arguments = False
            continue
        if depth == 1:
            key, separator, content = value.partition(" = ")
            if key in {"path", "program", "working directory", "arguments"}:
                if not separator or key in fields:
                    raise UpdateError("launchd_binding_output_unrecognized")
                if key == "arguments":
                    if content != "{":
                        raise UpdateError("launchd_binding_output_unrecognized")
                    fields[key] = []
                    in_arguments = True
                else:
                    fields[key] = content
        elif in_arguments:
            if depth != 2 or value.endswith("{"):
                raise UpdateError("launchd_binding_output_unrecognized")
            arguments = fields["arguments"]
            if not isinstance(arguments, list):
                raise UpdateError("launchd_binding_output_unrecognized")
            arguments.append(value)
        if value.endswith("{"):
            depth += 1
    if depth != 0 or set(fields) != {"path", "program", "working directory", "arguments"}:
        raise UpdateError("launchd_binding_output_unrecognized")
    return LoadedBinding(
        path=str(fields["path"]),
        program=str(fields["program"]),
        arguments=list(fields["arguments"]),
        working_directory=str(fields["working directory"]),
    )


class LaunchdSupervisor(Supervisor):
    @property
    def domain(self) -> str:
        if platform.system() != "Darwin" or os.getuid() != self.owner.uid:
            raise UpdateError("launchd_account_or_platform_mismatch")
        return f"gui/{self.owner.uid}"

    async def jobs(self) -> dict[str, str]:
        # The legacy three-column interface is documented; print is explicitly not an API.
        await command(["/bin/launchctl", "print", self.domain], 10)
        output = await command(["/bin/launchctl", "list"], 10)
        result = {}
        for line in output.splitlines():
            columns = line.split()
            if columns == ["PID", "Status", "Label"]:
                continue
            if len(columns) != 3 or not re.fullmatch(r"-|[0-9]+", columns[0]):
                raise UpdateError("launchd_list_unrecognized")
            if columns[2] in result:
                raise UpdateError("launchd_duplicate_label")
            result[columns[2]] = columns[0]
        return result

    async def pid(self) -> str:
        value = (await self.jobs()).get(self.owner.service, "-")
        return "0" if value == "-" else value

    async def recovery_anchor(self) -> Path:
        # A repaired launchd timer can point to a newer generation than the launcher.
        label = "ai.hivemake.update." + self.owner.runner_id
        target = self.domain + "/" + label
        loaded = loaded_binding(await command(["/bin/launchctl", "print", target], 10), target)
        release = generation_path(Path(self.owner.root), Path(loaded.working_directory).name)
        path = Path(self.owner.launchd_plist).with_name(label + ".plist")
        expected = definition(self.owner, release, "tick")
        if (
            loaded.path != str(path)
            or loaded.working_directory != str(release)
            or loaded.arguments != expected["ProgramArguments"]
            or loaded.program != loaded.arguments[0]
            or path.is_symlink()
            or path.stat().st_uid != self.owner.uid
            or path.stat().st_mode & 0o022
            or plistlib.loads(path.read_bytes()) != expected
        ):
            raise UpdateError("policy_timer_changed")
        return release

    async def binding(self) -> None:
        root = Path(self.owner.root)
        bootstrap = generation_path(
            root, json.loads((root / "bootstrap.json").read_text())["release"]
        )
        expected = definition(self.owner, bootstrap, "launch")
        path = Path(self.owner.launchd_plist)
        if path.is_symlink() or path.stat().st_uid != self.owner.uid or path.stat().st_mode & 0o022:
            raise UpdateError("service_binding_changed")
        legacy = dict(expected)
        legacy.pop("StandardOutPath")
        legacy.pop("StandardErrorPath")
        if plistlib.loads(path.read_bytes()) not in (expected, legacy):
            raise UpdateError("service_binding_changed")
        if self.owner.service in await self.jobs():
            target = self.domain + "/" + self.owner.service
            loaded = loaded_binding(await command(["/bin/launchctl", "print", target], 10), target)
            if (
                loaded.arguments != expected["ProgramArguments"]
                or loaded.program != expected["ProgramArguments"][0]
                or loaded.working_directory != expected["WorkingDirectory"]
                or loaded.path != str(path)
            ):
                raise UpdateError("service_binding_changed")

    async def service(self, action: str) -> str:
        await self.binding()
        jobs = await self.jobs()
        present = self.owner.service in jobs
        previous_pid = jobs.get(self.owner.service, "-")
        if action == "stop":
            if present:
                await command(
                    ["/bin/launchctl", "bootout", self.domain + "/" + self.owner.service], 40
                )
            async with asyncio.timeout(40):
                while self.owner.service in await self.jobs():
                    await asyncio.sleep(0.2)
                if previous_pid != "-":
                    while True:
                        try:
                            os.kill(int(previous_pid), 0)
                        except ProcessLookupError:
                            break
                        await asyncio.sleep(0.2)
        elif action == "start":
            if not present:
                await command(
                    ["/bin/launchctl", "bootstrap", self.domain, self.owner.launchd_plist], 40
                )
            await self.binding()
        else:
            raise UpdateError("unsupported_service_action")
        return ""
