"""Small adapters to #106 and Linux process isolation. No host credentials in workers."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from .schema import require

REPO = Path(__file__).resolve().parents[2]
BENCH = REPO / "contracts" / "bench-1227"
sys.path.insert(0, str(BENCH))
from atlas_client import ResidentAtlasClient, detect_pm_atlas_bin  # noqa: E402
import handoff  # noqa: E402
import verifier  # noqa: E402


def atlas_bin() -> Path:
    path = detect_pm_atlas_bin() or REPO / "rust" / "target" / "release" / "pm-atlas"
    require(path.is_file(), "set PM_ATLAS_BIN to the #106 pm-atlas executable")
    return path.resolve()


@lru_cache(maxsize=4)
def _lean_root(command: str) -> Path:
    local = Path.home() / ".elan/toolchains/leanprover--lean4---v4.36.0/bin/lean"
    exe = shlex.split(command)[0] if command.strip() else (local if local.exists() else "lean")
    path = shutil.which(str(exe))
    require(path, "set LEAN_COMMAND to the Lean 4.36.0 binary")
    version = subprocess.check_output([path, "--version"], timeout=15, text=True)
    require("version 4.36.0," in version, "Lean 4.36.0 required")
    root = Path(subprocess.check_output([path, "--print-prefix"], timeout=15, text=True).strip())
    require(root.is_absolute() and (root / "bin/lean").is_file(), "invalid Lean installation")
    return root


def sandbox(work: Path | None = None, arm: str | None = None) -> list[str]:
    """Only a new mount/PID/network namespace, one work directory and fixed tools."""
    exe = shutil.which("bwrap")
    require(exe, "bubblewrap required for isolated execution")
    lean = _lean_root(os.environ.get("LEAN_COMMAND", ""))
    cmd = [exe, "--die-with-parent", "--unshare-all", "--new-session", "--clearenv",
           "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
           "--ro-bind-try", "/lib64", "/lib64", "--ro-bind", "/bin", "/bin",
           "--proc", "/proc", "--dev", "/dev", "--dir", "/scratch",
           "--ro-bind", str(lean), "/opt/lean",
           "--setenv", "PATH", "/opt/lean/bin:/usr/bin:/bin",
           "--setenv", "HOME", "/scratch", "--setenv", "TMPDIR", "/scratch",
           "--setenv", "LANG", "C.UTF-8", "--setenv", "PYTHONDONTWRITEBYTECODE", "1"]
    if work is None:
        return cmd + ["--chdir", "/scratch", "--"]
    cmd += ["--bind", str(work.resolve()), "/work", "--chdir", "/work",
            "--ro-bind", str(work / "problem.md"), "/work/problem.md"]
    if (work / "inputs").is_dir() and arm != "B":
        cmd += ["--ro-bind", str(work / "inputs"), "/work/inputs"]
    if arm == "C":
        cmd += ["--ro-bind", str(work / "kb"), "/work/kb",
                "--ro-bind", str(BENCH), "/opt/contracts/bench-1227",
                "--ro-bind", str(BENCH.parent / "pm-bridge"), "/opt/contracts/pm-bridge",
                "--ro-bind", str(atlas_bin()), "/opt/pm-atlas",
                "--setenv", "PM_ATLAS_BIN", "/opt/pm-atlas",
                "--setenv", "PM1227_INCLUDE_LEDGER", "0",
                "--setenv", "PM1227_KB_V3_ROOT", "/work/kb/v3",
                "--setenv", "PM1227_TELEMETRY_PATH", "/work/telemetry_calls.jsonl"]
    return cmd + ["--"]


def lean_command() -> list[str]:
    return sandbox() + ["/opt/lean/bin/lean", "--stdin"]


def atlas_state(kb: Path, ids: list[str]) -> dict:
    with ResidentAtlasClient(atlas_bin=atlas_bin(), kb_roots=[kb], include_ledger=False) as client:
        require(client.ping().get("ok") and client.refresh().get("ok"), "pm-atlas unavailable")
        states = {}
        for key in ids:
            impact = client.impact(key)
            require(impact.get("ok") and impact["doc_id"] == key, "impact lookup failed")
            if impact["needs_recheck"]:
                states[key] = impact["invalidated_by"]
        return states


def eval_retrieval(root: Path, kb: Path) -> dict:
    cmd = [str(atlas_bin()), "eval-retrieval", "--kb-root", str(kb), "--no-ledger",
           "--eval", str(root / "frozen" / "eval.json")]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                          env={**os.environ, "TMPDIR": str(root.resolve())})
    # #106 writes the full report even when a target fails. Preserve negative results.
    require(proc.stdout, "pm-atlas produced no retrieval report")
    report = json.loads(proc.stdout)
    require(report["hit_cases"] > 0 and report["zero_hit_cases"] > 0, "vacuous retrieval eval")
    report["exit_code"] = proc.returncode
    return report
