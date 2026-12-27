#!/usr/bin/env python3
"""1227 研究台（V3.0）Lean 4.36.0 独立核验与三路重放校验器。

复用 `contracts/pm-bridge/local_contract.py` 的 `lean_check`：
- 默认超时放宽至 180s（覆盖三测 `r3-7536/arm_b` 122.84s 实测场景）；
- 支持三路重放：① 原始编译 ② 删除依赖引理（确认下游真实报错）③ 常规替代重编（识别平凡包装）。
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any

_PM_BRIDGE_DIR = Path(__file__).resolve().parents[1] / "pm-bridge"
if str(_PM_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(_PM_BRIDGE_DIR))

import local_contract  # noqa: E402

DEFAULT_LEAN_TIMEOUT_SECS = 180.0


def _resolve_lean_command(explicit: list[str] | None) -> list[str] | None:
    if explicit:
        argv = [os.fspath(arg) for arg in explicit]
    elif command := os.environ.get("LEAN_COMMAND", "").strip():
        lexer = shlex.shlex(command, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        if os.name == "nt":
            lexer.escape = ""  # Preserve Windows path separators while removing quotes.
        argv = list(lexer)
    elif binary := os.environ.get("PM_LEAN_BIN", "").strip():
        if binary[0] in ("'", '"'):
            if len(binary) < 2 or binary[-1] != binary[0]:
                raise ValueError("unmatched executable quote")
            binary = binary[1:-1]
        argv = [binary, "--stdin"]
    else:
        path = shutil.which("lean")
        return [path, "--stdin"] if path else None
    if not argv or not argv[0].strip() or any("\x00" in arg for arg in argv):
        raise ValueError("invalid Lean command")
    return argv


def detect_lean_command(explicit_command: list[str] | None = None) -> list[str] | None:
    """显式参数 > LEAN_COMMAND > PM_LEAN_BIN > PATH。配置有误时不降级。"""
    try:
        return _resolve_lean_command(explicit_command)
    except ValueError:
        return None


def verify_lean_source(
    source: str,
    *,
    declaration: str,
    command: list[str] | None = None,
    timeout: float = DEFAULT_LEAN_TIMEOUT_SECS,
    helper: str = "",
    original: str = "",
) -> dict[str, Any]:
    """在独立的 Lean 环境中检查指定声明，可附带重放所需的范围及类型证据。"""
    start = time.monotonic()
    cmd = detect_lean_command(command)
    if cmd is None:
        configured = command or any(os.environ.get(k, "").strip() for k in ("LEAN_COMMAND", "PM_LEAN_BIN"))
        return {
            "status": "unverified", "reason": "lean_config_error" if configured else "lean_missing",
            "command": None, "declaration": declaration,
            "duration_ms": None, "detection_ms": (time.monotonic() - start) * 1000,
        }
    res = local_contract.lean_check(
        source, declaration=declaration, command=cmd, timeout=timeout,
        helper=helper, original=original,
    )
    res["command"] = cmd
    res["declaration"] = declaration
    return res


def three_way_replay(
    original_src: str,
    removed_src: str,
    replacement_src: str | None = None,
    *,
    declaration: str,
    command: list[str] | None = None,
    timeout: float = DEFAULT_LEAN_TIMEOUT_SECS,
) -> dict[str, Any]:
    """仅对真实单声明删除归因，区分同型证明未闭合与无法核验的替代。"""
    helper, span, count = _deletion(original_src, removed_src)
    orig = verify_lean_source(original_src, declaration=declaration, command=command,
                              timeout=timeout, helper=helper)
    result = {"verdict": "unverified", "declaration": declaration,
              "original": orig, "removed": None, "replacement": None}
    if orig["status"] != "kernel_checked":
        if orig["status"] != "unverified":
            result["verdict"] = "compile_failed"
        return result

    cmd = orig.get("command", command)
    rem = verify_lean_source(removed_src, declaration=declaration, command=cmd,
                             timeout=timeout, helper=helper, original=original_src)
    result["removed"] = rem
    evidence = orig.get("replay", {})
    if (not helper or helper == declaration or evidence.get("helperSpan") != span
            or not evidence.get("span") or evidence["span"][0] <= span[2]):
        return result
    # Removing a type-level reference may prevent Lean from creating the
    # consumer at all. Map the original verified range into the edited file.
    first, col, last, end = evidence["span"]
    consumer = [first - count, col, last - count, end]
    edited = rem.get("replay", {})
    if edited.get("span", consumer) != consumer or edited.get("helperSpan"):
        return result
    if rem["status"] == "kernel_checked":
        if edited.get("sameType") and not edited.get("direct"):
            result["verdict"] = "no_downstream_dep"
        return result
    if not evidence.get("direct") or not _missing_dependency(rem, helper, consumer):
        return result
    result["dependency"] = helper
    if replacement_src is None:
        result["verdict"] = "verified_irreplaceable"
        return result

    rep = verify_lean_source(replacement_src, declaration=declaration, command=cmd,
                             timeout=timeout, helper=helper, original=original_src)
    result["replacement"] = rep
    check = rep.get("replay", {})
    if not check.get("independent") or not check.get("sameType"):
        return result
    if rep["status"] == "kernel_checked":
        result["verdict"] = "replaceable_wrapper"
    elif _routine_failed(rep, replacement_src):
        result["verdict"] = "verified_irreplaceable"
    return result


def _deletion(original: str, removed: str) -> tuple[str, list[int], int]:
    """定位完整行删除块。重放前再与 Lean 报告的单个声明精确范围核对。"""
    before = original.replace("\r\n", "\n").removesuffix("\n").split("\n")
    after = removed.replace("\r\n", "\n").removesuffix("\n").split("\n")
    count = len(before) - len(after)
    start = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), len(after))
    if count <= 0 or before[start + count:] != after[start:]:
        return "", [], 0
    end = start + count - 1
    while start <= end and not before[start].strip():
        start += 1
    if start > end:
        return "", [], 0
    while not before[end].strip():
        end -= 1
    match = re.match(r"(\s*)(?:theorem|lemma|def)\s+([\w.']+)", before[start])
    if not match:
        return "", [], 0
    return match[2], [start + 1, len(match[1]), end + 1, len(before[end].rstrip())], count


def _consumer_errors(result: dict[str, Any], span: list[int] | None) -> list[list[Any]]:
    """使用 Lean 的原始位置而非打印文本。行从 1 起，列从 0 起，右端点不含。"""
    if (result["status"] != "rejected" or result.get("exit_code") != 1 or result.get("reason")
            or result.get("stdout_truncated") or result.get("stderr")):
        return []
    errors = result.get("replay", {}).get("errors", [])
    if not span or not all(span[:2] <= error[:2] < span[2:] for error in errors):
        return []
    return errors


def _missing_dependency(result: dict[str, Any], helper: str, consumer: list[int]) -> bool:
    missing = False
    for _, _, kind, message in _consumer_errors(result, consumer):
        if (kind == "lean.unknownIdentifier._namedError" and
                re.match(rf"Unknown (?:identifier|constant) [`']{re.escape(helper)}[`'](?:\n|$)", message)):
            missing = True
        elif message.startswith("Function expected at\n") and f"Hint: The identifier `{helper}` is unknown" in message:
            # autoImplicit 会把类型中的缺名报告为函数应用错误。
            missing = True
        elif (kind != "Tactic.unsolvedGoals" and
              message != f"Invalid argument: Variable `{helper}` is not a proposition or let-declaration"):
            return False
    return missing


def _routine_failed(result: dict[str, Any], source: str) -> bool:
    errors = _consumer_errors(result, result["replay"].get("span"))
    # Lean recovers from an unsolved goal by inserting sorryAx. Explicit
    # placeholders were rejected before launch. No other new axiom is allowed.
    axioms = set(result.get("axioms") or [])
    if len(errors) != 1 or axioms.difference(local_contract.AXIOMS) != {"sorryAx"}:
        return False
    line, col, kind, message = errors[0]
    routine = result["replay"].get("routineSpan")
    if not routine or not routine[:2] <= [line, col] < routine[2:]:
        return False
    if kind == "Tactic.unsolvedGoals":
        # Only the outer by or the final done in a checked first/solve block.
        return [line, col] == routine[:2]
    # This specific simp diagnostic has no named error tag in Lean 4.36.
    lines = source.split("\n")
    return (message == "`simp` made no progress" and 1 <= line <= len(lines)
            and re.match(r"simp\b", lines[line - 1][col:]) is not None)
