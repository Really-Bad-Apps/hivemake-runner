"""Authenticated network requests and replies. Keys live only in daemon memory."""

import hashlib
import hmac
import json
import re
import socket
import sqlite3
import time
from dataclasses import dataclass, field
from uuid import UUID

from aiohttp import web

HEADER = "X-HiveMake-Dispatch"
WINDOW = 30
AUTHENTICATED = web.RequestKey("dispatch_identity", object)


@dataclass(frozen=True)
class Lease:
    runner: str
    enrollment: str
    owner: str
    machine: str
    targets: dict = field(repr=False)
    expires: int = field(compare=False)
    secret: bytes = field(repr=False)

    @classmethod
    def parse(cls, runner: str, data: dict, *, allow_empty: bool = False) -> "Lease":
        if (
            data["runner"] != runner
            or type(data["protocol"]) is not int
            or data["protocol"] != 1
            or type(data["expires"]) is not int
            or not time.time() < data["expires"] <= time.time() + 120
            or not re.fullmatch("[0-9a-f]{64}", data["secret"])
            or not isinstance(data["targets"], dict)
            or (not allow_empty and not data["targets"])
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", data["machine"])
        ):
            raise ValueError("invalid_lease")
        for marker, target in data["targets"].items():
            if (
                not re.fullmatch("[a-z0-9][a-z0-9_-]{0,63}", marker)
                or not isinstance(target, dict)
                or set(target) - {"admin_scope_sha256"}
                != {"agent_id", "hive_id", "harness", "workspace_sha256"}
                or (
                    "admin_scope_sha256" in target
                    and not re.fullmatch("[a-f0-9]{64}", target["admin_scope_sha256"])
                )
                or target["harness"] not in ("codex", "claude")
                or not re.fullmatch("[a-f0-9]{64}", target["workspace_sha256"])
            ):
                raise ValueError("invalid_target")
            for name in ("agent_id", "hive_id"):
                if str(UUID(target[name])) != target[name]:
                    raise ValueError("invalid_target")
        return cls(
            runner,
            str(UUID(data["enrollment"])),
            str(UUID(data["owner"])),
            data["machine"],
            data["targets"],
            data["expires"],
            bytes.fromhex(data["secret"]),
        )

    def mac(self, fields: list) -> str:
        message = json.dumps(
            ["hm-dispatch-v1", self.runner, self.enrollment, *fields], separators=(",", ":")
        ).encode()
        return hmac.digest(self.secret, message, "sha256").hex()

    def fresh(self, request: web.Request) -> bool:
        now = time.time()
        stamp = int(request.headers[HEADER].split(".")[0])
        return now < self.expires and abs(now - stamp) <= WINDOW

    def admit(self, request: web.Request, body: bytes, db: sqlite3.Connection) -> bool:
        headers = request.headers.getall(HEADER, [])
        if len(headers) != 1 or not re.fullmatch(
            r"[0-9]{10}\.[a-f0-9]{48}\.[a-f0-9]{64}", headers[0]
        ):
            return False
        stamp, nonce, signature = headers[0].split(".")
        now = time.time()
        if not self.fresh(request):
            return False
        expected = self.mac(
            [
                "request",
                request.method,
                request.raw_path,
                hashlib.sha256(body).hexdigest(),
                int(stamp),
                nonce,
            ]
        )
        if not hmac.compare_digest(expected, signature):
            return False
        with db:
            db.execute("DELETE FROM dispatch_nonces WHERE expires < ?", (int(now),))
            return (
                db.execute(
                    "INSERT OR IGNORE INTO dispatch_nonces VALUES (?,?)",
                    (nonce, int(stamp) + WINDOW),
                ).rowcount
                == 1
            )


@web.middleware
async def authenticate(request: web.Request, handler):
    manager = request.app[MANAGER]
    sock = request.transport.get_extra_info("socket") if request.transport else None
    if (sock and sock.family == socket.AF_UNIX) or not manager.authenticated_dispatch:
        return await handler(request)
    if (
        not manager.lease
        or request.headers.get("Content-Encoding")
        or HEADER not in request.headers
    ):
        return web.json_response({"error": "dispatch_unauthorized"}, status=401)
    body = await request.read()
    # Reading the body can yield to a registration rejection or rotation.
    lease = manager.lease
    if not lease or not lease.admit(request, body, manager.store.db):
        return web.json_response({"error": "dispatch_unauthorized"}, status=401)
    request[AUTHENTICATED] = lease
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = web.json_response({"error": "invalid_request"}, status=exc.status)
    response.headers[HEADER] = lease.mac(
        [
            "reply",
            request.headers[HEADER],
            response.status,
            hashlib.sha256(response.body or b"").hexdigest(),
        ]
    )
    return response


MANAGER = web.AppKey("manager", object)
