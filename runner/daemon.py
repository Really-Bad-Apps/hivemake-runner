"""Host daemon with a Unix socket and optional private-network listener."""

import argparse
import asyncio
import fcntl
import hashlib
import json
import logging
import os
import signal
import socket
import stat
from contextlib import suppress
from dataclasses import asdict
from functools import partial
from pathlib import Path

from aiohttp import web
from byteforge_loki_logging import flush_logging

from . import (
    admin_policy,
    project_keys,
    rollout_only,  # HM_ROLLOUT_ONLY — TEMPORARY. Remove after central rollout (Jason, 2026-12-31).
    upgrade_control,
)
from .build_info import capture_running_build
from .central import TicketHiveMismatch, admit, preview_admin
from .config import Config
from .dispatch_auth import AUTHENTICATED, MANAGER, authenticate
from .logging_setup import setup_logging
from .manager import Manager, RunnerError
from .registration import OWNER_KEY_ENV, heartbeat, identity
from .store import Store
from .updates import control as update_control
from .updates.state import receipt_snapshot
from .upgrade_state import UPGRADE_PROTOCOL
from .worker_control import current_run, reserve_deployment


@web.middleware
async def errors(request, handler):
    try:
        return await handler(request)
    except RunnerError as exc:
        return web.json_response({"error": exc.code}, status=exc.status)
    except TicketHiveMismatch:
        return web.json_response({"error": "ticket_hive_mismatch"}, status=400)
    except (ValueError, TypeError):
        return web.json_response({"error": "invalid_request"}, status=400)
    except web.HTTPException:
        raise
    except Exception as exc:
        logging.getLogger(__name__).error("request_failed type=%s", type(exc).__name__)
        return web.json_response({"error": "internal_error"}, status=500)


async def body(request, field, max_length):
    if request.content_type != "application/json":
        raise RunnerError("json_required", 415)
    data = await request.json()
    if not isinstance(data, dict) or set(data) != {field}:
        raise RunnerError("invalid_request")
    value = data[field]
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise RunnerError("invalid_request")
    return value


def create_control_app(manager: Manager) -> web.Application:
    app = web.Application(middlewares=[authenticate, errors], client_max_size=256 * 1024)
    app[MANAGER] = manager

    async def health(request):
        return web.json_response({"status": "ok"})

    async def agents(request):
        return web.json_response(manager.list_agents())

    async def refresh(request):
        return web.json_response(await manager.refresh_async())

    async def sessions(request):
        return web.json_response(
            manager.new_session(await body(request, "agent_id", 64)), status=201
        )

    async def session(request):
        sid = request.match_info["session_id"]
        if request.method == "DELETE":
            await manager.close_session(sid)
            return web.Response(status=204)
        return web.json_response(manager.get_session(sid))

    async def submit(request):
        result = manager.submit(
            request.match_info["session_id"], await body(request, "prompt", 65536)
        )
        return web.json_response(result, status=202)

    async def capability(request):
        lease = request.get(AUTHENTICATED)
        if not lease:
            raise RunnerError("signed_dispatch_required", 403)
        admin = request.path.endswith("/admin")
        if admin and not any(admin_policy.FIELD in t for t in lease.targets.values()):
            raise RunnerError("admin_import_required", 403)
        return web.json_response({"protocol": 2 if admin else 1, "enrollment": lease.enrollment})

    async def admin_preview(request: web.Request) -> web.Response:
        lease = request.get(AUTHENTICATED)
        if not lease or request.content_type != "application/json":
            raise RunnerError("signed_dispatch_required", 403)
        marker = request.match_info["marker"]
        target = lease.targets.get(marker, {})
        effective = await asyncio.to_thread(preview_admin, await request.read(), target, manager)
        if manager.lease != lease or not manager.lease.fresh(request):
            raise RunnerError("registration_changed", 503)
        return web.json_response({"effective_policy_sha256": effective})

    def check_binding(request: web.Request, run: dict) -> None:
        lease = request.get(AUTHENTICATED)
        admin = admin_policy.private_run(run)
        if not admin and "policy_binding" not in run:
            return
        receipt = run.get("receipt")
        meta = run.get("instructions")
        if (
            not isinstance(meta, dict)
            or (meta.get("profile") == admin_policy.ADMIN) != admin
            or not isinstance(receipt, dict)
            or receipt.get("execution_id") != run["id"]
            or meta.get("sha256") != receipt.get("effective_policy_sha256")
            or (
                lease
                and admin_policy.binding(lease, run["agent_id"], receipt)
                != run.get("admin_binding" if admin else "policy_binding")
            )
        ):
            raise RunnerError("execution_conflict", 409)

    def public_run(request: web.Request, run: dict) -> dict:
        # Only the signed dispatcher opting in receives the checked reply.
        reply = bool(request.get(AUTHENTICATED)) and request.query_string == "admin_reply=1"
        return admin_policy.status_only(run, reply=reply)

    async def central_execution(request: web.Request) -> web.Response:
        lease = request.get(AUTHENTICATED)
        if not lease or request.content_type != "application/json":
            raise RunnerError("signed_dispatch_required", 403)
        raw = await request.read()
        execution_id = request.match_info["execution_id"]
        # Recover the original receipt without reloading changed host policy.
        existing = manager.get_run_or_none(execution_id)
        if existing and (admin_policy.private_run(existing) or "policy_binding" in existing):
            check_binding(request, existing)
            receipt = existing["receipt"]
            if hashlib.sha256(raw).hexdigest() != receipt["request_sha256"] or (
                admin_policy.private_run(existing)
                # HM_ROLLOUT_ONLY — TEMPORARY. Match the signed local digest on replay.
                and (json.loads(raw).get("rollout_local_sha256") or json.loads(raw)["admin_effective_sha256"])
                != receipt["effective_policy_sha256"]
            ):
                raise RunnerError("execution_conflict", 409)
            return web.json_response(public_run(request, existing), status=202)
        await manager.refresh_async()
        if manager.lease != lease or not manager.lease.fresh(request):
            raise RunnerError("registration_changed", 503)
        agents = manager.agents
        admission = await asyncio.to_thread(
            admit, raw, execution_id, lease, agents, manager=manager
        )
        if (
            manager.lease != lease
            or not manager.lease.fresh(request)
            or manager.agents.get(admission.marker) != agents[admission.marker]
        ):
            raise RunnerError("registration_changed", 503)
        run = await manager.dispatch(
            execution_id, admission.marker, admission.prompt, admission=admission
        )
        return web.json_response(public_run(request, run), status=202)

    async def execution(request):
        if request.content_type != "application/json":
            raise RunnerError("json_required", 415)
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {"agent_id", "prompt"}:
            raise RunnerError("invalid_request")
        for field, limit in (("agent_id", 64), ("prompt", 65536)):
            if (
                not isinstance(data[field], str)
                or not data[field].strip()
                or len(data[field]) > limit
            ):
                raise RunnerError("invalid_request")
        result = await manager.dispatch(request.match_info["execution_id"], **data)
        return web.json_response(result, status=202)

    async def run(request: web.Request) -> web.Response:
        result = manager.get_run(request.match_info["run_id"])
        check_binding(request, result)
        return web.json_response(public_run(request, result))

    async def cancel(request):
        run_id = request.match_info["run_id"]
        check_binding(request, manager.get_run(run_id))
        return web.json_response(admin_policy.status_only(manager.cancel(run_id)), status=202)

    async def retired_terminal_reply(request: web.Request) -> web.Response:
        return web.json_response({"error": "terminal_replies_retired"}, status=410)

    async def maintenance(request: web.Request) -> web.Response:
        sock = request.transport.get_extra_info("socket")
        if sock is None or sock.family != socket.AF_UNIX:
            raise RunnerError("local_socket_required", 403)
        if request.method == "POST":
            plan = await upgrade_control.request_upgrade(
                manager, await request.json(), partial(current_run, manager, sock)
            )
            return web.json_response(asdict(plan), status=202)
        return web.json_response({
            "boot_id": manager.boot_id, "pid": os.getpid(),
            "upgrade_protocol": UPGRADE_PROTOCOL,
            "runner_id": manager.runner_id, "revision": manager.revision,
            "running_build": asdict(manager.running_build) if manager.running_build else None,
            "registered": manager.registered or not manager.config.hivemake_url,
            "idle": not manager.tasks and not manager.pending_results,
            "debug_local": os.environ.get("DEBUG_LOCAL", "true").lower() == "true",
            "agents": project_keys.declared_only(manager.discovery),
        })

    async def deployment(request: web.Request) -> web.Response:
        if request.can_read_body or request.query_string:
            raise RunnerError("unexpected_deployment_input")
        sock = request.transport.get_extra_info("socket")
        return web.json_response(reserve_deployment(manager, sock))

    async def update_maintenance(request: web.Request) -> web.Response:
        sock = request.transport.get_extra_info("socket")
        if sock is None or sock.family != socket.AF_UNIX:
            raise RunnerError("local_socket_required", 403)
        if request.method == "POST":
            return web.json_response(await update_control.reserve(manager, await request.json()))
        return web.json_response(update_control.snapshot(manager))

    async def update_status(request: web.Request) -> web.Response:
        root = manager.config.auto_update
        status = receipt_snapshot(root) if root else {"status": {"phase": "not_enrolled"}, "receipts": []}
        return web.json_response(status)

    app.add_routes(
        [
            # HM_ROLLOUT_ONLY — TEMPORARY. Remove after central rollout (Jason, 2026-12-31).
            web.get("/dispatch/v1/rollout-local/{marker}", rollout_only.inspect_local),
            web.get("/health", health),
            web.get("/dispatch/v1/capability", capability),
            web.get("/dispatch/v1/capability/admin", capability),
            web.get("/dispatch/v1/capability/cross-hive", capability),
            web.get("/dispatch/v1/capability/cross-hive/admin", capability),
            web.post("/dispatch/v1/admin-preview/{marker}", admin_preview),
            web.put("/dispatch/v1/executions/{execution_id}", central_execution),
            web.get("/updates", update_status),
            web.get("/update-maintenance", update_maintenance),
            web.post("/update-maintenance", update_maintenance),
            web.get("/maintenance", maintenance),
            web.post("/maintenance", maintenance),
            web.post("/deployment/reserve", deployment),
            web.put("/attachments/{attachment_id}", retired_terminal_reply),
            web.get("/attachments/{attachment_id}", retired_terminal_reply),
            web.delete("/attachments/{attachment_id}", retired_terminal_reply),
            web.put("/deliveries/{delivery_id}", retired_terminal_reply),
            web.get("/deliveries/{delivery_id}", retired_terminal_reply),
            web.put("/executions/{execution_id}", execution),
            web.get("/agents", agents),
            web.post("/agents/refresh", refresh),
            web.post("/sessions", sessions),
            web.get("/sessions/{session_id}", session),
            web.delete("/sessions/{session_id}", session),
            web.post("/sessions/{session_id}/runs", submit),
            web.get("/runs/{run_id}", run),
            web.post("/runs/{run_id}/cancel", cancel),
        ]
    )
    return app


async def serve(config, config_path: Path | None = None):
    # Remove the registration credential before creating any ACP subprocesses.
    owner_key = os.environ.pop(OWNER_KEY_ENV, "")
    if config.hivemake_url and not owner_key.startswith("hm_owner_"):
        raise ValueError("HIVEMAKE_OWNER_API_KEY is required for registration")
    os.umask(0o077)
    config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    config.socket.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A second daemon must not interrupt existing runs or unlink a live socket.
    with (
        (config.state_dir / "runner.lock").open("w") as lock,
        (config.socket.parent / "socket.lock").open("w") as socket_lock,
    ):
        for handle in (lock, socket_lock):
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if config.socket.exists() or config.socket.is_symlink():
            if not stat.S_ISSOCK(config.socket.lstat().st_mode):
                raise ValueError("Refusing to replace a non-socket path")
            config.socket.unlink()
        runner_id, display_name = identity(config.state_dir, config.display_name)
        registration_task = None
        discovery_task = None
        upgrade_task = None
        store = Store(config.state_dir / "runs.sqlite3")
        manager = Manager(config, store)
        manager.config_path = config_path
        manager.runner_id = runner_id
        manager.running_build = capture_running_build(Path(__file__).resolve().parents[1])
        manager.generation = update_control.load_generation(config_path)
        if config.auto_update and manager.generation:
            manager.revision = manager.generation["revision"]
            update_control.load_policy(manager)
        if config.self_upgrade:
            manager.revision = await upgrade_control.command([
                "git", "-C", str(Path(__file__).resolve().parents[1]), "rev-parse", "HEAD",
            ])
        server = web.AppRunner(create_control_app(manager), access_log=None)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        try:
            await server.setup()
            await web.UnixSite(server, str(config.socket)).start()
            os.chmod(config.socket, 0o600)
            if config.listen_host is not None:
                await web.TCPSite(server, config.listen_host, config.listen_port).start()
            logging.getLogger(__name__).info(
                "runner_ready runner_id=%s display_name=%s agents=%d",
                runner_id,
                display_name,
                len(manager.agents),
                extra={"runner_id": runner_id, "agent_count": len(manager.agents)},
            )
            discovery_task = asyncio.create_task(manager.periodic_discovery())
            if config.self_upgrade:
                upgrade_task = asyncio.create_task(upgrade_control.watch(manager))
            if config.hivemake_url:
                registration_task = asyncio.create_task(
                    heartbeat(config, manager, runner_id, display_name, owner_key)
                )
            await stop.wait()
        finally:
            for task in (discovery_task, registration_task, upgrade_task):
                if task:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
            manager.stopping = True
            await server.cleanup()
            await manager.shutdown()
            store.close()
            config.socket.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="HiveMake Runner host daemon")
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    setup_logging()
    try:
        asyncio.run(serve(Config.load(args.config), args.config.resolve()))
    except Exception as exc:
        logging.getLogger(__name__).error(
            "runner_failed", extra={"error_type": type(exc).__name__},
        )
        raise
    finally:
        logging.getLogger(__name__).info("runner_stopped")
        flush_logging(timeout=5.0)


if __name__ == "__main__":
    main()
