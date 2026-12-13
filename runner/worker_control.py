"""Bind a local maintenance request to an actual live ACP worker."""

import os
import select
import socket
import struct
import sys
from pathlib import Path
from typing import Any

from .manager import Manager, RunnerError
from .upgrade_control import active


def parent(pid: int) -> int:
    # comm can contain spaces and closing parentheses. Reject zombies too.
    record = Path(f"/proc/{pid}/stat").read_bytes()
    _, separator, tail = record.rpartition(b") ")
    fields = tail.split()
    if not separator or not record.startswith(f"{pid} (".encode()) or len(fields) < 2:
        raise RunnerError("worker_ancestry_unavailable", 403)
    if fields[0] in (b"Z", b"X", b"x"):
        raise RunnerError("worker_exited", 403)
    return int(fields[1])


def adapter_ancestor(pid: int) -> int:
    # A foreground tool may start a new POSIX session. Follow its actual
    # parents to a direct child of this daemon and recheck against reparenting.
    chain = []
    for _ in range(64):
        if pid <= 1 or pid == os.getpid():
            break
        ppid = parent(pid)
        chain.append((pid, ppid))
        if ppid == os.getpid():
            if all(parent(child) == owner for child, owner in reversed(chain)):
                return pid
            break
        pid = ppid
    raise RunnerError("worker_ancestry_unavailable", 403)


def peer_adapter(sock: socket.socket) -> int:
    # Pin the *connecting* process so PID recycling cannot identify a later
    # worker. A connection left open by an exited peer is never a credential.
    if sock is None or sock.family != socket.AF_UNIX or sys.platform != "linux":
        raise RunnerError("local_worker_required", 403)
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        pid, uid, _ = struct.unpack("iII", raw)
        if pid <= 0 or uid != os.geteuid():
            raise RunnerError("local_worker_required", 403)
        # Linux 6.5+, asm-generic/socket.h. Python 3.12 lacks the constant.
        fd = sock.getsockopt(socket.SOL_SOCKET, getattr(socket, "SO_PEERPIDFD", 77))
        try:
            adapter = adapter_ancestor(pid)
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            if poll.poll(0):
                raise RunnerError("worker_exited", 403)
            return adapter
        finally:
            os.close(fd)
    except (OSError, ValueError, struct.error):
        raise RunnerError("worker_identity_unavailable", 403) from None


def current_run(manager: Manager, sock: socket.socket) -> dict[str, Any]:
    adapter = peer_adapter(sock)
    for session in manager.sessions.values():
        runtime = session["runtime"]
        if not session.get("auto_close") or not session["valid"] or runtime is None:
            continue
        process = runtime.process
        if process is None or process.pid != adapter or process.returncode is not None:
            continue
        run_id = session["active_run"]
        run = manager.runs.get(run_id)
        agent = session["agent"]
        if (
            manager.stopping
            or runtime.closed
            or not run
            or run["status"] != "running"
            or run["id"] != run_id
            or run["session_id"] != session["id"]
            or manager.sessions.get(run["session_id"]) is not session
            or run["agent_id"] != agent.id
            or manager.busy.get(agent.id) != run_id
            or manager.agents.get(agent.id) != agent
            or run_id not in manager.tasks
            or manager.tasks[run_id].done()
            or manager.tasks[run_id].cancelling()
        ):
            break
        return run
    raise RunnerError("active_dispatch_worker_required", 403)


def reserve_deployment(manager: Manager, sock: socket.socket) -> dict[str, str]:
    """One event-loop operation. Only finalization of this run can release it."""
    run = current_run(manager, sock)
    agent = manager.sessions[run["session_id"]]["agent"]
    if agent.instruction_profile != "ticket-admin" or not manager.runner_id:
        raise RunnerError("deployment_admin_required", 403)
    if manager.deployment_run is not run and active(manager):
        raise RunnerError("maintenance_in_progress", 409)
    if (
        set(manager.tasks) != {run["id"]}
        or set(manager.runs) != {run["id"]}
        or manager.cancel_tasks
        or manager.pending_results
        or not manager.store.sole_running(run)
    ):
        raise RunnerError("runner_not_drained", 409)
    if manager.deployment_run is None:
        manager.deployment_run = run
        manager.inventory_changed.set()
    return {
        "runner_id": manager.runner_id,
        "boot_id": manager.boot_id,
        "run_id": run["id"],
        "session_id": run["session_id"],
        "agent_id": run["agent_id"],
        "created_at": run["created_at"],
    }
