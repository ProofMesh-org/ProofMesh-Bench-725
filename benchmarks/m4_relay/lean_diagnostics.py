"""Classify Lean JSON messages before the shared bridge clips display output."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

_FOOTER = "\nM4-DIAGNOSTICS "
_UNSOLVED = "Tactic.unsolvedGoals"
_UNKNOWN = "lean.unknownIdentifier._namedError"


def classify(stdout: str, stderr: str, dependency: str = "") -> dict:
    """Read historical, full text routine logs. Text can never attest ablation."""
    messages = (stdout + "\n" + stderr).replace("\r\n", "\n")
    return {
        "stdout_chars": len(stdout),
        "stderr_chars": len(stderr),
        "single_unsolved": bool(re.search(r"^<stdin>:\d+:\d+: error: unsolved goals$", messages, re.M))
                           and len(re.findall(r"\berror\b", messages)) == 1,
        "lost_dependency": False,
    }


def _offset(lines: list[str], pos: dict) -> int:
    line, column = pos["line"] - 1, pos["column"]
    if not (0 <= line < len(lines) and 0 <= column <= len(lines[line])):
        raise ValueError("invalid diagnostic position")
    return sum(map(len, lines[:line])) + line + column


def _lost(errors: list[dict], source: str, dependency: str, bounds: list[int] | None) -> bool:
    """Only the missing reference and enclosing unsolved goals may fail."""
    if not dependency or not bounds:
        return False
    lines = source.split("\n")
    missing, goals = [], []
    for msg in errors:
        start = _offset(lines, msg["pos"])
        end = _offset(lines, msg["endPos"])
        if not bounds[0] <= start < end <= bounds[1]:
            return False
        if msg["kind"] == _UNSOLVED:
            goals.append((start, end))
        elif (msg["kind"] == _UNKNOWN and msg["data"] == f"Unknown identifier `{dependency}`"
              and source[start:end] == dependency):
            missing.append((start, end))
        else:
            return False
    return bool(missing) and all(any(a <= i < j <= b for i, j in missing) for a, b in goals)


def _messages(raw: bytes, source: str, dependency: str, bounds: list[int] | None) -> tuple[str, dict]:
    """Render the bridge's text view separately from evidence. Never reparse message data."""
    errors, display = [], []
    print_line = source.rstrip("\n").count("\n") + 1
    for line in raw.decode("utf-8").split("\n"):
        if not line:
            continue
        msg = json.loads(line)
        if msg["fileName"] != "<stdin>":
            raise ValueError("unexpected diagnostic origin")
        pos, data = msg["pos"], msg["data"]
        if msg["severity"] == "error":
            errors.append(msg)
            display.append(f"<stdin>:{pos['line']}:{pos['column']}: error: {data}\n")
        elif msg["severity"] == "information" and msg["kind"] == "[anonymous]":
            # Only the bridge's final #print and the trusted inspector need
            # information output. In particular a trace is never an error.
            if pos["line"] == print_line or data.startswith("M4CHECK "):
                display.append(data.rstrip("\n") + "\n")
    text = "".join(display)
    return text, {
        "stdout_chars": len(text), "stderr_chars": 0,
        "single_unsolved": len(errors) == 1 and errors[0]["kind"] == _UNSOLVED,
        "lost_dependency": _lost(errors, source, dependency, bounds),
    }


def command(lean: list[str], dependency: str = "", bounds: tuple[int, int] | None = None) -> list[str]:
    return [sys.executable, "-I", "-S", str(Path(__file__).resolve()), dependency,
            json.dumps(bounds), *lean, "--json"]


def unpack(result: dict) -> dict:
    if result.get("exit_code") == 1:
        stderr, marker, summary = result["stderr"].rpartition(_FOOTER)
        if marker:
            result["stderr"] = stderr
            result["diagnostics"] = json.loads(summary)
        else:
            result["diagnostics"] = {}
    return result


if __name__ == "__main__":
    source = sys.stdin.buffer.read()
    proc = subprocess.run(sys.argv[3:], input=source, capture_output=True)
    try:
        if proc.stderr:
            raise ValueError("unstructured compiler output")
        text, summary = _messages(proc.stdout, source.decode(), sys.argv[1], json.loads(sys.argv[2]))
    except (KeyError, TypeError, ValueError, IndexError):
        # Never forward unstructured bytes as an axiom receipt or a footer.
        text = ""
        summary = dict(single_unsolved=False, lost_dependency=False, invalid_stream=True)
    sys.stdout.buffer.write(text.encode())
    if proc.returncode == 1:
        sys.stderr.buffer.write((_FOOTER + json.dumps(summary)).encode("ascii"))
    sys.exit(proc.returncode)
