"""Explicit local native payload validation; no publishing or service operations."""

import argparse
import asyncio
import json
import platform
import sys
import tempfile
from pathlib import Path

from .bundle import command
from .models import UpdateError
from .pack import inventory


async def validate(payload: Path, uv: Path, node: Path) -> None:
    target = f"{platform.system().lower()}-{platform.machine()}"
    if target != "darwin-arm64":
        raise UpdateError("native_darwin_arm64_required")
    node_target = await command([str(node), "-p", 'process.platform + "-" + process.arch'])
    if node_target != "darwin-arm64":
        raise UpdateError("native_node_required")
    node_version = await command([str(node), "--version"])
    with tempfile.TemporaryDirectory(prefix="hivemake-native-") as temporary:
        environment = Path(temporary) / "venv"
        await command(
            [str(uv), "venv", "--no-config", "--python", sys.executable, str(environment)]
        )
        python = str(environment / "bin/python")
        await command(
            [
                str(uv),
                "pip",
                "sync",
                "--no-config",
                "--python",
                python,
                "--offline",
                "--no-index",
                "--require-hashes",
                "--no-build",
                "--find-links",
                str(payload / "wheels"),
                str(payload / "requirements-runtime.txt"),
            ]
        )
        await command([str(uv), "pip", "check", "--no-config", "--python", python])
        await command(
            [python, "-B", "-E", "-c", "import runner.daemon, runner.updates.cli"], cwd=payload
        )
    # Bind the native check to all payload bytes, including native adapter binaries.
    files = inventory(payload)
    result = {
        "platform": target,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "node_major": int(node_version.lstrip("v").split(".")[0]),
        "files": {name: entry.sha256 for name, entry in files.items()},
        "checks": ["offline-wheel-install", "dependency-consistency", "runner-imports"],
    }
    (payload.parent / (payload.name + ".native-check.json")).write_text(
        json.dumps(result, sort_keys=True)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--uv", type=Path, required=True)
    parser.add_argument("--node", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(validate(args.payload.resolve(), args.uv.resolve(), args.node.resolve()))


if __name__ == "__main__":
    main()
