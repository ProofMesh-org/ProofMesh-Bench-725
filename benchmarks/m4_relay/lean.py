"""Lean 4.36 audit probes. All ablation and routine variants are generated here."""

from __future__ import annotations

import json
import re
import time
from functools import lru_cache
from pathlib import Path

from . import lean_diagnostics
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
# Keep admission and literal handling identical for M4 and direct verification.
_strip_comments_and_strings = verifier._strip_comments_and_strings
_prohibited = verifier._prohibited
_verifier_source = verifier._verifier_source
DEFAULT_AUDIT_TIMEOUT_SECS = 60.0
MAX_AUDIT_TARGETS = 64


def checked_lean(result: dict | None) -> bool:
    return bool(result and result["status"] == "kernel_checked" and result.get("exit_code") == 0
                and isinstance(result.get("axioms"), list)
                and set(result["axioms"]) <= handoff.STANDARD_LEAN_AXIOMS)


def _receipt(result: dict) -> dict:
    return {k: result[k] for k in ("status", "reason", "exit_code", "axioms", "duration_ms", "diagnostics")
            if k in result}


def verify(source: str, declaration: str, *, timeout: float | None = None) -> dict:
    result = verifier.verify_lean_source(source, declaration=declaration,
                                         command=lean_command(),
                                         timeout=verifier.DEFAULT_LEAN_TIMEOUT_SECS if timeout is None else timeout)
    return lean_diagnostics.unpack(result)


def _check_witness(program: str, timeout: float) -> dict:
    """Only for M4's own witness appended after checking the submitted code."""
    result = verifier.local_contract.lean_check(_verifier_source(program + _SENTINEL),
                                               declaration="m4KernelWitness", command=lean_command(),
                                               timeout=timeout)
    return lean_diagnostics.unpack(verifier._ensure_reason(result))


@lru_cache(maxsize=64)
def _inspect(source: str, name: str = "", statement: str = "True", dependency: str = "",
             timeout: float = DEFAULT_AUDIT_TIMEOUT_SECS) -> dict:
    # Pass the submitted text as data to a trusted Lean driver. A worker cannot
    # change how the target or any of the probe commands are parsed.
    if _prohibited(source) or _prohibited(statement):
        return {"status": "rejected", "reason": "prohibited_lean_construct"}
    args = " ".join(json.dumps(s, ensure_ascii=False) for s in (source, name, statement, dependency))
    result = _check_witness(f"{_PROBE}\nrun_cmd m4Inspect {args}\n", timeout)
    receipt = _receipt(result)
    if checked_lean(result):
        markers = [line[8:] for line in result["stdout"].splitlines() if line.startswith("M4CHECK ")]
        if len(markers) != 1:
            return {"status": "unverified", "reason": "missing or ambiguous kernel probe"}
        receipt.update(json.loads(markers[0]))
    return receipt


@lru_cache(maxsize=64)
def audit_source(source: str, declarations: tuple[str, ...] = (),
                 timeout: float = DEFAULT_AUDIT_TIMEOUT_SECS,
                 max_targets: int = MAX_AUDIT_TARGETS) -> dict:
    """Audit a whole file with a bounded pair of batch Lean processes."""
    if _prohibited(source):
        return {"status": "rejected", "reason": "placeholder, axiom or unsupported metaprogram"}
    if len(declarations) > max_targets:
        return {"status": "unverified", "reason": "audit_target_budget_exceeded",
                "declaration_count": len(declarations)}
    started = time.monotonic()
    checked = verifier._strip_user_axiom_prints(source)
    remaining = max(0.01, timeout - (time.monotonic() - started))
    raw = _check_witness(checked, remaining)
    if not checked_lean(raw):
        result = _receipt(raw)
        result.setdefault("reason", "audit_budget_exceeded" if raw.get("reason") == "timeout"
                          else "lean_audit_failed")
        return result
    remaining = max(0.01, timeout - (time.monotonic() - started))
    result = _inspect(checked, timeout=remaining)
    elapsed = time.monotonic() - started
    if elapsed > timeout:
        return {"status": "unverified", "reason": "audit_budget_exceeded",
                "duration_ms": int(elapsed * 1000)}
    if not checked_lean(result):
        result = _receipt(result)
        result.setdefault("reason", "lean_audit_failed")
        return result
    names = verifier.extract_lean_declarations(source)
    missing = [name for name in declarations
               if name not in names and not any(item.endswith("." + name) for item in names)]
    if missing:
        return {"status": "unverified", "reason": "explicit_declaration_not_found",
                "missing_declarations": missing, "declarations": names}
    return dict(result, declaration_names=names, declarations=list(declarations),
                duration_ms=int(elapsed * 1000), original=_receipt(raw))


def theorem_header(name: str, statement: str) -> str:
    return f"theorem {name} : {statement} :="


def check_claim(source: str, name: str, statement: str) -> bool:
    target = name
    names = verifier.extract_lean_declarations(source)
    matches = [item for item in names if item.endswith("." + name)]
    if name not in names and len(matches) == 1:
        target = matches[0]
    return bool(name and not _prohibited(statement) and checked_lean(audit_source(source, (target,)))
                and checked_lean(_inspect(source, target, statement)))


def _routine_failed(result: dict) -> bool:
    # A timeout, parser error or unrelated failure never establishes non-replaceability.
    if result.get("exit_code") != 1:
        return False
    diagnostic = result.get("diagnostics")
    if diagnostic is None:
        diagnostic = lean_diagnostics.classify(result.get("stdout", ""), result.get("stderr", ""))
    return diagnostic.get("single_unsolved") is True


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


def _ablation(source: str, upstream: str, edge: dict) -> tuple[str, str, tuple[int, int]] | None:
    """Remove only the nominated command. Bind diagnostics to the consumer's proof body."""
    if any(len(edge.get(key, [])) != 1 for key in ("ranges", "declarations", "consumers")):
        return None
    start, stop = edge["declarations"][0]
    rhs, end = edge["ranges"][0]
    first, last = edge["consumers"][0]
    raw = source.encode()
    if not (0 <= start < rhs < end <= stop <= len(upstream.encode()) <= first < last <= len(raw)):
        return None
    # Lean reports UTF-8 byte ranges. Diagnostic columns count characters in
    # the exact text sent to the bridge, including escaped literal values.
    # #113 checks a whole-line deletion against Lean's declaration span.
    # Mask leading doc comments in both input views so the span begins at
    # the theorem keyword. The original file was audited byte-for-byte above.
    block = raw[start:stop].decode()
    keyword = re.match(r"\s*theorem\b", _strip_comments_and_strings(block))
    if not keyword:
        return None
    offset = keyword.end() - len("theorem")
    lead = raw[:start].decode() + re.sub(r"[^\r\n]", " ", block[:offset])
    line = lead.rfind("\n") + 1
    tail = raw[stop:first].decode()
    newline = tail.find("\n")
    if lead[line:].strip() or newline < 0 or tail[:newline].strip():
        return None
    original = _verifier_source(lead + block[offset:] + raw[stop:].decode())
    prefix = lead[:line] + tail[newline + 1:]
    body = raw[first:last].decode()
    removed = _verifier_source(prefix + body + raw[last:].decode())
    before = _verifier_source(prefix)
    through = _verifier_source(prefix + body)
    if not removed.startswith(through) or not through.startswith(before):
        return None
    return original, removed, (len(before), len(through))


def replay(source: str, upstream: str, name: str, statement: str, spec: dict) -> dict:
    """Require a live proof edge, targeted ablation, both routine failures and a clean redo."""
    dep = spec["dependency"]
    header = theorem_header(name, statement)
    downstream = source.removeprefix(upstream).lstrip()
    if not (upstream.strip() and source.startswith(upstream) and downstream.startswith(header)
            and not _prohibited(statement) and checked_lean(audit_source(upstream))
            and checked_lean(audit_source(source)) and checked_lean(verify(upstream, dep))):
        return {"verified": False, "reason": "expected byte-identical upstream and frozen theorem header"}
    edge = _inspect(source, name, statement, dep)
    if not checked_lean(edge):
        return {"verified": False, "contract_verdict": "unverified", "reason": "target or reduction failed"}
    variant = _ablation(source, upstream, edge)
    if variant is None:
        return {"verified": False, "contract_verdict": "unverified", "reason": "ambiguous declaration spans"}
    original, ablated, bounds = variant
    live = edge["direct"] and edge["live"]
    helper = _replace_dependency(source, upstream, name, edge["ranges"])
    result = verifier.three_way_replay(original, ablated,
                                       _verifier_source(header + " " + _ROUTINE),
                                       declaration=name, command=lean_command())
    removed = lean_diagnostics.unpack(result["removed"] or {}, ablated, dep, bounds)
    routine = lean_diagnostics.unpack(result["replacement"] or {})
    lost_dep = removed.get("diagnostics", {}).get("lost_dependency") is True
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
