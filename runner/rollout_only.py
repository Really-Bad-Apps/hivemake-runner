"""HM_ROLLOUT_ONLY — TEMPORARY. Remove after central rollout (Jason, 2026-12-31)."""

import asyncio
import hashlib
from dataclasses import replace
from typing import Any

from aiohttp import web

from . import admin_policy, local_policy, policy_setup
from .dispatch_auth import AUTHENTICATED, MANAGER
from .instructions import Instructions, PolicyText, load_instructions


def current(manager: Any, marker: str) -> Instructions:
    """Resolve the installed, active grant. Never restore a saved copy."""
    agent = manager.agents[marker]
    target = manager.lease.targets[marker]
    name = agent.instruction_profile
    build = manager.running_build
    if not build or build.channel != "stable" or (build.release_sequence or 0) < 16:
        raise ValueError("stable16_required")
    if name not in ("ticket-read-only", "ticket-workspace-agent", admin_policy.ADMIN):
        raise ValueError("missing_profile")
    if (
        agent.harness != target["harness"]
        or hashlib.sha256(agent.workspace.encode()).hexdigest() != target["workspace_sha256"]
        or (name == admin_policy.ADMIN) != (admin_policy.FIELD in target)
    ):
        raise ValueError("binding_changed")
    if name == admin_policy.ADMIN:
        sealed = local_policy.installed(manager, manager.config.auto_update, name)
        local = load_instructions(name, {name: PolicyText(sealed.text)})
        admin_policy.check_current(
            manager, target[admin_policy.FIELD], admin_policy.compose(local, "")
        )
        # HM_ROLLOUT_ONLY. Use the same reply filter on return to the host profile.
        return replace(local, private_limits=sealed.restrictions)
    limits = local_policy.limits(manager, name)
    local = load_instructions(name, manager.config.instruction_profiles)

    return replace(local, private_limits=limits)


async def inspect_local(request: web.Request) -> web.Response:
    manager = request.app[MANAGER]
    lease = request.get(AUTHENTICATED)
    marker = request.match_info["marker"]
    if not lease:
        return web.json_response({"error": "not_enrolled"}, status=403)
    try:
        await manager.refresh_async()
        agent = manager.agents[marker]
        if marker in lease.targets:
            local = await asyncio.to_thread(current, manager, marker)
            result = {"profile": local.profile, "sha256": local.sha256}
        elif policy_setup.read(manager.store.db):
            result = await asyncio.to_thread(policy_setup.evidence, manager, marker)
            result.update(
                harness=agent.harness,
                workspace_sha256=hashlib.sha256(agent.workspace.encode()).hexdigest(),
            )
        else:
            return web.json_response({"error": "not_enrolled"}, status=403)
        if (
            manager.lease != lease
            or not lease.fresh(request)
            or agent != manager.agents.get(marker)
        ):
            raise ValueError
        return web.json_response({**result, "busy": marker in manager.busy})
    except Exception:
        return web.json_response({"error": "local_unverified"}, status=409)
