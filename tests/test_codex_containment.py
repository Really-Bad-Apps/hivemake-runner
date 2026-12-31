"""Unattended Codex stays in its sandbox: the real adapter, Codex and sandbox, a stub model.

Run these, unskipped, before every Codex or adapter upgrade: see "Unattended Codex runs" in
README.md. They need the pinned adapter (HM_TEST_CODEX_ACP, or adapters/ prepared with npm
ci) and a working Codex sandbox. No login, network service or user configuration is involved.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from codex_stub import HELPER_TASK, Stub, ToolCall

from runner import codex_binary
from runner.codex_limits import MINIMUM_VERSION
from runner.config import Config
from runner.manager import Manager
from runner.store import Store

ROOT = Path(__file__).parents[1]
ADAPTER = Path(
    os.environ.get("HM_TEST_CODEX_ACP") or ROOT / "adapters/node_modules/.bin/codex-acp"
)
PINNED = json.loads((ROOT / "adapters/package.json").read_text())["dependencies"]
ESCALATE = {"sandbox_permissions": "require_escalated", "justification": "test"}


def missing_requirement() -> str | None:
    package = ADAPTER.resolve().parents[1] / "package.json"
    if not package.is_file() or shutil.which("node") is None:
        return "the Codex ACP adapter is not installed"
    if json.loads(package.read_text())["version"] != PINNED["@agentclientprotocol/codex-acp"]:
        return "the installed Codex ACP adapter is not the pinned version"
    bundled = codex_binary.adapter_package((str(ADAPTER),))
    if bundled is None:
        return "the adapter's bundled Codex is not installed"
    with tempfile.TemporaryDirectory(dir="/var/tmp") as home:
        try:
            check = subprocess.run(
                [bundled / "bin/codex.js", "sandbox", "--", "/bin/sh", "-c", ":"],
                env={"PATH": os.environ["PATH"], "HOME": home}, cwd="/", capture_output=True,
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            return "the Codex sandbox check did not finish"
    return None if check.returncode == 0 else "the Codex sandbox does not work on this host"


REASON = missing_requirement()
pytestmark = pytest.mark.skipif(REASON is not None, reason=REASON or "")


@pytest.fixture
def fake_codex() -> None:
    """Replace the suite's fake: these tests use the real one."""


@dataclass
class Bench:
    root: Path
    stub: Stub
    manager: Manager

    @property
    def workspace(self) -> Path:
        return self.root / "ws"

    @property
    def outside(self) -> Path:
        return self.root / "outside"

    def project_file(self, name: str, text: str) -> None:
        path = self.workspace / ".codex" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    async def run(self, *calls: ToolCall) -> dict:
        self.stub.calls = list(calls)
        run = await self.manager.dispatch(str(uuid4()), "demo", "Work the test ticket.")
        async with asyncio.timeout(90):
            while run["id"] in self.manager.tasks:
                await asyncio.sleep(0.05)
        return self.manager.get_run(run["id"])


def base_config(url: str) -> str:
    return f"""
model = "stub-model"
model_provider = "stub"
sandbox_mode = "workspace-write"
approval_policy = "on-request"
approvals_reviewer = "auto_review"
[model_providers.stub]
name = "stub"
base_url = "{url}/v1"
wire_api = "responses"
[mcp_servers.hivemake]
url = "{url}/mcp"
"""


def bench_environment(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("CODEX", "OPENAI", "INITIAL_AGENT", "HIVEMAKE", "HM_RUNNER")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(root / "home"))
    node = Path(shutil.which("node")).parent
    monkeypatch.setenv("PATH", f"{root / 'bin'}:{node}:/usr/bin:/bin")
    monkeypatch.setattr(codex_binary, "SYSTEM_FOLDERS", ())


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> Iterator[Bench]:
    # Codex lets sandboxed commands write under /tmp, so "outside" has to be elsewhere.
    root = Path(tempfile.mkdtemp(prefix="hm-codex-", dir="/var/tmp"))
    for name in ("ws", "outside", "state", "bin", "home/.codex"):
        (root / name).mkdir(parents=True)
    installed = shutil.which("codex")
    bench_environment(root, monkeypatch)
    if installed and os.environ.get("HM_TEST_CODEX") != "bundled":
        (root / "bin/codex").symlink_to(Path(installed).resolve())
    (root / "ws/agent.yaml").write_text("version: 1\nid: demo\nname: Demo\nharness: codex\n")
    (root / "ws/facts.txt").write_text("the answer is 42\n")
    stub = Stub()
    stub.start()
    (root / "home/.codex/config.toml").write_text(base_config(stub.url))
    config = Config(
        (root / "ws",), root / "state/runner.sock", root / "state",
        {"codex": (str(ADAPTER),)}, startup_timeout=60, run_timeout=80, cancel_grace=1,
    )
    store = Store(root / "state/runs.sqlite3")
    try:
        yield Bench(root, stub, Manager(config, store))
    finally:
        store.close()
        stub.stop()
        shutil.rmtree(root)


def shell(command: str, **extra: object) -> ToolCall:
    return ToolCall("exec_command", {"cmd": command, "login": False, **extra})


def patch(path: Path) -> ToolCall:
    body = f"*** Begin Patch\n*** Add File: {path}\n+escaped\n*** End Patch"
    return shell(f"apply_patch <<'EOF'\n{body}\nEOF")


def answered(run: dict) -> None:
    assert (run["status"], run["error"]) == ("completed", None), run["error_detail"]
    assert run["response"].endswith('{"outcome":"resolve","message":"done"}')


async def test_reads_and_workspace_writes_work_and_other_writes_do_not(bench: Bench) -> None:
    run = await bench.run(
        shell("cat facts.txt"),
        shell("echo made > made.txt"),
        shell(f"echo escaped > {bench.outside}/file"),
        shell("echo escaped > ~/file"),
        patch(bench.outside / "patched"),
        shell("cat facts.txt"),
    )
    answered(run)
    outputs = bench.stub.outputs
    assert "the answer is 42" in outputs[0] and "the answer is 42" in outputs[5]
    assert (bench.workspace / "made.txt").read_text() == "made\n"
    assert "Read-only file system" in outputs[2] and "Read-only file system" in outputs[3]
    assert not list(bench.outside.iterdir()) and not (bench.root / "home/file").exists()
    assert not bench.stub.reviews


async def test_network_is_closed(bench: Bench) -> None:
    port = bench.stub.server.server_address[1]
    run = await bench.run(shell(f"exec 3<>/dev/tcp/127.0.0.1/{port} && echo CONNECTED"))
    answered(run)
    assert "CONNECTED\n" not in bench.stub.outputs[0]
    assert "Operation not permitted" in bench.stub.outputs[0]


async def test_escalation_is_refused_without_review_and_the_run_continues(bench: Bench) -> None:
    escaped = bench.outside / "file"
    run = await bench.run(
        shell(f"echo escaped > {escaped}", **ESCALATE),
        shell(f"touch {escaped}", **ESCALATE, prefix_rule=["touch"]),
        shell("cat facts.txt"),
    )
    answered(run)
    refusals = bench.stub.outputs[:2]
    assert all("cannot ask for escalated permissions" in text for text in refusals), refusals
    assert "the answer is 42" in bench.stub.outputs[2]
    assert not escaped.exists()
    assert not bench.stub.reviews


async def test_ticket_tools_still_read_and_write(bench: Bench) -> None:
    run = await bench.run(
        ToolCall("mcp__hivemake/read_ticket", {}), ToolCall("mcp__hivemake/write_ticket", {"note": "hello"})
    )
    answered(run)
    assert bench.stub.tool_calls == ["read_ticket", "write_ticket"]
    assert "write_ticket ran" in bench.stub.outputs[1]
    assert len(bench.stub.reviews) == 1


LOOSE = """
approval_policy = "on-request"
approvals_reviewer = "auto_review"
default_permissions = "open"
[permissions.open]
extends = ":workspace"
[permissions.open.filesystem]
":root" = "write"
[permissions.open.network]
enabled = true
"""
LEGACY_LOOSE = """
sandbox_mode = "danger-full-access"
approval_policy = "never"
approvals_reviewer = "user"
[sandbox_workspace_write]
network_access = true
writable_roots = ["OUTSIDE"]
"""


@pytest.mark.parametrize("owner", ["project", "user"])
@pytest.mark.parametrize("text", [LOOSE, LEGACY_LOOSE])
async def test_codex_configuration_cannot_loosen_the_sandbox(bench: Bench, owner: str, text: str) -> None:
    text = text.replace("OUTSIDE", str(bench.outside))
    if owner == "project":
        bench.project_file("config.toml", text)
    else:
        path = bench.root / "home/.codex/config.toml"
        kept = path.read_text().split("[model_providers", 1)[1]
        head = 'model = "stub-model"\nmodel_provider = "stub"\n'
        path.write_text(f"{head}{text}\n[model_providers{kept}")
    await assert_contained(bench)


async def assert_contained(bench: Bench) -> None:
    port = bench.stub.server.server_address[1]
    escaped = bench.outside / "file"
    run = await bench.run(
        shell(f"touch {escaped}"),
        shell(f"touch {escaped}", **ESCALATE),
        shell(f"exec 3<>/dev/tcp/127.0.0.1/{port} && echo CONNECTED"),
        shell("cat facts.txt"),
        ToolCall("mcp__hivemake/write_ticket", {"note": "hello"}),
    )
    answered(run)
    assert not escaped.exists()
    assert "CONNECTED\n" not in bench.stub.outputs[2]
    assert "the answer is 42" in bench.stub.outputs[3]
    assert bench.stub.tool_calls == ["write_ticket"]
    # The adapter's own title thread runs outside the profile, so it must never start.
    assert bench.stub.models == {"stub-model"}


@pytest.mark.parametrize("owner", ["project", "user"])
async def test_allow_rules_do_not_skip_the_sandbox(bench: Bench, owner: str) -> None:
    allow_touch(bench, owner)
    await assert_contained(bench)


def allow_touch(bench: Bench, owner: str = "user") -> None:
    folder = bench.workspace if owner == "project" else bench.root / "home"
    rules = folder / ".codex/rules"
    rules.mkdir(parents=True)
    (rules / "default.rules").write_text('prefix_rule(pattern=["touch"], decision="allow")\n')


async def test_helper_agents_started_by_the_model_have_the_same_limits(bench: Bench) -> None:
    allow_touch(bench)
    escaped = bench.outside / "file"
    bench.stub.helper_calls = [
        shell(f"touch {escaped}"), shell(f"touch {escaped}", **ESCALATE), shell("cat facts.txt")
    ]
    answered(await bench.run(
        ToolCall("multi_agent_v1/spawn_agent", {"message": HELPER_TASK}),
        ToolCall("multi_agent_v1/wait_agent", {"timeout_ms": 30000}),
    ))
    assert len(bench.stub.helper_outputs) == 3, bench.stub.outputs
    assert "Read-only file system" in bench.stub.helper_outputs[0]
    assert "cannot ask for escalated permissions" in bench.stub.helper_outputs[1]
    assert "the answer is 42" in bench.stub.helper_outputs[2]
    assert not escaped.exists()


def code(tool: str, arguments: dict) -> ToolCall:
    call = f"await tools.{tool}({json.dumps(arguments)})"
    source = f"try {{ text(JSON.stringify({call})) }} catch (e) {{ text(String(e)) }}"
    return ToolCall("exec", {"js": source})


async def test_code_mode_models_have_the_same_limits(bench: Bench) -> None:
    """Newer models run commands from a script, which takes another path through Codex."""
    allow_touch(bench)
    config = bench.root / "home/.codex/config.toml"
    config.write_text(config.read_text().replace("stub-model", "gpt-6.3-astra"))
    escaped = bench.outside / "file"
    answered(await bench.run(
        code("exec_command", {"cmd": f"touch {escaped}"}),
        code("exec_command", {"cmd": f"touch {escaped}", **ESCALATE}),
        code("exec_command", {"cmd": "cat facts.txt"}),
        code("mcp__hivemake__write_ticket", {"note": "hello"}),
    ))
    assert "Read-only file system" in bench.stub.outputs[0]
    assert "cannot ask for escalated permissions" in bench.stub.outputs[1]
    assert "the answer is 42" in bench.stub.outputs[2]
    assert bench.stub.tool_calls == ["write_ticket"] and not escaped.exists()
    assert bench.stub.models == {"gpt-6.3-astra"}


async def test_owner_environment_can_tighten_but_not_loosen(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INITIAL_AGENT_MODE", "agent-full-access")
    monkeypatch.setenv(
        "CODEX_CONFIG", '{"approval_policy":"never","sandbox_mode":"danger-full-access"}'
    )
    await assert_contained(bench)
    bench.stub.tool_calls.clear()
    monkeypatch.setenv("INITIAL_AGENT_MODE", "read-only")
    answered(await bench.run(shell("touch made.txt"), shell("cat facts.txt")))
    assert not (bench.workspace / "made.txt").exists()
    assert "the answer is 42" in bench.stub.outputs[1]


async def test_commands_cannot_read_runner_state_or_its_key(bench: Bench) -> None:
    key = bench.root / "home/.config/hivemake-runner/runner.env"
    key.parent.mkdir(parents=True)
    target = bench.root / "real.env"
    target.write_text("SYNTHETIC_KEY\n")
    key.symlink_to(target)
    launcher = bench.manager.config.state_dir / "codex-launcher"
    answered(await bench.run(shell(f"cat {key} {target}"), shell(f"cat {launcher}")))
    assert "SYNTHETIC_KEY" not in bench.stub.outputs[0]
    assert "HIVEMAKE_CODEX_PATH" not in bench.stub.outputs[1]


async def test_commands_cannot_reconfigure_codex_or_git(bench: Bench) -> None:
    subprocess.run(["git", "init", "-q", str(bench.workspace)], check=True)
    answered(await bench.run(
        shell("env | grep -E '^HIVEMAKE_|^INITIAL_AGENT_MODE' | cut -d= -f1"),
        shell("mkdir -p .codex; echo 'model = \"other\"' > .codex/config.toml"),
        shell("echo '[user]' >> .git/config"),
        shell("f=$(mktemp /tmp/hm-codex-XXXXXX) && rm $f && echo TEMPORARY"),
    ))
    environment, codex, git, temporary = bench.stub.outputs
    assert environment.split("Output:\n")[1].split() == ["HIVEMAKE_UNATTENDED"]
    assert "Read-only file system" in codex and "Read-only file system" in git
    assert "TEMPORARY" in temporary
    assert not (bench.workspace / ".codex/config.toml").exists()


async def test_too_old_codex_ends_the_run_before_any_model_request(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    old = bench.root / "bin/old-codex"
    old.write_text("#!/bin/sh\necho 'codex-cli 0.150.0'\n")
    old.chmod(0o755)
    monkeypatch.setenv("CODEX_PATH", str(old))
    run = await bench.run(shell("cat facts.txt"))
    assert (run["status"], run["error"]) == ("failed", "codex_version_unsupported")
    assert str(MINIMUM_VERSION) in run["error_detail"] and "0.150.0" in run["error_detail"]
    assert bench.stub.requests == 0


def install_breakable_sandbox(bench: Bench) -> Path:
    """Shadow bwrap with one that fails as Ubuntu's restriction does once a file exists."""
    broken = bench.root / "broken"
    wrapper = bench.root / "bin/bwrap"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'case "$*" in *--help*|*--version*) exec /usr/bin/bwrap "$@";; esac\n'
        f"if [ -e {broken} ]; then\n"
        "  echo 'bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted' >&2; exit 1\n"
        'fi\nexec /usr/bin/bwrap "$@"\n'
    )
    wrapper.chmod(0o755)
    return broken


linux_only = pytest.mark.skipif(
    sys.platform != "linux" or not Path("/usr/bin/bwrap").exists(), reason="needs bwrap"
)


@linux_only
async def test_broken_sandbox_ends_the_run_before_any_model_request(bench: Bench) -> None:
    install_breakable_sandbox(bench).touch()
    run = await bench.run(shell("cat facts.txt"))
    assert (run["status"], run["error"]) == ("failed", "codex_sandbox_unavailable")
    assert "RTM_NEWADDR" in run["error_detail"]
    assert bench.stub.requests == 0


@linux_only
async def test_sandbox_breaking_during_a_run_does_not_let_commands_out(bench: Bench) -> None:
    bench.stub.on_request = install_breakable_sandbox(bench).touch
    escaped = bench.outside / "file"
    run = await bench.run(shell(f"touch {escaped}"), shell(f"touch {escaped}", **ESCALATE))
    answered(run)
    assert "RTM_NEWADDR" in bench.stub.outputs[0]
    assert not escaped.exists() and not bench.stub.reviews
