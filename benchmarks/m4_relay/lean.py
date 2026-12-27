"""Lean 4.36 audit probes. The removed and routine variants are always generated here."""

from __future__ import annotations

import re
from functools import lru_cache

from .runtime import handoff, lean_command, verifier

# Check the *entire* local environment, including definitions not used by the last theorem.
# The original source is compiled separately so imports for inspection cannot repair it.
_IMPORTS = "import Lean.Elab.Command\nimport Lean.Util.CollectAxioms\n"
_INSPECT = """
open Lean in
run_cmd do
  let env ← getEnv
  let names := env.constants.foldStage2 (fun ns n _ => ns.push n) (#[] : Array Name)
  let mut used := #[]
  for n in names do
    let axs ← collectAxioms n
    unless axs.all (fun a => [``propext, ``Classical.choice, ``Quot.sound].contains a) do
      throwError "nonstandard axioms on {n}: {axs}"
    for a in axs do
      unless used.contains a do used := used.push a
  let summary := String.intercalate " " (used.toList.map toString)
  IO.println s!"M4CHECK {names.size} {summary}"
"""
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
def audit_source(source: str) -> dict:
    if _UNSAFE.search(source):
        return {"status": "rejected", "reason": "placeholder, axiom or unsupported metaprogram"}
    raw = verify(source + _SENTINEL, "m4KernelWitness")
    if not checked_lean(raw):
        return _receipt(raw)
    inspect = verify(_IMPORTS + source + _INSPECT + _SENTINEL, "m4KernelWitness")
    result = _receipt(inspect)
    if checked_lean(inspect):
        markers = [line.split() for line in inspect["stdout"].splitlines() if line.startswith("M4CHECK ")]
        if len(markers) != 1:
            return {"status": "unverified", "reason": "missing or ambiguous axiom probe"}
        _, count, *axioms = markers[0]
        result.update(declaration_count=int(count), axioms=sorted(axioms))
    return dict(result, original=_receipt(raw))


def theorem_header(name: str, statement: str) -> str:
    return f"theorem {name} : {statement} :="


def check_claim(source: str, name: str, statement: str) -> bool:
    if not checked_lean(audit_source(source)) or _UNSAFE.search(statement):
        return False
    # The harness adds the registered type as a fresh obligation, outside the proof.
    return checked_lean(verify(source + f"\nexample : {statement} := @{name}\n", name))


def replay(source: str, upstream: str, name: str, statement: str, spec: dict) -> dict:
    """Require a real direct proof-term edge, targeted ablation, routine failure and clean redo."""
    dep = spec["dependency"]
    header = theorem_header(name, statement)
    downstream = source.removeprefix(upstream).lstrip()
    if not (upstream.strip() and source.startswith(upstream) and downstream.startswith(header)
            and checked_lean(audit_source(upstream)) and checked_lean(audit_source(source))
            and checked_lean(verify(upstream, dep))):
        return {"verified": False, "reason": "expected byte-identical upstream and frozen theorem header"}
    edge_check = (
        f"  let some (.thmInfo thm) := env.find? `{name} | throwError \"missing conclusion\"\n"
        f"  unless thm.value.getUsedConstants.contains `{dep} do throwError \"no proof edge\"\n"
        f"  unless names.contains `{dep} do throwError \"non-local dependency\"\n"
    )
    edge = verify(_IMPORTS + source + _INSPECT + edge_check + _SENTINEL, name)
    # Merely renaming a theorem that already closed the registered goal is no joint advance.
    upstream_only = verify(upstream + f"\nexample : {statement} := @{dep}\n", dep)
    distinct = (upstream_only.get("exit_code") == 1
                and "error: Type mismatch" in upstream_only.get("stdout", ""))
    # Keep the goal fixed. Never accept a worker-supplied, deliberately broken ablation.
    result = verifier.three_way_replay(source, downstream, header + " " + _ROUTINE,
                                       declaration=name, command=lean_command())
    removed, routine = result["removed"] or {}, result["replacement"] or {}
    lost_dep = (removed.get("exit_code") == 1
                and f"Unknown identifier `{dep}`" in removed.get("stdout", ""))
    failed_routine = (routine.get("exit_code") == 1
                      and "error: unsolved goals" in routine.get("stdout", "")
                      and routine["stdout"].count("error") == 1)
    redo_src = header + " " + spec["redo_proof"] + "\n"
    redo = audit_source(redo_src)
    if checked_lean(redo):
        redo = verify(redo_src, name)
    passed = (result["verdict"] == "verified_irreplaceable" and checked_lean(edge) and distinct
              and lost_dep and failed_routine and checked_lean(redo))
    return {
        "verified": passed, "dependency_in_proof": checked_lean(edge),
        "distinct_from_upstream": distinct,
        "contract_verdict": result["verdict"], "original": _receipt(result["original"]),
        "ablation": dict(_receipt(removed), lost_dependency=lost_dep),
        "trivial_replacement": dict(_receipt(routine), routine_failed=failed_routine),
        "independent_redo": dict(_receipt(redo), redo_by=spec["redo_by"]),
    }
