"""Per-user launchd enrollment and recovery; never installs host files."""

import asyncio
import json
import os
import platform
import plistlib
import re
from pathlib import Path

from ..upgrade_state import atomic_write
from .bundle import command
from .integrity import generation_path
from .models import Enrollment, UpdateError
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
            loaded = plistlib.loads(
                (await command(["/bin/launchctl", "list", "-x", self.owner.service], 10)).encode()
            )
            if (
                loaded.get("ProgramArguments") != expected["ProgramArguments"]
                or loaded.get("Program", expected["ProgramArguments"][0])
                != expected["ProgramArguments"][0]
                or loaded.get("WorkingDirectory") != expected["WorkingDirectory"]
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
