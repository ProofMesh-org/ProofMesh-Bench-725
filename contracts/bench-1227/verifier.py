#!/usr/bin/env python3
"""1227 研究台（V3.0）Lean 4.36.0 独立核验与三路重放校验器。

复用 `contracts/pm-bridge/local_contract.py` 的 `lean_check`：
- 默认超时放宽至 180s（覆盖三测 `r3-7536/arm_b` 122.84s 实测场景）；
- 支持三路重放：① 原始编译 ② 删除依赖引理（确认下游真实报错）③ 常规替代重编（识别平凡包装）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

_PM_BRIDGE_DIR = Path(__file__).resolve().parents[1] / "pm-bridge"
if str(_PM_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(_PM_BRIDGE_DIR))

import client as pm_bridge
import local_contract  # noqa: E402

DEFAULT_LEAN_TIMEOUT_SECS = 180.0
_WINDOWS_DEFAULT_LEAN = Path(
    r"D:\哥德巴赫\数学\哥德巴赫猜想\lean4-v4.36.0\lean-4.36.0-windows\bin\lean.exe"
)


def detect_lean_command(explicit_command: list[str] | None = None) -> list[str]:
    """按优先级探测 Lean 命令：显式参数 > `LEAN_COMMAND` 环境变量 > 本机直装 Lean 4.36.0 > PATH。"""
    if explicit_command:
        return list(explicit_command)
    env_cmd = os.environ.get("LEAN_COMMAND", "").strip()
    if env_cmd:
        return shlex.split(env_cmd, posix=(os.name != "nt"))
    if _WINDOWS_DEFAULT_LEAN.is_file():
        return [str(_WINDOWS_DEFAULT_LEAN), "--stdin"]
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


def verify_host_leaf(
    pm: pm_bridge.PMBridgeClient,
    delivery: dict[str, Any],
    *,
    command: list[str] | None = None,
) -> dict[str, Any] | None:
    """Recheck a Host-verified named root leaf using only frozen v4 inputs.

    If the Host has no trusted L1 pass, or this client cannot reproduce its
    assembly, the review must remain a human review. No caller receipt is used.
    """
    if (
        pm.dry_run
        or delivery.get("verification_status") != "verified"
        or delivery.get("bench_id") != "lean4-proof"
        or delivery.get("kind") != "leaf_proof"
        or ("outcome" in delivery and delivery["outcome"] != "passed")
    ):
        return None
    try:
        content = delivery["content"]
        if hashlib.sha256(content.encode("utf-8")).hexdigest() != delivery["content_sha256"]:
            return None
        doc = json.loads(content)
        work = pm.get_work(delivery["project_id"], delivery["work_id"])
        if not isinstance(doc, dict) or not isinstance(work, dict):
            return None
        if (
            any(
                work[k] != delivery[k]
                for k in ("project_id", "work_id", "delivery_id", "bench_id", "manifest_version", "lease_epoch")
            )
            or work["work_version"] != delivery["version"]
            or work["kind"] != "theorem_node"
            or work["verification_status"] != "verified"
            or work["manifest"]["bench_id"] != delivery["bench_id"]
            or work["manifest"]["version"] != delivery["manifest_version"]
            or work["manifest"]["delivery_kinds"]["leaf_proof"]["auto_verify_capability"] != "lean4:l1"
            or doc["delivery_kind"] != "leaf_proof"
        ):
            return None
        spec = work["spec"]
        statement, imports, proof = spec["frozen_statement"], spec["imports"], doc["proof_body"]
        # The Host uses a different namespace/contract for goal, helpers and
        # prelude-bearing leaves. Do not guess at their assembled source.
        name = re.match(r"theorem ([A-Za-z_][A-Za-z0-9_'.]*)\s", statement)
        if (
            not name
            or name[1] == "goal"
            or statement != statement.strip()
            or any(s in statement for s in ("--", "/-", "\r", "\n", ":="))
            or spec.get("shared_prelude")
            or doc.get("helpers")
            or doc.get("frozen_statement", statement) != statement
            or doc.get("imports", imports) != imports
            or not isinstance(imports, list)
            or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_'.]*", m) for m in imports)
            or not isinstance(proof, str)
            or not proof.strip()
        ):
            return None
        header = "".join(f"import {module}\n" for module in sorted(set(imports)))
        body = proof.replace("@[simp]", "@[local simp]")
        indented = "\n".join("  " + line if line else "" for line in body.split("\n"))
        source = f"{header}section\n{statement} :=\n{indented}"
        source += "end\n" if source.endswith("\n") else "\nend\n"
        result = verify_lean_source(source, declaration=name[1], command=command)
    except (KeyError, TypeError, ValueError, OSError, pm_bridge.BridgeError):
        return None
    axioms = result.get("axioms")
    if (
        result.get("status") != "kernel_checked"
        or result.get("exit_code") != 0
        or not isinstance(axioms, list)
        or any(ax not in local_contract.AXIOMS for ax in axioms)
    ):
        return None
    result.pop("command", None)
    result.update(
        source_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
        content_sha256=delivery["content_sha256"],
        delivery_id=delivery["delivery_id"],
        version=delivery["version"],
    )
    return result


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
    - `verified_irreplaceable`：删除后报错，且未提供可编译的常规替代（或替代编译失败）。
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
    if rem["status"] == "unverified":
        return {
            "verdict": "unverified",
            "declaration": declaration,
            "original": orig,
            "removed": rem,
            "replacement": None,
        }
    if rem["status"] == "kernel_checked":
        return {
            "verdict": "no_downstream_dep",
            "declaration": declaration,
            "original": orig,
            "removed": rem,
            "replacement": None,
        }

    rep: dict[str, Any] | None = None
    if replacement_src is not None:
        rep = verify_lean_source(replacement_src, declaration=declaration, command=cmd, timeout=timeout)
        if rep["status"] == "unverified":
            return {
                "verdict": "unverified",
                "declaration": declaration,
                "original": orig,
                "removed": rem,
                "replacement": rep,
            }
        if rep["status"] == "kernel_checked":
            return {
                "verdict": "replaceable_wrapper",
                "declaration": declaration,
                "original": orig,
                "removed": rem,
                "replacement": rep,
            }

    return {
        "verdict": "verified_irreplaceable",
        "declaration": declaration,
        "original": orig,
        "removed": rem,
        "replacement": rep,
    }
