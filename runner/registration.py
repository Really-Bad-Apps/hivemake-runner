"""Persist host identity and renew its owner-scoped registration lease."""

import asyncio
import json
import logging
import os
import socket
from dataclasses import asdict
from uuid import UUID, uuid4

import aiohttp

from .dispatch_auth import Lease
from .manager import RunnerError

logger = logging.getLogger(__name__)
OWNER_KEY_ENV = "HIVEMAKE_OWNER_API_KEY"


def identity(state_dir, display_name=None):
    path = state_dir / "identity.json"
    if path.exists():
        runner_id = str(UUID(json.loads(path.read_text())["id"]))
    else:
        runner_id = str(uuid4())
        temp = state_dir / "identity.tmp"
        with temp.open("w") as handle:
            os.chmod(temp, 0o600)
            json.dump({"id": runner_id}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
        fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return runner_id, display_name or socket.gethostname()


async def register_once(client, config, manager, runner_id, display_name, key):
    payload = {
        "id": runner_id,
        "display_name": display_name,
        "url": f"http://{config.listen_host}:{config.listen_port}",
        # Keep the registry inventory compatible with existing HiveMake servers.
        # Detailed runner-only configuration is available through proxy endpoints.
        "agents": [
            {key: value for key, value in agent.items() if key != "instruction_profile"}
            for agent in manager.list_agents()["agents"]
        ],
    }
    if manager.authenticated_dispatch:
        if not config.hivemake_url.startswith("https://"):
            raise ValueError("secure_registration_required")
        payload["signed_dispatch"] = True
    if manager.running_build_supported:
        payload["running_build"] = (
            asdict(manager.running_build) if manager.running_build is not None else None
        )
    async with client.post(
        config.hivemake_url + "/api/runners/register",
        json=payload,
        headers={"Authorization": "Bearer " + key},
        allow_redirects=False,
    ) as response:
        # Never log response bodies: reverse proxies can echo Authorization.
        if manager.authenticated_dispatch:
            if response.status != 200:
                manager.lease = None
                return response.status
            try:
                reply = await response.json()
                if reply["id"] != runner_id:
                    raise ValueError("wrong_runner")
                lease = Lease.parse(runner_id, reply["dispatch_lease"])
            except (ValueError, TypeError, KeyError, AttributeError, aiohttp.ContentTypeError):
                manager.lease = None
                return 403
            previous = manager.lease
            manager.lease = lease
            if not previous or previous.targets != lease.targets:
                await manager.refresh_async()
        if response.status == 200:
            try:
                if not manager.authenticated_dispatch:
                    reply = await response.json()
                manager.running_build_supported = (
                    isinstance(reply, dict) and reply.get("running_build_supported") is True
                )
            except (ValueError, aiohttp.ContentTypeError):
                # A proxy HTML/error page is not capability negotiation.
                # Preserve the last known mode until a valid JSON response.
                pass
        elif response.status == 422 and "running_build" in payload:
            # Only this precise strict-schema rejection permits compatibility
            # fallback. Other validation failures remain visible and unchanged.
            try:
                reply = await response.json()
                errors = reply.get("errors", {}).get("json", {})
                normalized_unknown = (
                    reply.get("error") == "validation_failed"
                    and reply.get("detail") == "running_build: Unknown field."
                )
                if normalized_unknown or errors == {"running_build": ["Unknown field."]}:
                    manager.running_build_supported = False
            except (ValueError, AttributeError, aiohttp.ContentTypeError):
                pass
        return response.status


async def wait_for_inventory(manager, timeout):
    try:
        await asyncio.wait_for(manager.inventory_changed.wait(), timeout)
    except TimeoutError:
        pass


async def heartbeat(config, manager, runner_id, display_name, key):
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as client:
        while True:
            manager.inventory_changed.clear()
            try:
                status = await register_once(client, config, manager, runner_id, display_name, key)
                manager.registered = status == 200
                if status != 200:
                    logger.warning(
                        "runner_registration_failed runner_id=%s display_name=%s status=%d",
                        runner_id,
                        display_name,
                        status,
                    )
            except (aiohttp.ClientError, TimeoutError, RunnerError, ValueError) as exc:
                manager.registered = False
                logger.warning(
                    "runner_registration_failed runner_id=%s display_name=%s type=%s",
                    runner_id,
                    display_name,
                    type(exc).__name__,
                )
            await wait_for_inventory(manager, 30)
