"""Classify a single sandboxed Lean invocation before the bridge clips its output."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

_FOOTER = "\nM4-DIAGNOSTICS "
_ERROR = re.compile(r"^(?:<stdin>:\d+:\d+: )?error(?:\([^)\n]+\))?: (.*)$", re.MULTILINE)


def classify(stdout: str, stderr: str, dependency: str = "") -> dict:
    messages = (stdout + "\n" + stderr).replace("\r\n", "\n")
    errors = _ERROR.findall(messages)
    return {
        "stdout_chars": len(stdout),
        "stderr_chars": len(stderr),
        "single_unsolved": errors == ["unsolved goals"] and len(re.findall(r"\berror\b", messages)) == 1,
        "lost_dependency": bool(dependency) and f"Unknown identifier `{dependency}`" in errors,
    }


def command(lean: list[str], dependency: str = "") -> list[str]:
    # The original bwrap command still receives the verifier's stdin directly.
    return [sys.executable, "-I", "-S", str(Path(__file__).resolve()), dependency, *lean]


def unpack(result: dict) -> dict:
    if result.get("exit_code") == 1:
        stderr, marker, summary = result["stderr"].rpartition(_FOOTER)
        if marker:
            result["stderr"] = stderr
            result["diagnostics"] = json.loads(summary)
        else:
            # Never infer an expected failure from an incomplete display tail.
            result["diagnostics"] = {}
    return result


if __name__ == "__main__":
    # Keep stdout intact for the bridge's #print axioms checks. Only a compact
    # classification goes at the end of stderr, after all compiler diagnostics.
    proc = subprocess.run(sys.argv[2:], capture_output=True)
    sys.stdout.buffer.write(proc.stdout)
    sys.stderr.buffer.write(proc.stderr)
    if proc.returncode == 1:
        summary = classify(proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8"), sys.argv[1])
        sys.stderr.buffer.write((_FOOTER + json.dumps(summary)).encode("ascii"))
    sys.exit(proc.returncode)
