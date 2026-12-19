"""Parent-process helpers for launching the isolated source-SASE driver."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def run_real_sase_case(
    world_root: Path,
    *,
    bob_bin: Path,
    runtime: dict[str, Path],
    mode: str = "gate",
    hostile_overrides: dict[str, str] | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: int = 240,
) -> subprocess.CompletedProcess[str]:
    """Run one fixture in a child with a small, explicit environment."""
    script = Path(__file__).with_name("real_sase_driver.py")
    env = {
        "PATH": os.pathsep.join((str(runtime["python"].parent), "/usr/bin", "/bin")),
        "LANG": "C.UTF-8",
        "NO_COLOR": "1",
        "E2E_WORLD_ROOT": str(world_root.resolve()),
        "E2E_BOB_BIN": str(bob_bin.resolve()),
        "E2E_SASE_SOURCE": str(runtime["sase_source"].resolve()),
        "E2E_CORE_SOURCE": str(runtime["core_source"].resolve()),
        "E2E_BOB_SOURCE": str(runtime["bob_source"].resolve()),
        "E2E_DRIVER_MODE": mode,
    }
    if mode == "gateway":
        node = shutil.which("node")
        if not node:
            raise AssertionError("gateway e2e requires Node with fetch on PATH")
        env.update(
            E2E_NODE_BIN=str(Path(node).resolve()),
            SASE_GATEWAY_BIN=str(runtime["gateway"]),
            BOB_PLUGINS_SOURCE=str(runtime["plugins"]),
        )
    env.update(hostile_overrides or {})
    env.update(extra_env or {})
    return subprocess.run(
        [
            str(runtime["python"]),
            "-I",
            str(script),
        ],
        cwd=script.parents[2],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


__all__ = ["run_real_sase_case"]
