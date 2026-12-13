"""Systemd service and shared local maintenance transport."""

import json
from pathlib import Path

import aiohttp

from .bundle import command
from .integrity import generation_path
from .models import Enrollment, UpdateError
from .systemd import Timer, parse_properties


class Supervisor:
    def __init__(self, owner: Enrollment) -> None:
        self.owner = owner

    async def service(self, action: str) -> str:
        return await command(["systemctl", "--user", action, self.owner.service], 40)

    async def binding(self) -> None:
        root = Path(self.owner.root)
        bootstrap_id = json.loads((root / "bootstrap.json").read_text())["release"]
        bootstrap = generation_path(root, bootstrap_id)
        expected = (
            f"{bootstrap}/.venv/bin/python -B -E -m runner.updates.cli launch "
            f"--enrollment {root}/enrollment.json"
        )
        fields = "ExecStart,WorkingDirectory"
        raw = await command(
            ["systemctl", "--user", "show", self.owner.service, "--all", "-p", fields], 10
        )
        try:
            values = parse_properties(raw, fields)
        except ValueError:
            raise UpdateError("service_binding_changed") from None
        actual = values["ExecStart"]
        if values["WorkingDirectory"] != str(bootstrap):
            raise UpdateError("service_binding_changed")
        if actual.count("argv[]=") != 1 or not actual.startswith(
            f"{{ path={bootstrap}/.venv/bin/python ; argv[]={expected} ; ignore_errors=no ;"
        ):
            raise UpdateError("service_binding_changed")

    async def recovery_anchor(self) -> Path:
        return (await Timer.inspect(self.owner)).release

    async def pid(self) -> str:
        return await command(
            ["systemctl", "--user", "show", self.owner.service, "-p", "MainPID", "--value"], 10
        )

    async def status(self, transaction_id: str | None = None) -> dict:
        timeout = aiohttp.ClientTimeout(total=5)
        connector = aiohttp.UnixConnector(path=self.owner.socket)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as client:
            arguments = {"json": {"transaction": transaction_id}} if transaction_id else {}
            method = "POST" if transaction_id else "GET"
            async with client.request(
                method, "http://localhost/update-maintenance", **arguments
            ) as response:
                response.raise_for_status()
                return await response.json()
