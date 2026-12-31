"""Credential-free ACP peer for real stdio integration tests."""

import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from acp import Agent, InitializeResponse, NewSessionResponse, PromptResponse, run_agent
from acp.exceptions import RequestError
from acp.schema import (
    AgentMessageChunk,
    PermissionOption,
    SessionMode,
    SessionModeState,
    TextContentBlock,
    ToolCallUpdate,
)


class Echo(Agent):
    def __init__(self):
        self.counts = {}
        self.cancelled = asyncio.Event()

    def on_connect(self, conn):
        self.conn = conn
        # The Python agent library does not route this standard request yet.
        self.route = conn._conn._handler
        conn._conn._handler = self.handle
        self.title = None

    async def handle(self, method: str, params: dict | None, is_notification: bool) -> object:
        if method == "session/set_title" and not os.environ.get("FAKE_AGENT_NO_TITLE"):
            self.title = params["title"]
            return {}
        return await self.route(method, params, is_notification)

    async def initialize(self, protocol_version, **kwargs):
        return InitializeResponse(protocolVersion=protocol_version)

    async def new_session(self, cwd, mcp_servers, **kwargs):
        sid = str(uuid4())
        self.counts[sid] = 0
        self.cwd = Path(cwd)
        self.session_options = kwargs
        mode = os.environ.get("FAKE_AGENT_MODE") or os.environ.get("INITIAL_AGENT_MODE")
        if mode is None:
            return NewSessionResponse(sessionId=sid)
        modes = SessionModeState(
            currentModeId=mode, availableModes=[SessionMode(id=mode, name=mode)]
        )
        return NewSessionResponse(sessionId=sid, modes=modes)

    async def ask(self, session_id: str, **meta: object) -> str:
        permission = await self.conn.request_permission(
            session_id=session_id,
            tool_call=ToolCallUpdate(toolCallId="ask"),
            options=[
                PermissionOption(optionId="yes", name="Allow once", kind="allow_once"),
                PermissionOption(optionId="no", name="Reject", kind="reject_once"),
            ],
            **meta,
        )
        return permission.outcome.option_id

    async def prompt(self, session_id, prompt, **kwargs):
        self.counts[session_id] += 1
        text = prompt[-1].text
        capture_dispatch = "LOCAL_SIGNED_FIXTURE" in text
        if capture_dispatch:
            capture = {
                "options": self.session_options,
                "blocks": [block.text for block in prompt],
                "secret_env": any(
                    k.startswith("HIVEMAKE_DISPATCH_") or k == "HIVEMAKE_OWNER_API_KEY"
                    for k in os.environ
                ),
            }
            content = "".join(capture["blocks"]) + self.session_options.get("systemPrompt", {}).get(
                "append", ""
            )
            if "PRIVATE_FIXTURE_LIMIT" in content:
                assert content.count("PRIVATE_FIXTURE_LIMIT") == 1
                assert content.count("Unattended execution lifecycle:") == 1
                owned = "- Owned services eligible for ticket-requested deployment: "
                assert content.count(owned) == 1
                if "fixedworker" in content:
                    assert owned + "privateapp, fixedworker" in content.splitlines()
                    assert "- Compose-derived reserved services" not in content
                    assert "changedservice" not in content
                    assert content.count("reservedproxy") == 1
                    assert (
                        "PRIVATE_FIXTURE_LIMIT exclude reservedproxy" in content
                        or "PRIVATE_FIXTURE_LIMIT delegated exclusion reservedproxy" in content
                    )
                else:
                    assert owned + "privateapp" in content.splitlines()
                    assert (
                        "- Compose-derived reserved services (v1): reservedproxy"
                        in content.splitlines()
                    )
                capture = {"admin": True, "secret_env": capture["secret_env"]}
                assert content.count("## Owner-approved operating procedure") == 1
                assert content.count("## Binding local policy") == 1
                if "Compare two health samples" in content:
                    assert content.count("Compare two health samples") == 1
                    assert "record the initial health" not in content
                    assert "Defer maintenance if the error count rises." in content
                    capture["revised"] = True
                else:
                    assert content.count("record the initial health") == 1
            with (self.cwd / "calls.jsonl").open("a") as handle:
                handle.write(json.dumps(capture) + "\n")
            if not capture.get("admin"):
                # Mirror the synthetic context in progress. Only the final answer may leave.
                await self.conn.session_update(
                    session_id=session_id,
                    update=AgentMessageChunk(
                        sessionUpdate="agent_message_chunk",
                        content=TextContentBlock(type="text", text=content + "\n"),
                    ),
                )
            text = '{"outcome":"resolve","message":"Simulated result."}'
            if capture.get("admin"):
                text = '{"outcome":"resolve","message":"PRIVATE_FIXTURE_LIMIT privateapp reservedproxy"}'

        if text == "maintenance_probe":
            # Run a real subprocess inside this adapter's POSIX session.
            probe = Path(__file__).with_name("maintenance_probe.py")
            child = await asyncio.create_subprocess_exec(
                sys.executable, str(probe), start_new_session=True,
            )
            if await child.wait():
                raise RuntimeError("probe_failed")
        if text == "inspect_profile":
            text = json.dumps({
                "options": self.session_options,
                "unattended": os.environ.get("HIVEMAKE_UNATTENDED"),
                "run_id": os.environ.get("HIVEMAKE_RUN_ID"),
                "runner_socket": os.environ.get("HIVEMAKE_RUNNER_SOCKET"),
                "background_disabled": os.environ.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"),
                "blocks": [block.text for block in prompt],
            })
        if text == "codex_env":
            names = ("CODEX_PATH", "CODEX_CONFIG", "INITIAL_AGENT_MODE", "HIVEMAKE_CODEX_PROFILE")
            text = json.dumps({name: os.environ.get(name) for name in names} | {
                "title": self.title,
                "command": await self.ask(session_id),
                "ticket_tool": await self.ask(session_id, is_mcp_tool_approval=True),
            })
        if text == "crash":
            sys.exit(7)
        if text == "hang":
            await asyncio.sleep(100)
        if text == "child":
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-c", "import time;time.sleep(100)"
            )
            (self.cwd / "child.pid").write_text(str(child.pid))
            await asyncio.sleep(100)
        if text == "permission":
            permission = await self.conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(toolCallId="edit"),
                options=[
                    PermissionOption(optionId="yes", name="Allow once", kind="allow_once"),
                    PermissionOption(optionId="no", name="Reject", kind="reject_once"),
                ],
            )
            assert permission.outcome.option_id == "yes"
            (self.cwd / "approved.txt").write_text("approved")
        # Large stderr output must not deadlock the parent.
        sys.stderr.write("diagnostic\n" * 10000)
        sys.stderr.flush()
        await self.conn.session_update(
            session_id=session_id,
            update=AgentMessageChunk(
                sessionUpdate="agent_message_chunk",
                content=TextContentBlock(
                    type="text",
                    text=text.removeprefix("raw:")
                    if capture_dispatch or text.startswith("raw:")
                    else f"turn {self.counts[session_id]}: {text}",
                ),
            ),
        )
        if "LOCAL_REJECTED_TURN" in text:
            data = {"message": "Codex turn failed.", "codexErrorInfo": "modelNotFound"}
            raise RequestError(-32603, "Internal error", data)
        return PromptResponse(stopReason="end_turn")

    async def cancel(self, session_id, **kwargs):
        # Deliberately uncooperative so the runner's fallback is exercised.
        pass


if __name__ == "__main__":
    asyncio.run(run_agent(Echo()))
