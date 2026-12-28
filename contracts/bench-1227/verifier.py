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
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_PM_BRIDGE_DIR = Path(__file__).resolve().parents[1] / "pm-bridge"
if str(_PM_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(_PM_BRIDGE_DIR))

import client as pm_bridge
import local_contract  # noqa: E402

DEFAULT_LEAN_TIMEOUT_SECS = 180.0
_LEAN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*")
_DECLARATION = re.compile(
    r"^\s*(?:(?:private|protected|noncomputable|unsafe)\s+)*"
    r"(?:theorem|lemma|def|opaque|abbrev)\s+([A-Za-z_][A-Za-z0-9_'.]*)\b"
)
_NAMESPACE = re.compile(r"^\s*namespace\s+([A-Za-z_][A-Za-z0-9_'.]*)\s*$")
_END = re.compile(r"^\s*end(?:\s+[A-Za-z_][A-Za-z0-9_'.]*)?\s*$")


def _mask_lean_noncode(source: str) -> str:
    """Mask comments and literals while retaining line and byte positions."""
    masked = list(source)
    i, n, depth = 0, len(source), 0
    while i < n:
        start = i
        inert = True
        if depth:
            if source.startswith("/-", i):
                depth += 1
                i += 2
            elif source.startswith("-/", i):
                depth -= 1
                i += 2
            else:
                i += 1
        elif source.startswith("--", i):
            i = source.find("\n", i + 2)
            i = n if i < 0 else i
        elif source.startswith("/-", i):
            depth = 1
            i += 2
        elif source[i] == "r" and (raw := re.match(r'r(#*)"', source[i:])):
            closer = '"' + raw[1]
            i += raw.end()
            end = source.find(closer, i)
            i = n if end < 0 else end + len(closer)
        elif source[i] == '"':
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                elif source[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
        elif source[i] == "'" and (i == 0 or not source[i - 1].isalnum()):
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                elif source[i] == "'":
                    i += 1
                    break
                else:
                    i += 1
        else:
            i += 1
            inert = False
        if inert:
            for j in range(start, min(i, n)):
                if source[j] not in "\r\n":
                    masked[j] = " "
    return "".join(masked)


def _strip_user_axiom_prints(source: str) -> str:
    """Remove complete code lines containing only a user axiom print."""
    masked = _mask_lean_noncode(source)
    result = list(source)
    begin = 0
    for end in range(len(source) + 1):
        if end != len(source) and source[end] not in "\r\n":
            continue
        line = "".join(masked[begin:end])
        if re.fullmatch(r"[ \t]*#print[ \t]+axioms[ \t]+" + _LEAN_NAME.pattern + r"[ \t]*", line):
            for index in range(begin, end):
                if source[index] not in "\r\n":
                    result[index] = " "
        begin = end + 1
    return "".join(result)


def extract_lean_declarations(source: str) -> list[str]:
    """Extract declaration names with a namespace stack in source order."""
    stack: list[list[str]] = []
    names: list[str] = []
    for line in _mask_lean_noncode(source).splitlines():
        namespace = _NAMESPACE.match(line)
        if namespace:
            stack.append(namespace[1].split("."))
            continue
        if _END.match(line):
            if stack:
                stack.pop()
            continue
        declaration = _DECLARATION.match(line)
        if declaration:
            name = declaration[1]
            prefix = [part for group in stack for part in group]
            names.append(name if "." in name or not prefix else ".".join((*prefix, name)))
    return names


def _resolve_declaration(source: str, declaration: str | Sequence[str] | None,
                         declarations: Sequence[str] | None) -> tuple[str | None, list[str]]:
    found = extract_lean_declarations(source)
    requested = list(declarations) if declarations is not None else (
        [declaration] if isinstance(declaration, str) else list(declaration or ()))
    for candidate in requested:
        if candidate in found:
            return candidate, found
        matches = [name for name in found if name.endswith("." + candidate)]
        if len(matches) == 1:
            return matches[0], found
    return (requested[0] if requested else (found[-1] if found else None)), found


def _ensure_reason(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("status") != "kernel_checked" and not result.get("reason"):
        result["reason"] = "lean_compile_failed" if result.get("exit_code") else "lean_verification_failed"
    return result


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
    declaration: str | Sequence[str] | None = None,
    declarations: Sequence[str] | None = None,
    command: list[str] | None = None,
    timeout: float = DEFAULT_LEAN_TIMEOUT_SECS,
    helper: str = "",
    original: str = "",
) -> dict[str, Any]:
    """在独立的 Lean 环境中检查指定声明，可附带重放所需的范围及类型证据。"""
    start = time.monotonic()
    target, found = _resolve_declaration(source, declaration, declarations)
    if not target:
        return {"status": "unverified", "reason": "declaration_not_found", "declarations": found,
                "declaration": None, "duration_ms": int((time.monotonic() - start) * 1000)}
    cmd = detect_lean_command(command)
    if cmd is None:
        configured = command or any(os.environ.get(k, "").strip() for k in ("LEAN_COMMAND", "PM_LEAN_BIN"))
        return {
            "status": "unverified", "reason": "lean_config_error" if configured else "lean_missing",
            "command": None, "declaration": target, "declarations": found,
            "duration_ms": None, "detection_ms": (time.monotonic() - start) * 1000,
        }
    res = local_contract.lean_check(
        _strip_user_axiom_prints(source), declaration=target, command=cmd, timeout=timeout,
        helper=helper, original=original,
    )
    res["command"] = cmd
    res["declaration"] = target
    res["declarations"] = found
    return _ensure_reason(res)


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
    if (result["status"] != "rejected" or result.get("exit_code") != 1
            or result.get("reason") not in (None, "lean_compile_failed")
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
