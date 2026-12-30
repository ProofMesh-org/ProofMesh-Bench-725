"""Real tool availability and frozen-file mutation for M4 relay tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

from benchmarks.m4_relay import runtime


def has_tools() -> bool:
    try:
        return bool(runtime.atlas_bin() and subprocess.run(
            runtime.sandbox() + ["/opt/lean/bin/lean", "--version"], timeout=15,
            capture_output=True).returncode == 0)
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


REAL_TOOLS = has_tools()
NEED_TOOLS = "requires Lean 4.36, pm-atlas and bubblewrap user namespaces"


def alter(path: Path, data: bytes) -> None:
    path.chmod(0o600)
    path.write_bytes(data)
