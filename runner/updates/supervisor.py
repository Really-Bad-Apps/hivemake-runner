"""Systemd service and shared local maintenance transport."""

import json
from pathlib import Path

import aiohttp

from .bundle import command
from .integrity import generation_path
from .models import Enrollment, UpdateError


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
        actual = await command(
            ["systemctl", "--user", "show", self.owner.service, "-p", "ExecStart", "--value"], 10
        )
        if f"argv[]={expected} ;" not in actual:
            raise UpdateError("service_binding_changed")

    async def recovery_anchor(self) -> Path:
        """Only the timer's loaded tick command can establish recovery support."""
        root = Path(self.owner.root)
        unit = "hivemake-update-" + self.owner.runner_id
        timer = await command(
            ["systemctl", "--user", "show", unit + ".timer", "-p", "ActiveState", "--value"], 10
        )
        properties = await command(
            [
                "systemctl",
                "--user",
                "show",
                unit + ".service",
                "-p",
                "WorkingDirectory",
                "-p",
                "ExecStart",
            ],
            10,
        )
        directories = [
            line.removeprefix("WorkingDirectory=")
            for line in properties.splitlines()
            if line.startswith("WorkingDirectory=")
        ]
        if timer.strip() != "active" or len(directories) != 1:
            raise UpdateError("policy_timer_unavailable")
        release = generation_path(root, Path(directories[0]).name)
        expected = (
            f"{release}/.venv/bin/python -B -E -m runner.updates.cli tick "
            f"--enrollment {root}/enrollment.json"
        )
        if str(release) != directories[0] or f"argv[]={expected} ;" not in properties:
            raise UpdateError("policy_timer_changed")
        return release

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
