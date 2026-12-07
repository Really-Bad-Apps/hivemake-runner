"""Independent, idempotent generation switch and recovery (no model involved)."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import aiohttp

from .bundle import command, validate_owner
from .integrity import generation_path, verify_generation
from .models import ACTIVE, Enrollment, Receipt, Transaction, UpdateError
from .state import current, emit, save, schedule, switch, transaction

STARTUP_SECONDS = 120
DRAIN_SECONDS = 300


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


class Engine:
    def __init__(self, owner: Enrollment, supervisor: Supervisor | None = None) -> None:
        self.owner = owner
        self.root = Path(owner.root)
        self.supervisor = supervisor or Supervisor(owner)

    def record(self, intent: Transaction) -> None:
        save(self.root / "transaction.json", intent)

    def receipt(self, intent: Transaction) -> None:
        selected = current(self.root)
        metadata = json.loads((self.root / "releases" / selected / "generation.json").read_text())
        emit(
            self.owner,
            Receipt(
                self.owner.runner_id,
                intent.candidate,
                intent.phase,
                intent.reason,
                0,
                intent.previous,
                metadata["policy_hashes"],
            ),
        )

    def validate_status(self, status: dict) -> None:
        if status["runner_id"] != self.owner.runner_id:
            raise UpdateError("service_identity_mismatch")

    async def drain(self, intent: Transaction) -> None:
        async with asyncio.timeout(DRAIN_SECONDS):
            while True:
                status = await self.supervisor.status(intent.id)
                self.validate_status(status)
                if status["idle"]:
                    if status["generation"].get("release") != intent.previous:
                        raise UpdateError("service_generation_mismatch")
                    if str(status["pid"]) != await self.supervisor.pid():
                        raise UpdateError("service_identity_mismatch")
                    if status["agents"]["errors"] or not status["agents"]["agents"]:
                        raise UpdateError("existing_runner_unhealthy")
                    if not all(agent["ready"] for agent in status["agents"]["agents"]):
                        raise UpdateError("existing_runner_unhealthy")
                    intent.before_boot = status["boot_id"]
                    intent.inventory = status["agents"]["agents"]
                    self.record(intent)
                    return
                await asyncio.sleep(2)

    async def verify(self, intent: Transaction, generation: str) -> None:
        metadata = json.loads((self.root / "releases" / generation / "generation.json").read_text())
        async with asyncio.timeout(STARTUP_SECONDS):
            while True:
                try:
                    status = await self.supervisor.status()
                    self.validate_status(status)
                    if (
                        status["boot_id"] != intent.before_boot
                        and status["generation"] == metadata
                        and status["maintenance"]
                        and status["idle"]
                        and status["agents"]["agents"] == intent.inventory
                        and not status["agents"]["errors"]
                        and str(status["pid"]) == await self.supervisor.pid()
                    ):
                        return
                except (aiohttp.ClientError, TimeoutError, OSError, KeyError):
                    pass
                await asyncio.sleep(1)

    async def apply(self, candidate: str) -> None:
        validate_owner(self.owner)
        metadata = verify_generation(generation_path(self.root, candidate), self.owner)
        if metadata["state_format"] != 1:
            raise UpdateError("candidate_incompatible")
        existing = transaction(self.root)
        if existing and existing.phase in ACTIVE:
            await self.recover()
            return
        previous = current(self.root)
        if candidate == previous:
            return
        verify_generation(generation_path(self.root, previous), self.owner)
        intent = Transaction(str(uuid4()), previous, candidate, self.owner.authority_hash())
        self.record(intent)  # admission closes before final idle observation
        try:
            await self.supervisor.binding()
            await self.drain(intent)
            validate_owner(self.owner)
            latest = Enrollment.load(self.root / "enrollment.json")
            if latest != self.owner:
                raise UpdateError("owner_changed")
            await self.supervisor.binding()
            intent.phase = "stopping"
            self.record(intent)  # recovery can safely repeat stop even after an ambiguous reply
            await self.supervisor.service("stop")
            switch(self.root, candidate)
            intent.phase = "switched"
            self.record(intent)
            await self.supervisor.service("start")
            intent.phase = "verifying"
            self.record(intent)
            await self.verify(intent, candidate)
            validate_owner(self.owner)
            if Enrollment.load(self.root / "enrollment.json").authority_hash() != intent.authority:
                raise UpdateError("authority_changed_during_update")
        except Exception as exc:
            await self.failed(intent, exc)
            return
        # Once success is durable, a receipt failure must never undo that success.
        intent.phase = "committed"
        self.record(intent)
        self.receipt(intent)

    async def failed(self, intent: Transaction, exc: Exception) -> None:
        intent.reason = str(exc) if isinstance(exc, UpdateError) else type(exc).__name__
        if intent.phase == "draining":
            intent.phase = (
                "deferred"
                if isinstance(exc, TimeoutError) or intent.reason == "owner_changed"
                else "blocked"
            )
            self.record(intent)
            self.receipt(intent)
            return
        await self.restore(intent)

    async def restore(self, intent: Transaction) -> None:
        if Enrollment.load(self.root / "enrollment.json").authority_hash() != intent.authority:
            intent.phase, intent.reason = "needs_attention", "authority_changed_during_update"
            self.record(intent)
            self.receipt(intent)
            return
        intent.phase = "restoring"
        self.record(intent)
        try:
            validate_owner(self.owner)
            verify_generation(generation_path(self.root, intent.previous), self.owner)
            await self.supervisor.binding()
            await self.supervisor.service("stop")
            switch(self.root, intent.previous)
            await self.supervisor.service("start")
            await self.verify(intent, intent.previous)
        except Exception:
            intent.phase, intent.reason = "needs_attention", "rollback_failed"
            self.record(intent)
            self.receipt(intent)
            return
        try:
            state = schedule(self.root)
            if intent.candidate not in state.quarantined:
                state.quarantined.append(intent.candidate)
            save(self.root / "schedule.json", state)
        except (OSError, ValueError, TypeError):
            intent.phase, intent.reason = "needs_attention", "rollback_state_persistence_failed"
            self.record(intent)
            self.receipt(intent)
            return
        intent.phase = "rolled_back"
        self.record(intent)
        self.receipt(intent)

    async def recover(self) -> None:
        intent = transaction(self.root)
        if intent is None or intent.phase not in ACTIVE:
            return
        if intent.phase == "needs_attention":
            return  # bounded recovery exhausted; keep admission closed, no restart loop
        if intent.authority != self.owner.authority_hash():
            intent.phase, intent.reason = "needs_attention", "authority_changed_during_update"
            self.record(intent)
            self.receipt(intent)
            return
        if intent.phase == "draining":
            # No stop intent was published. Release admission and retry on the normal schedule.
            intent.phase, intent.reason = "deferred", "worker_interrupted_before_stop"
            self.record(intent)
            self.receipt(intent)
            return
        # Recovery never needs a healthy candidate; previous generation is retained.
        intent.reason = "worker_interrupted"
        await self.restore(intent)
