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
from secrets import token_hex
from typing import Any

_PM_BRIDGE_DIR = Path(__file__).resolve().parents[1] / "pm-bridge"
if str(_PM_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(_PM_BRIDGE_DIR))

import local_contract  # noqa: E402

DEFAULT_LEAN_TIMEOUT_SECS = 180.0


def detect_lean_command(explicit_command: list[str] | None = None) -> list[str] | None:
    """按优先级探测 Lean 命令：显式参数 > `LEAN_COMMAND` 环境变量 > `PM_LEAN_BIN` > PATH。"""
    if explicit_command:
        return list(explicit_command)
    env_cmd = os.environ.get("LEAN_COMMAND", "").strip()
    if env_cmd:
        return shlex.split(env_cmd, posix=(os.name != "nt"))
    if binary := os.environ.get("PM_LEAN_BIN", "").strip():
        return [binary, "--stdin"]
    which_lean = shutil.which("lean")
    return [which_lean, "--stdin"] if which_lean else None


def verify_lean_source(
    source: str,
    *,
    declaration: str,
    command: list[str] | None = None,
    timeout: float = DEFAULT_LEAN_TIMEOUT_SECS,
) -> dict[str, Any]:
    """执行单份 Lean 源码独立内核校验（拒绝 sorry/admit 及非标准公理）。"""
    start = time.monotonic()
    cmd = detect_lean_command(command)
    if cmd is None:
        return {
            "status": "unverified", "reason": "lean_missing",
            "command": None, "declaration": declaration,
            "duration_ms": None, "detection_ms": (time.monotonic() - start) * 1000,
        }
    res = local_contract.lean_check(
        source,
        declaration=declaration,
        command=cmd,
        timeout=timeout,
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
    """执行三路重放依赖归因校验。

    五态判定 `verdict`：
    - `unverified`：缺少 Lean、超时、删除证据不足或替代失败；
    - `compile_failed`：原始源码未能通过内核校验或公理检查；
    - `no_downstream_dep`：删除目标引理后仍可通过编译（无真实下游依赖）；
    - `replaceable_wrapper`：删除后报错，但常规替代源码可通过编译且未引入非标准公理；
    - `verified_irreplaceable`：删除后目标缺名且 Lean 确认直接引用，未提供替代。
    """
    orig = verify_lean_source(original_src, declaration=declaration, command=command, timeout=timeout)
    result = {"verdict": "unverified", "declaration": declaration,
              "original": orig, "removed": None, "replacement": None}
    if orig["status"] != "kernel_checked":
        if orig["status"] != "unverified":
            result["verdict"] = "compile_failed"
        return result

    cmd = orig.get("command", command)
    rem = verify_lean_source(removed_src, declaration=declaration, command=cmd, timeout=timeout)
    result["removed"] = rem
    if rem["status"] == "kernel_checked":
        result["verdict"] = "no_downstream_dep"
        return result

    helper = _deleted_dependency(original_src, removed_src, declaration, rem, cmd, timeout)
    if not helper:
        return result
    result["dependency"] = helper
    if replacement_src is None:
        result["verdict"] = "verified_irreplaceable"
    else:
        rep = verify_lean_source(replacement_src, declaration=declaration, command=cmd, timeout=timeout)
        result["replacement"] = rep
        if rep["status"] == "kernel_checked":
            result["verdict"] = "replaceable_wrapper"
    return result


_DECL = re.compile(r"\s*(?:theorem|lemma|def)\s+([\w.']+)")


def _missing_name_lines(stdout: str, helper: str) -> list[int]:
    """仅允许缺名和 Lean 4.36 随之产生的目标未解、simp 变量报错。"""
    errors = re.findall(r"^<stdin>:(\d+):\d+: error(?:\([^)\n]*\))?:[ \t]*(.*)$", stdout, re.M)
    missing = False
    for _, message in errors:
        if re.fullmatch(rf"Unknown (?:identifier|constant) [`']{re.escape(helper)}[`']", message):
            missing = True
        elif message == "Function expected at" and f"Hint: The identifier `{helper}` is unknown" in stdout:
            # autoImplicit 会把类型中的缺名报告为函数应用错误。
            missing = True
        elif message not in (
            "unsolved goals",
            f"Invalid argument: Variable `{helper}` is not a proposition or let-declaration",
        ):
            return []
    return [int(line) for line, _ in errors] if missing else []


def _deleted_dependency(
    original: str, removed: str, target: str, result: dict[str, Any],
    command: list[str] | None, timeout: float,
) -> str | None:
    """只接受单一声明删除和消费者位置的 Lean 缺名诊断，证据不足则保持未核验。"""
    if (result["status"] != "rejected" or result.get("exit_code") != 1
            or result.get("stdout_truncated") or result.get("stderr")):
        return None
    before, after = original.splitlines(), removed.splitlines()
    count = len(before) - len(after)
    start = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), len(after))
    if count <= 0 or before[start + count:] != after[start:]:
        return None
    block = before[start:start + count]
    deleted = _DECL.match(block[0])
    if not deleted or any(_DECL.match(line) for line in block[1:]):
        return None
    helper = deleted[1]
    if helper == target or not re.fullmatch(r"[\w.']+", target):
        return None
    consumers = [i for i, line in enumerate(after) if (m := _DECL.match(line)) and m[1] == target]
    if len(consumers) != 1 or consumers[0] < start:
        return None
    first = consumers[0]
    end = next((i for i in range(first + 1, len(after))
                if after[i].strip() and not after[i][0].isspace()), len(after))
    errors = _missing_name_lines(result.get("stdout", ""), helper)
    if not errors or any(not first < line <= end for line in errors):
        return None

    # 用 Lean 的声明范围排除同一删除块中的额外命令，并检查类型或证明项中的直接引用。
    # 探针在原文前增加一行 import，删除后的诊断另需补回 count 行。
    marker = token_hex(16)
    last = start + count - 1
    while not before[last].strip():
        last -= 1
    column = len(block[0]) - len(block[0].lstrip())
    lines = [line + count + 1 for line in errors]
    probe = f"""import Lean.Elab.Command
{original}
run_cmd do
  let some ci := (← Lean.getEnv).find? `{target} | throwError "missing declaration"
  let some h ← Lean.findDeclarationRanges? `{helper} | throwError "missing helper range"
  let some t ← Lean.findDeclarationRanges? `{target} | throwError "missing consumer range"
  let uses := fun (e : Lean.Expr) => e.getUsedConstants.contains `{helper}
  if h.range.pos == ⟨{start + 2}, {column}⟩ && h.range.endPos == ⟨{last + 2}, {len(before[last].rstrip())}⟩ &&
     t.range.pos.line <= {min(lines)} && t.range.endPos.line >= {max(lines)} &&
     (uses ci.type || (ci.value? (allowOpaque := true)).any uses) then
    Lean.logInfo "{marker}"
"""
    check = verify_lean_source(probe, declaration=target, command=command, timeout=timeout)
    if (check["status"] == "kernel_checked" and not check.get("stdout_truncated")
            and marker in check.get("stdout", "").splitlines()):
        return helper
    return None
