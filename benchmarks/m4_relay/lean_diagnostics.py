"""Classify only the structured diagnostics from the trusted Lean frontend."""

from __future__ import annotations

import re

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


def _lost(errors: list[dict], source: str, dependency: str, bounds: tuple[int, int] | None) -> bool:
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


def unpack(result: dict, source: str = "", dependency: str = "", bounds: tuple[int, int] | None = None) -> dict:
    """Bind frontend diagnostics to the consumer. Never reparse the display tail."""
    if result.get("exit_code") == 1:
        summary = result.setdefault("diagnostics", {})
        summary["lost_dependency"] = False
        if (result.get("reason") in (None, "lean_compile_failed")
                and not result.get("stderr") and not result.get("stdout_truncated")):
            try:
                summary["lost_dependency"] = _lost(result.get("error_ranges", []), source, dependency, bounds)
            except (KeyError, TypeError, ValueError, IndexError):
                summary["invalid_stream"] = True
    return result
