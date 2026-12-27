"""Lean 4.36 audit probes. All ablation and routine variants are generated here."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from .runtime import handoff, lean_command, verifier

_PROBE = Path(__file__).with_name("ProofProbe.lean").read_text("utf-8")
_SENTINEL = "\ntheorem m4KernelWitness : True := True.intro\n"
_ROUTINE = """by
  first
  | solve | rfl
  | solve | trivial
  | solve | intros <;> simp_all
  | solve | intros <;> omega
  | solve | decide
  | solve | grind
  | done
"""
_UNSAFE = re.compile(r"\b(?:axiom|constant|sorry|admit|sorryAx|native_decide|run_cmd|"
                     r"run_tac|elab|macro|unsafe|initialize|implemented_by|m4KernelWitness)\b|#eval")


def checked_lean(result: dict | None) -> bool:
    return bool(result and result["status"] == "kernel_checked" and result.get("exit_code") == 0
                and isinstance(result.get("axioms"), list)
                and set(result["axioms"]) <= handoff.STANDARD_LEAN_AXIOMS)


def _receipt(result: dict) -> dict:
    return {k: result[k] for k in ("status", "reason", "exit_code", "axioms", "duration_ms") if k in result}


def verify(source: str, declaration: str) -> dict:
    return verifier.verify_lean_source(source, declaration=declaration, command=lean_command())


@lru_cache(maxsize=64)
def _inspect(source: str, name: str = "", statement: str = "True", dependency: str = "") -> dict:
    # Pass the submitted text as data to a trusted Lean driver. A worker cannot
    # change how the target or any of the probe commands are parsed.
    args = " ".join(json.dumps(s, ensure_ascii=False) for s in (source, name, statement, dependency))
    result = verify(f"{_PROBE}\nrun_cmd m4Inspect {args}\n{_SENTINEL}", "m4KernelWitness")
    receipt = _receipt(result)
    if checked_lean(result):
        markers = [line[8:] for line in result["stdout"].splitlines() if line.startswith("M4CHECK ")]
        if len(markers) != 1:
            return {"status": "unverified", "reason": "missing or ambiguous kernel probe"}
        receipt.update(json.loads(markers[0]))
    return receipt


@lru_cache(maxsize=64)
def audit_source(source: str) -> dict:
    if _UNSAFE.search(source):
        return {"status": "rejected", "reason": "placeholder, axiom or unsupported metaprogram"}
    raw = verify(source + _SENTINEL, "m4KernelWitness")
    if not checked_lean(raw):
        return _receipt(raw)
    return dict(_inspect(source), original=_receipt(raw))


def theorem_header(name: str, statement: str) -> str:
    return f"theorem {name} : {statement} :="


def check_claim(source: str, name: str, statement: str) -> bool:
    return bool(name and not _UNSAFE.search(statement) and checked_lean(audit_source(source))
                and checked_lean(_inspect(source, name, statement)))


def _routine_failed(result: dict) -> bool:
    # A timeout, parser error or unrelated failure never establishes non-replaceability.
    return (result.get("exit_code") == 1 and "error: unsolved goals" in result.get("stdout", "")
            and result["stdout"].count("error") == 1)


def _replace_dependency(source: str, upstream: str, name: str, ranges: list) -> dict:
    if len(ranges) != 1:
        return {"status": "unverified", "reason": "ambiguous dependency declaration"}
    start, end = ranges[0]
    raw = source.encode()
    if not (0 <= start < end <= len(upstream.encode()) and raw[start:end].startswith(b":=")):
        return {"status": "unverified", "reason": "dependency outside the sealed prefix"}
    # Preserve the original signature, binder context, other lemmas and entire downstream proof.
    variant = raw[:start] + b":= " + _ROUTINE.encode() + raw[end:]
    return verify(variant.decode(), name)


def replay(source: str, upstream: str, name: str, statement: str, spec: dict) -> dict:
    """Require a live proof edge, targeted ablation, both routine failures and a clean redo."""
    dep = spec["dependency"]
    header = theorem_header(name, statement)
    downstream = source.removeprefix(upstream).lstrip()
    if not (upstream.strip() and source.startswith(upstream) and downstream.startswith(header)
            and not _UNSAFE.search(statement) and checked_lean(audit_source(upstream))
            and checked_lean(audit_source(source)) and checked_lean(verify(upstream, dep))):
        return {"verified": False, "reason": "expected byte-identical upstream and frozen theorem header"}
    edge = _inspect(source, name, statement, dep)
    if not checked_lean(edge):
        return {"verified": False, "contract_verdict": "unverified", "reason": "target or reduction failed"}
    live = edge["direct"] and edge["live"]
    helper = _replace_dependency(source, upstream, name, edge["ranges"])
    result = verifier.three_way_replay(source, downstream, header + " " + _ROUTINE,
                                       declaration=name, command=lean_command())
    removed, routine = result["removed"] or {}, result["replacement"] or {}
    lost_dep = (removed.get("exit_code") == 1
                and f"Unknown identifier `{dep}`" in removed.get("stdout", ""))
    redo_src = header + " " + spec["redo_proof"] + "\n"
    redo = audit_source(redo_src)
    if checked_lean(redo):
        redo = _inspect(redo_src, name, statement)
    verdict = result["verdict"]
    if not live:
        verdict = "no_downstream_dep"
    elif checked_lean(helper):
        verdict = "replaceable_wrapper"
    elif verdict == "verified_irreplaceable" and not (
            edge["distinct"] and lost_dep and _routine_failed(routine)
            and _routine_failed(helper) and checked_lean(redo)):
        verdict = "unverified"
    return {
        "verified": verdict == "verified_irreplaceable", "dependency_in_proof": live,
        "direct_before_reduction": edge["direct"], "distinct_from_upstream": edge["distinct"],
        "contract_verdict": verdict, "original": _receipt(result["original"]),
        "ablation": dict(_receipt(removed), lost_dependency=lost_dep),
        "trivial_replacement": dict(_receipt(routine), routine_failed=_routine_failed(routine)),
        "dependency_replacement": dict(_receipt(helper), routine_failed=_routine_failed(helper)),
        "independent_redo": dict(_receipt(redo), redo_by=spec["redo_by"]),
    }
