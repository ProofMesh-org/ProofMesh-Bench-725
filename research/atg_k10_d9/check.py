"""One-command #39 probe with finite-only fallback when M3 is unavailable."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import io
import json
import unittest
from pathlib import Path
from typing import Any

from .finite import run

TASK_ID = "issue39-atg-s5-k10-d9"
CLAIM_ID = "atg-k10-d9-alpha-leakage-consumer"
SLOT_ID = "v4.37.0_mathlib-435c53e9"
M3_INPUT = {
    "identity": "alphaRows(10,9,n).card = rank(flattenInt n) + leakageRows(10,9,n).card",
    "gap_candidate": "alphaRows(10,9,n).card > leakageRows(10,9,n).card",
    "target": "GoldbachATG.IsGoldbachSum n",
}


def _canonical_digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _consumer_probe(atg_root: Path, lean: str) -> dict[str, Any]:
    """Run the fixed Lean consumer audit; unavailable inputs stay unverified."""
    try:
        from research.atg_probe.cli import audit
    except ImportError as exc:
        return {"status": "unverified_probe_unavailable", "error": str(exc)}
    try:
        receipt, code = audit(atg_root, lean)
    except Exception as exc:
        return {"status": "unverified_probe_error", "error": f"{type(exc).__name__}: {exc}"}
    # Keep the durable receipt small: dependency names can exceed 100 KB and
    # machine-local paths must not be persisted in the task report.
    compact = dict(receipt)
    if isinstance(compact.get("dependencies"), dict):
        compact["dependencies"] = {
            name: {key: report.get(key) for key in
                   ("dependency_count", "dependency_names_sha256", "axioms")}
            for name, report in compact["dependencies"].items()
        }
    return {"status": receipt.get("status", "unverified_missing_status"),
            "outcome_code": code, "receipt": compact}


def _formal_goal_leaf_gate() -> dict[str, Any]:
    """Run the repository's independent handoff regression without faking a pass."""
    test_name = (
        "tests.test_m3_review_fixes.TestM3ClosedDerivationPipeline."
        "test_a1b_goal_given_as_fact_is_rejected"
    )
    try:
        importlib.import_module("tests.test_m3_review_fixes")
    except ImportError as exc:
        return {"status": "skip", "reason": str(exc)}

    suite = unittest.defaultTestLoader.loadTestsFromName(test_name)

    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=0).run(suite)
    test_count = result.testsRun
    failure_count = len(result.failures) + len(result.errors)
    skipped = [
        {"test": str(test), "reason": str(reason)}
        for test, reason in result.skipped
    ]
    expected_failures = [str(test) for test, _ in result.expectedFailures]
    unexpected_successes = [str(test) for test in result.unexpectedSuccesses]
    if failure_count:
        status = "failed"
        reason = stream.getvalue().strip() or "A1b regression failed"
    elif expected_failures:
        status = "failed"
        reason = "A1b regression was marked as an expected failure"
    elif unexpected_successes:
        status = "failed"
        reason = "A1b regression unexpectedly succeeded"
    elif test_count == 0:
        status = "skip"
        reason = "A1b regression loader found no tests"
    elif skipped:
        status = "skip"
        reason = "; ".join(item["reason"] for item in skipped)
    elif test_count == 1 and result.wasSuccessful():
        status = "passed"
        reason = None
    else:
        status = "failed"
        reason = stream.getvalue().strip() or "A1b regression did not complete successfully"
    return {
        "status": status,
        "tests_run": test_count,
        "failures": failure_count,
        "skipped": skipped,
        "expected_failures": expected_failures,
        "unexpected_successes": unexpected_successes,
        "reason": reason,
    }



def _run_m3_probe(inputs: dict[str, str] | None = None,
                  source_binding: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Run M3 API checks, or return None when the worktree lacks those modules."""
    try:
        from research.amplifier.derivation_check import verify_derivation
        from research.amplifier.discovery import TheoremNode, discover_routes
        from research.amplifier.tier2_audit import check_cross_slot_bridge
    except ImportError:
        return None

    inputs = inputs or M3_INPUT
    split = inputs["identity"]
    gap = inputs["gap_candidate"]
    rank = "0 < rank(flattenInt n)"
    goal = inputs["target"]

    rank_to_goldbach = TheoremNode(
        "rank_to_goldbach",
        "v4.37.0_mathlib-435c53e9",
        "rank_flattenInt_eq",
        (rank,),
        goal,
    )
    missing_gap = discover_routes(
        available_facts=[split],
        goal=goal,
        nodes=[rank_to_goldbach],
        max_depth=3,
        max_bridges=8,
    )
    blocked_bridges = [
        route for route in missing_gap["routes"] if route.get("bridge_lemma")
    ]
    assert blocked_bridges
    assert all(route["v4_trivial_bridge"] for route in blocked_bridges)

    # Only the split identity plus the separate, unproved gap premise yields rank > 0.
    arithmetic = TheoremNode(
        "omega_from_split_and_gap",
        "v4.37.0_mathlib-435c53e9",
        "Nat arithmetic",
        (split, gap),
        rank,
    )
    conditional = discover_routes(
        available_facts=[split, gap],
        goal=rank,
        nodes=[arithmetic],
        max_depth=2,
    )
    assert conditional["has_closed_route"]

    # Rewriting the unresolved pointwise target as an assumption is reachability only.
    target_leaf = discover_routes(
        available_facts=[gap], goal=gap, nodes=[], max_depth=1
    )
    assert target_leaf["has_closed_route"]
    assert not target_leaf["routes"][0]["path_node_ids"]
    raw_derivation = verify_derivation(
        {"steps": [{"step_id": 0, "fact": gap, "source": "available_fact"}]},
        goal=gap,
        available_facts=[gap],
        nodes=[arithmetic, rank_to_goldbach],
    )

    v5 = check_cross_slot_bridge(
        {
            "slot_id": "v4.37.0_mathlib-435c53e9",
            "primitive_only": False,
            "non_primitive_symbols": ["alphaRows", "leakageRows", "flattenInt"],
        },
        {
            "slot_id": "v4.36.0_mathlib-fc4f59e5",
            "primitive_only": True,
            "non_primitive_symbols": [],
        },
    )
    assert v5["auto_assembly_blocked"]

    return {
        "status": "synthetic_api_fixture",
        "source_binding": source_binding,
        "input": dict(inputs),
        "candidate": {
            "known_identity_fact": split,
            "unproved_extra_condition": gap,
            "target": goal,
            "search_without_gap_routes": len(missing_gap["routes"]),
            "unproved_bridge_candidates": len(blocked_bridges),
            "all_v4_blocked": all(
                route["v4_trivial_bridge"] for route in blocked_bridges
            ),
            "v4_reason_codes": sorted(
                {
                    code
                    for route in blocked_bridges
                    for code in route.get("v4_reason_codes", [])
                }
            ),
        },
        "conditional_positive": {
            "premises": [split, gap],
            "conclusion": rank,
            "discover_closed": conditional["has_closed_route"],
            "meaning": (
                "conditioned on the unproved pointwise gap; equivalence to rank "
                "positivity is a reformulation, not an independent gain"
            ),
        },
        "target_rewrite_negative": {
            "assumed_leaf": gap,
            "search_reachable": target_leaf["has_closed_route"],
            "empty_theorem_path": target_leaf["routes"][0]["path_node_ids"],
            "raw_verify_derivation": raw_derivation["ok"],
            "counts_as_difficulty_drop": False,
            "formal_m3_handoff_regression": _formal_goal_leaf_gate(),
        },
        "v5": v5,
        "full_provenance_dispatch_receipt": "requires pinned atlas provenance inputs",
    }


def build_receipt(*, atg_root: Path | None = None, lean: str = "lean") -> dict[str, Any]:
    """Return the reproducible finite result and optional M3 API evidence."""
    conditional_checks = 0
    for rank in range(101):
        for leakage in range(101):
            alpha = rank + leakage
            assert (alpha > leakage) == (rank > 0)
            conditional_checks += 1

    pin_root = atg_root or Path(__file__).resolve().parents[3] / "atg-pin"
    consumer = _consumer_probe(pin_root, lean)
    pin = consumer.get("receipt", {}).get("pin", {})
    try:
        from research.atg_probe.cli import (EXPECTED_HEAD, EXPECTED_LEAN_TOOLCHAIN,
                                             EXPECTED_MATHLIB_REV, PROBE_SHA256,
                                             SOURCE_SHA256, DECL_SHA256)
        expected_probe = dict(PROBE_SHA256)
        expected_lock = (pin.get("head") == EXPECTED_HEAD
                         and pin.get("lean_toolchain") == EXPECTED_LEAN_TOOLCHAIN
                         and pin.get("mathlib_rev") == EXPECTED_MATHLIB_REV
                         and pin.get("source", {}).get("file_sha256") == SOURCE_SHA256
                         and pin.get("source", {}).get("alpha_rank_split_sha256") == DECL_SHA256["alpha_rank_split"]
                         and pin.get("source", {}).get("leakage_factor_bound_sha256") == DECL_SHA256["leakage_factor_bound"])
        actual_probe = consumer.get("receipt", {}).get("probe_sha256")
        probe_matches = actual_probe == expected_probe
    except ImportError:
        expected_lock = False
        probe_matches = False
        expected_probe = {}
    audit_receipt = consumer.get("receipt", {})
    checks = audit_receipt.get("checks", {})
    positive_ok = checks.get("positive_typecheck", {}).get("returncode") == 0
    negative = checks.get("target_rewrite_negative", {})
    negative_ok = (negative.get("returncode", 0) != 0
                   and negative.get("expected_rejection") is True
                   and negative.get("diagnostic_matches_locked_target_line") is True)
    dependencies = audit_receipt.get("dependencies", {})
    dependency_ok = all(
        isinstance(dependencies.get(name), dict)
        and isinstance(dependencies[name].get("dependency_count"), int)
        and dependencies[name]["dependency_count"] > 0
        and isinstance(dependencies[name].get("dependency_names_sha256"), str)
        and len(dependencies[name]["dependency_names_sha256"]) == 64
        and isinstance(dependencies[name].get("axioms"), list)
        and bool(dependencies[name]["axioms"])
        for name in ("alpha_rank_split", "leakage_factor_bound")
    )
    trusted_success = (consumer.get("status") == "verified_consumer_probe"
                       and consumer.get("outcome_code") == 0 and expected_lock
                       and probe_matches and positive_ok and negative_ok and dependency_ok
                       and isinstance(checks.get("fresh_olean_sha256"), str)
                       and len(checks["fresh_olean_sha256"]) == 64)
    binding = {
        "task_id": TASK_ID,
        "claim_id": CLAIM_ID,
        "slot_id": SLOT_ID,
        "pin": {key: pin.get(key) for key in ("head", "lean_toolchain", "mathlib_rev")},
        "source_sha256": pin.get("source", {}).get("file_sha256"),
        "declarations": {
            "alpha_rank_split": {"name": "GoldbachATG.alpha_rank_split",
                                 "sha256": pin.get("source", {}).get("alpha_rank_split_sha256")},
            "leakage_factor_bound": {"name": "GoldbachATG.leakage_factor_bound",
                                      "sha256": pin.get("source", {}).get("leakage_factor_bound_sha256")},
        },
        "probe_sha256": consumer.get("receipt", {}).get("probe_sha256"),
        "consumer_audit": {
            "status": consumer.get("status"), "success_code": consumer.get("outcome_code"),
            "positive_returncode": consumer.get("receipt", {}).get("checks", {}).get("positive_typecheck", {}).get("returncode"),
            "negative_returncode": consumer.get("receipt", {}).get("checks", {}).get("target_rewrite_negative", {}).get("returncode"),
            "negative_target_matched": consumer.get("receipt", {}).get("checks", {}).get("target_rewrite_negative", {}).get("diagnostic_matches_locked_target_line"),
            "dependency_summary": consumer.get("receipt", {}).get("dependencies", {}),
            "fresh_olean_sha256": consumer.get("receipt", {}).get("checks", {}).get("fresh_olean_sha256"),
        },
        "m3_input": dict(M3_INPUT),
    }
    receipt: dict[str, Any] = {
        "schema": "issue39-k10-d9-probe/v4",
        "binding": {**binding, "sha256": _canonical_digest(binding)},
        "consumer_probe": consumer,
        "consumer_verification": {
            "status": ("verified" if trusted_success else "rejected_binding" if consumer.get("status") == "verified_consumer_probe" else "unverified"),
            "positive_consumer_passed": positive_ok,
            "negative_target_rejected": negative_ok,
            "dependency_summaries_valid": dependency_ok,
            "pin_matches_expected": expected_lock,
            "probe_hashes_match_expected": probe_matches,
            "expected_probe_sha256": expected_probe,
            "declarations": binding["declarations"],
        },
        "finite": run(),
        "conditional_arithmetic": {
            "checked_nonnegative_rank_leak_pairs": conditional_checks,
            "identity": "alpha_count = rank + leakage_count",
            "conditional": "(alpha_count > leakage_count) iff rank > 0",
            "universal_gap_estimate_proved": False,
        },
        "m3_status": "not_available",
        "m3_skip_reason": None,
    }
    m3 = (_run_m3_probe(M3_INPUT, {
        "source_sha256": pin.get("source", {}).get("file_sha256"),
        "declarations": {
            "alpha_rank_split": pin.get("source", {}).get("alpha_rank_split_sha256"),
            "leakage_factor_bound": pin.get("source", {}).get("leakage_factor_bound_sha256"),
        },
    }) if trusted_success else None)
    if m3 is None:
        try:
            importlib.import_module("research.amplifier")
            receipt["m3_skip_reason"] = "M3 skipped because consumer verification did not pass"
        except ImportError as exc:
            receipt["m3_skip_reason"] = f"M3 API unavailable: {exc}"
    else:
        receipt["m3_status"] = m3["status"]
        receipt["m3"] = m3
        receipt["dispatchability"] = {
            "v4": {
                "status": "blocked_by_actual_v4_gate" if m3["candidate"]["unproved_bridge_candidates"] else "no_blocking_v4_route_observed",
                "dispatchable": False if m3["candidate"]["unproved_bridge_candidates"] else None,
                "blocked_candidate_count": m3["candidate"]["unproved_bridge_candidates"],
                "basis": "research.amplifier.discover_routes result and v4 trivial-bridge gate",
            },
            "v5": {
                "status": "blocked_by_actual_v5_gate" if m3["v5"].get("auto_assembly_blocked") else "no_blocking_v5_pair_observed",
                "dispatchable": False if m3["v5"].get("auto_assembly_blocked") else None,
                "auto_assembly_blocked": m3["v5"].get("auto_assembly_blocked"),
                "basis": "research.amplifier.check_cross_slot_bridge result",
            },
            "full_provenance_dispatch": "unverified: pinned atlas/provenance context is not supplied to this command",
        }
    if "dispatchability" not in receipt:
        receipt["dispatchability"] = {
            "v4": {"status": "unverified_m3_unavailable", "dispatchable": None},
            "v5": {"status": "unverified_m3_unavailable", "dispatchable": None},
            "full_provenance_dispatch": "unverified",
        }
    formal_status = (receipt.get("m3", {}).get("target_rewrite_negative", {})
                     .get("formal_m3_handoff_regression", {}).get("status", "unavailable"))
    receipt["summary"] = {
        "binding": receipt["consumer_verification"]["status"],
        "finite": "completed" if receipt.get("finite", {}).get("witnesses_checked", 0) > 0 else "unverified",
        "v4": receipt["dispatchability"]["v4"]["status"],
        "v5": receipt["dispatchability"]["v5"]["status"],
        "formal": formal_status,
        "m3_boundary": "synthetic candidate API diagnostic; not pinned-atlas dispatch evidence",
    }
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="issue39_receipt.json")
    parser.add_argument("--atg-root", type=Path,
                        default=Path(__file__).resolve().parents[3] / "atg-pin")
    parser.add_argument("--lean", default="lean", help="trusted Lean 4.37 executable; never runs Lake")
    args = parser.parse_args(argv)
    receipt = build_receipt(atg_root=args.atg_root, lean=args.lean)
    output = Path(args.out)
    output.write_text(
        json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    if "schema" not in receipt:
        print(json.dumps(receipt, ensure_ascii=False))
        return 1
    print(json.dumps({
        "schema": receipt["schema"],
        "binding": receipt["binding"],
        "consumer_verification": receipt["consumer_verification"],
        "consumer_probe_status": receipt["consumer_probe"]["status"],
        "dispatchability": receipt["dispatchability"],
        "m3_status": receipt["m3_status"],
        "summary": receipt["summary"],
        "receipt_written": str(output),
    }, ensure_ascii=False))
    formal = receipt.get("m3", {}).get("target_rewrite_negative", {}).get("formal_m3_handoff_regression", {})
    return 1 if (formal.get("status") != "passed"
                 or receipt["consumer_verification"]["status"] != "verified"
                 or receipt.get("consumer_probe", {}).get("outcome_code") != 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
