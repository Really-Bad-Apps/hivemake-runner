"""Native CI-only launchd inspection contract check; never target an installed runner."""

import asyncio
import os
import plistlib
import tempfile
from pathlib import Path
from uuid import uuid4

from runner.updates.bundle import command
from runner.updates.launchd import LoadedBinding, loaded_binding


async def check() -> None:
    label = "ai.hivemake.ci.binding." + uuid4().hex
    domain = f"gui/{os.getuid()}"
    await command(["/bin/launchctl", "print", domain], 10)
    with tempfile.TemporaryDirectory(prefix="hivemake-binding-") as temporary:
        directory = Path(temporary).resolve()
        path = directory / (label + ".plist")
        data = {
            "Label": label,
            "ProgramArguments": ["/bin/sleep", "120"],
            "WorkingDirectory": str(directory),
            "RunAtLoad": True,
        }
        path.write_bytes(plistlib.dumps(data))
        target = domain + "/" + label
        try:
            await command(["/bin/launchctl", "bootstrap", domain, str(path)], 20)
            output = await command(["/bin/launchctl", "print", target], 10)
            binding = loaded_binding(output, target)
            assert binding == LoadedBinding(
                path=str(path),
                program="/bin/sleep",
                arguments=["/bin/sleep", "120"],
                working_directory=str(directory),
            )
        finally:
            await command(["/bin/launchctl", "bootout", target], 20)
    print("Native launchd loaded-binding contract passed")


if __name__ == "__main__":
    asyncio.run(check())
