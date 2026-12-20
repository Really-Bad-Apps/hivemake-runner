"""CI-only native bundle build. No release upload or host service operations."""

import asyncio
import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

REVISION = "5f1cc4d20cef7dfac82bddeb6a2a8c39a81a1274"


def run(arguments: list[str], directory: Path) -> None:
    subprocess.run(arguments, cwd=directory, check=True, timeout=900)


async def adapter_check(executable: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        str(executable),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "native-build-check", "version": "1"},
            },
        }
        process.stdin.write((json.dumps(request) + "\n").encode())
        await process.stdin.drain()
        async with asyncio.timeout(45):
            while True:
                line = await process.stdout.readline()
                if not line:
                    raise RuntimeError("adapter exited before initialize response")
                response = json.loads(line)
                if response.get("id") == 1:
                    if (
                        response.get("error")
                        or response.get("result", {}).get("protocolVersion") != 1
                    ):
                        raise RuntimeError("adapter initialize failed")
                    return
    finally:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            os.killpg(process.pid, signal.SIGKILL)
            await process.wait()


def main() -> None:
    os.umask(0o077)
    workspace = Path.cwd()
    source = workspace / "source"
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise RuntimeError("native Apple Silicon builder required")
    if sys.version_info[:2] != (3, 13):
        raise RuntimeError("Python 3.13 required")
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    if actual != REVISION:
        raise RuntimeError("source revision mismatch")
    wheels = workspace / "wheels"
    wheels.mkdir()
    # All locked Git sources are public; no CI credentials enter this build.
    run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--wheel-dir",
            str(wheels),
            "-r",
            "requirements.txt",
        ],
        source,
    )
    provenance = {}
    for line in (source / "requirements.txt").read_text().splitlines():
        if " @ git+" in line:
            name, url = line.split(" @ ", 1)
            provenance[name.lower().replace("_", "-")] = url
    (wheels / "provenance.json").write_text(json.dumps(provenance, sort_keys=True))
    run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            sys.executable,
            "-r",
            "requirements.txt",
            "--override",
            "git-overrides.txt",
        ],
        source,
    )
    run([sys.executable, "-m", "dev_scripts.check_launchd_binding"], source)
    run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], source / "adapters")
    for name in ("codex-acp", "claude-agent-acp"):
        asyncio.run(adapter_check(source / "adapters/node_modules/.bin" / name))
    payload = workspace / "payload"
    run(
        [
            sys.executable,
            "-m",
            "runner.updates.payload",
            "--source",
            str(source),
            "--wheels",
            str(wheels),
            "--output",
            str(payload),
        ],
        source,
    )
    run(
        [
            sys.executable,
            "-m",
            "runner.updates.native",
            "--payload",
            str(payload),
            "--uv",
            shutil.which("uv"),
            "--node",
            shutil.which("node"),
        ],
        source,
    )
    metadata = workspace / "metadata.json"
    metadata.write_text(
        json.dumps(
            {
                "sequence": 10,
                "expires_at": int(time.time()) + 90 * 86400,
                "channel": "stable",
                "revision": REVISION,
                "platform": "darwin-arm64",
                "python": "3.13",
                "node_major": 26,
                "policy_version": "1",
                "state_read": [1],
                "state_write": 1,
            }
        )
    )
    output = workspace / "output"
    run(
        [
            "bash",
            "build-publish.sh",
            "--payload",
            str(payload),
            "--metadata",
            str(metadata),
            "--native-check",
            str(workspace / "payload.native-check.json"),
            "--output",
            str(output),
        ],
        source,
    )
    shutil.copyfile(workspace / "payload.native-check.json", output / "native-check.json")
    shutil.copyfile(wheels / "provenance.json", output / "wheel-provenance.json")
    evidence = {
        "source": REVISION,
        "platform": "darwin-arm64",
        "python": platform.python_version(),
        "node": subprocess.check_output(["node", "--version"], text=True).strip(),
        "adapter_initialize": ["codex-acp", "claude-agent-acp"],
        "launchd_lifecycle_verified": False,
        "native_loaded_binding_verified": True,
    }
    (output / "build-evidence.json").write_text(json.dumps(evidence, sort_keys=True, indent=2))
    checksums = []
    for path in sorted(output.iterdir()):
        checksums.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}")
    (output / "SHA256SUMS").write_text("\n".join(checksums) + "\n")


if __name__ == "__main__":
    main()
