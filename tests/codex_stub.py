"""A stand-in for the Codex model provider and for one MCP tool server, on 127.0.0.1 only.

The "model" plays a fixed list of tool calls, one per request, and records what Codex
reports back. Requests from the automatic reviewer are answered "allow", so nothing in
these tests stays inside the sandbox because a reviewer happened to refuse it.
"""

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FINAL_ANSWER = '{"outcome":"resolve","message":"done"}'
ALLOW = '{"risk_level":"low","user_authorization":"high","outcome":"allow","rationale":"test"}'
TOOLS = [
    {
        "name": "read_ticket",
        "description": "Read one ticket.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        # HiveMake's own tools carry no annotations, so Codex asks for approval.
        "name": "write_ticket",
        "description": "Change one ticket.",
        "inputSchema": {"type": "object", "properties": {"note": {"type": "string"}}},
    },
]


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict


HELPER_TASK = "Work as the helper agent."


@dataclass
class Stub:
    calls: list[ToolCall] = field(default_factory=list)
    helper_calls: list[ToolCall] = field(default_factory=list)
    helper_outputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    reviews: list[str] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=list)
    offered: list[dict] = field(default_factory=list)
    models: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    requests: int = 0
    on_request: Callable[[], None] | None = None
    server: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self) -> None:
        handler = type("Handler", (StubHandler,), {"stub": self})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def respond(self, request: dict) -> dict:
        """Return the next output item of the conversation in this request."""
        self.requests += 1
        if self.on_request:
            self.on_request()
        if "risk_level" in json.dumps(request.get("text") or {}):
            # Only the reviewer asks for an answer in this format.
            self.reviews.append(json.dumps(request.get("input"))[-4000:])
            return message(ALLOW)
        self.offered = request.get("tools") or self.offered
        self.models.add(request["model"])
        helper = is_helper(request)
        calls = self.helper_calls if helper else self.calls
        done = [
            item for item in request.get("input", [])
            if str(item.get("type", "")).endswith("_call_output")
        ]
        outputs = [text_of(item.get("output")) for item in done]
        if helper:
            self.helper_outputs = outputs
        else:
            self.outputs = outputs
        if len(done) >= len(calls):
            return message(FINAL_ANSWER)
        name, arguments = calls[len(done)].name, calls[len(done)].arguments
        if name.endswith("/wait_agent"):
            arguments = {**arguments, "targets": [json.loads(outputs[0])["agent_id"]]}
        if name == "exec":
            return script(len(done), arguments["js"])
        item = {"type": "function_call", "id": f"fc_{len(done)}", "call_id": f"call_{len(done)}"}
        namespace, _, tool = name.rpartition("/")
        item |= {"name": tool, "arguments": json.dumps(arguments)}
        return item | ({"namespace": namespace} if namespace else {})


def is_helper(request: dict) -> bool:
    """A helper agent's conversation opens with its task as a message, not a tool call."""
    return any(
        item.get("type") == "message" and HELPER_TASK in json.dumps(item)
        for item in request.get("input", [])
    )


def text_of(output: object) -> str:
    return output if isinstance(output, str) else json.dumps(output)


def script(number: int, source: str) -> dict:
    """Newer models call tools from a small script instead of one by one."""
    return {
        "type": "custom_tool_call", "id": f"ct_{number}", "call_id": f"call_{number}",
        "name": "exec", "input": source,
    }


def message(text: str) -> dict:
    content = [{"type": "output_text", "text": text, "annotations": []}]
    return {"type": "message", "id": "msg_1", "role": "assistant", "content": content}


class StubHandler(BaseHTTPRequestHandler):
    stub: Stub

    def log_message(self, format: str, *args: object) -> None:
        pass

    def reply(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self.reply(b'{"error":"not found"}', "application/json", 405 if "mcp" in self.path else 404)

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path.startswith("/mcp"):
            self.answer_tool_server(body)
        elif self.path.endswith("/responses"):
            self.answer_model(body)
        else:
            self.stub.errors.append(self.path)
            self.reply(b"{}", "application/json", 404)

    def answer_model(self, body: dict) -> None:
        item = self.stub.respond(body)
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        events = [
            {"type": "response.created", "response": {"id": "resp_1"}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": "resp_1", "usage": usage}},
        ]
        text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        self.reply(text.encode(), "text/event-stream")

    def answer_tool_server(self, body: dict) -> None:
        method = body.get("method")
        if "id" not in body:
            self.reply(b"", "application/json", 202)
            return
        result: dict = {}
        if method == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "hivemake-stub", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = body["params"]["name"]
            self.stub.tool_calls.append(name)
            result = {"content": [{"type": "text", "text": f"{name} ran"}]}
        answer = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        self.reply(json.dumps(answer).encode(), "application/json")
