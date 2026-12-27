#!/usr/bin/env python3
"""1227 研究台（V3.0）Lean 4.36.0 独立核验与三路重放校验器。

复用 `contracts/pm-bridge/local_contract.py` 的 `lean_check`：
- 默认超时放宽至 180s（覆盖三测 `r3-7536/arm_b` 122.84s 实测场景）；
- 支持三路重放：① 原始编译 ② 删除依赖引理（确认下游真实报错）③ 常规替代重编（识别平凡包装）。
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

_PM_BRIDGE_DIR = Path(__file__).resolve().parents[1] / "pm-bridge"
if str(_PM_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(_PM_BRIDGE_DIR))

import local_contract  # noqa: E402

DEFAULT_LEAN_TIMEOUT_SECS = 180.0


def detect_lean_command(explicit_command: list[str] | None = None) -> list[str]:
    """按优先级探测 Lean 命令：显式参数 > `LEAN_COMMAND` 环境变量 > `PM_LEAN_BIN` > PATH。"""
    if explicit_command:
        return list(explicit_command)
    env_cmd = os.environ.get("LEAN_COMMAND", "").strip()
    if env_cmd:
        return shlex.split(env_cmd, posix=(os.name != "nt"))
    if binary := os.environ.get("PM_LEAN_BIN", "").strip():
        return [binary, "--stdin"]
    which_lean = shutil.which("lean")
    if which_lean:
        return [which_lean, "--stdin"]
    return ["lean", "--stdin"]


def verify_lean_source(
    source: str,
    *,
    declaration: str,
    command: list[str] | None = None,
    timeout: float = DEFAULT_LEAN_TIMEOUT_SECS,
) -> dict[str, Any]:
    """执行单份 Lean 源码独立内核校验（拒绝 sorry/admit 及非标准公理）。"""
    cmd = detect_lean_command(command)
    res = local_contract.lean_check(
        source,
        declaration=declaration,
        command=cmd,
        timeout=timeout,
    )
    res["command"] = cmd
    res["declaration"] = declaration
    return res


_DECL = re.compile(r"\s*(?:theorem|lemma|def)\s+([\w.']+)")


def _deleted_dependency(original: str, removed: str, target: str, result: dict) -> str | None:
    """只接受单一声明删除和消费者位置的 Lean 缺名诊断，证据不足则保持未核验。"""
    if result.get("exit_code") != 1 or result.get("stdout_truncated") or result.get("stderr"):
        return None
    before, after = original.splitlines(), removed.splitlines()
    count = len(before) - len(after)
    start = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), len(after))
    if count <= 0 or before[start + count:] != after[start:]:
        return None
    deleted = [m[1] for line in before[start:start + count] if (m := _DECL.match(line))]
    if len(deleted) != 1 or not re.fullmatch(r"[\w.']+", target):
        return None
    consumers = [i for i, line in enumerate(after) if (m := _DECL.match(line)) and m[1] == target]
    if len(consumers) != 1 or consumers[0] < start:
        return None
    first = consumers[0]
    end = next((i for i in range(first + 1, len(after))
                if after[i].strip() and not after[i][0].isspace()), len(after))
    stdout = result.get("stdout", "")
    errors = re.findall(r"^<stdin>:(\d+):\d+: error(?:\([^)]*\))?:", stdout, re.M)
    if not errors or any(not first < int(line) <= end for line in errors):
        return None
    name = re.escape(deleted[0])
    if re.search(rf"(?:Unknown (?:identifier|constant) [`']{name}[`']|"
                 rf"Hint: The identifier `{name}` is unknown)", stdout):
        return deleted[0]
    return None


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
    - `unverified`：缺少 Lean 或任一关键步骤超时；
    - `compile_failed`：原始源码未能通过内核校验或公理检查；
    - `no_downstream_dep`：删除目标引理后仍可通过编译（无真实下游依赖）；
    - `replaceable_wrapper`：删除后报错，但常规替代源码可通过编译且未引入非标准公理；
    - `verified_irreplaceable`：删除后目标缺名且 Lean 确认直接引用，未提供替代。
    """
    cmd = detect_lean_command(command)
    orig = verify_lean_source(original_src, declaration=declaration, command=cmd, timeout=timeout)
    if orig["status"] == "unverified":
        return {
            "verdict": "unverified",
            "declaration": declaration,
            "original": orig,
            "removed": None,
            "replacement": None,
        }
    if orig["status"] != "kernel_checked":
        return {
            "verdict": "compile_failed",
            "declaration": declaration,
            "original": orig,
            "removed": None,
            "replacement": None,
        }

    rem = verify_lean_source(removed_src, declaration=declaration, command=cmd, timeout=timeout)
    result = {"verdict": "unverified", "declaration": declaration,
              "original": orig, "removed": rem, "replacement": None}
    if rem["status"] == "kernel_checked":
        result["verdict"] = "no_downstream_dep"
        return result

    helper = _deleted_dependency(original_src, removed_src, declaration, rem)
    if not helper:
        return result

    # 独立读取消费者的类型和证明项，排除仅供 #check、attribute 或未使用的 tactic 引用。
    marker = secrets.token_hex(16)
    probe = f"""import Lean.Elab.Command
{original_src}
run_cmd do
  let some ci := (← Lean.getEnv).find? `{declaration} | throwError "missing declaration"
  let uses := fun (e : Lean.Expr) => e.getUsedConstants.contains `{helper}
  if uses ci.type || (ci.value? (allowOpaque := true)).any uses then
    Lean.logInfo "{marker}"
"""
    check = verify_lean_source(probe, declaration=declaration, command=cmd, timeout=timeout)
    if check["status"] != "kernel_checked" or marker not in check["stdout"].splitlines():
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
