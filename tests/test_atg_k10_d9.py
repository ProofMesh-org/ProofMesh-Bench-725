"""Regression coverage for the k=10,d=9 conditional candidate."""

from __future__ import annotations

import unittest
from unittest import mock
from pathlib import Path

from research.atg_k10_d9 import check
from research.atg_k10_d9.finite import run


class TestATGK10D9(unittest.TestCase):
    def test_finite_partition_and_bound(self) -> None:
        result = run()
        self.assertEqual(result["even_n_count"], 249)
        self.assertEqual(result["alpha_distinct_p_rows"], 9567)
        self.assertEqual(result["leakage_distinct_p_rows"], 4428)

    @staticmethod
    def _verified_probe_receipt(*, head="74a700e63781b4368f17f884ac9e849b5e3b043a"):
        from research.atg_probe.cli import (PROBE_SHA256, SOURCE_SHA256, DECL_SHA256,
                                             EXPECTED_LEAN_TOOLCHAIN, EXPECTED_MATHLIB_REV)
        summary = {"dependency_count": 321, "dependency_names_sha256": "a" * 64,
                   "axioms": ["propext", "Classical.choice", "Quot.sound"]}
        return {"status": "verified_consumer_probe", "outcome_code": 0, "receipt": {
            "status": "verified_consumer_probe", "probe_sha256": dict(PROBE_SHA256),
            "pin": {"head": head, "lean_toolchain": EXPECTED_LEAN_TOOLCHAIN,
                    "mathlib_rev": EXPECTED_MATHLIB_REV, "source": {
                        "file_sha256": SOURCE_SHA256,
                        "alpha_rank_split_sha256": DECL_SHA256["alpha_rank_split"],
                        "leakage_factor_bound_sha256": DECL_SHA256["leakage_factor_bound"]}},
            "checks": {"positive_typecheck": {"returncode": 0},
                       "target_rewrite_negative": {"returncode": 1, "expected_rejection": True,
                                                   "diagnostic_matches_locked_target_line": True},
                       "fresh_olean_sha256": "b" * 64},
            "dependencies": {"alpha_rank_split": summary, "leakage_factor_bound": summary},
        }}

    def test_receipt_binds_real_consumer_probe_and_slot(self) -> None:
        with mock.patch.object(check, "_consumer_probe", return_value=self._verified_probe_receipt()):
            receipt = check.build_receipt(atg_root=Path("/verified/pin"), lean="/lean")
        self.assertEqual(receipt["consumer_verification"]["status"], "verified")
        self.assertEqual(receipt["m3"]["status"], "synthetic_api_fixture")
        self.assertEqual(receipt["dispatchability"]["v4"]["status"], "blocked_by_actual_v4_gate")
        self.assertEqual(receipt["dispatchability"]["v5"]["status"], "blocked_by_actual_v5_gate")
        self.assertEqual(receipt["summary"], {
            "binding": "verified", "finite": "completed",
            "v4": "blocked_by_actual_v4_gate", "v5": "blocked_by_actual_v5_gate",
            "formal": "passed",
            "m3_boundary": "synthetic candidate API diagnostic; not pinned-atlas dispatch evidence",
        })
        self.assertEqual(receipt["binding"]["declarations"]["alpha_rank_split"]["name"], "GoldbachATG.alpha_rank_split")
        self.assertEqual(receipt["binding"]["m3_input"], check.M3_INPUT)
        self.assertEqual(receipt["binding"]["slot_id"], "v4.37.0_mathlib-435c53e9")
        self.assertEqual(receipt["binding"]["sha256"], check._canonical_digest(
            {key: value for key, value in receipt["binding"].items() if key != "sha256"}))

    def test_missing_probe_inputs_remain_unverified(self) -> None:
        with mock.patch.object(check, "_consumer_probe", return_value={
                "status": "unverified_missing_input", "outcome_code": 2,
                "receipt": {"status": "unverified_missing_input", "missing_inputs": ["olean"]}}), \
             mock.patch.object(check, "_run_m3_probe", return_value=None):
            receipt = check.build_receipt(atg_root=Path("/missing/pin"), lean="/missing/lean")
        self.assertEqual(receipt["consumer_verification"]["status"], "unverified")
        self.assertNotEqual(receipt["consumer_verification"]["status"], "verified")

    def test_pin_mismatch_rejects_consumption_binding(self) -> None:
        with mock.patch.object(check, "_consumer_probe", return_value=self._verified_probe_receipt(head="wrong-pin")), \
             mock.patch.object(check, "_run_m3_probe", return_value=None):
            receipt = check.build_receipt(atg_root=Path("/wrong/pin"), lean="/lean")
        self.assertEqual(receipt["consumer_verification"]["status"], "rejected_binding")

    def test_probe_hash_mismatch_rejects_consumption_binding(self) -> None:
        probe = self._verified_probe_receipt()
        probe["receipt"]["probe_sha256"]["positive"] = "0" * 64
        with mock.patch.object(check, "_consumer_probe", return_value=probe), \
             mock.patch.object(check, "_run_m3_probe", return_value=None):
            receipt = check.build_receipt(atg_root=Path("/wrong/probe"), lean="/lean")
        self.assertEqual(receipt["consumer_verification"]["status"], "rejected_binding")

    def test_missing_positive_negative_or_dependency_evidence_rejects_success_claim(self) -> None:
        for field in ("positive", "negative", "dependency"):
            fixture = self._verified_probe_receipt()
            if field == "positive":
                fixture["receipt"]["checks"].pop("positive_typecheck")
            elif field == "negative":
                fixture["receipt"]["checks"].pop("target_rewrite_negative")
            else:
                fixture["receipt"]["dependencies"].pop("leakage_factor_bound")
            with self.subTest(field=field), mock.patch.object(check, "_consumer_probe", return_value=fixture):
                receipt = check.build_receipt(atg_root=Path("/incomplete/pin"), lean="/lean")
            self.assertNotEqual(receipt["consumer_verification"]["status"], "verified")

    def test_actual_statement_v4_v5_api(self) -> None:
        try:
            from research.amplifier.discovery import TheoremNode, discover_routes
            from research.amplifier.tier2_audit import check_cross_slot_bridge
        except ImportError as exc:
            self.skipTest(f"M3 API unavailable in this worktree: {exc}")

        split = (
            "alphaRows(10,9,n).card = rank(flattenInt n) + "
            "leakageRows(10,9,n).card"
        )
        gap = "alphaRows(10,9,n).card > leakageRows(10,9,n).card"
        rank = "0 < rank(flattenInt n)"
        goal = "GoldbachATG.IsGoldbachSum n"
        rank_goal = TheoremNode(
            "rank_goal",
            "v4.37.0_mathlib-435c53e9",
            "rank_flattenInt_eq",
            (rank,),
            goal,
        )
        result = discover_routes(
            available_facts=[split],
            goal=goal,
            nodes=[rank_goal],
            max_depth=3,
            max_bridges=8,
        )
        bridges = [route for route in result["routes"] if route.get("bridge_lemma")]
        self.assertTrue(bridges)
        self.assertTrue(all(route["v4_trivial_bridge"] for route in bridges))

        arithmetic = TheoremNode(
            "omega",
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
        self.assertTrue(conditional["has_closed_route"])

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
        self.assertTrue(v5["auto_assembly_blocked"])

    def test_target_as_assumption_is_only_reachability(self) -> None:
        try:
            from research.amplifier.derivation_check import verify_derivation
            from research.amplifier.discovery import discover_routes
        except ImportError as exc:
            self.skipTest(f"M3 API unavailable in this worktree: {exc}")

        gap = "alphaRows(10,9,n).card > leakageRows(10,9,n).card"
        result = discover_routes(
            available_facts=[gap], goal=gap, nodes=[], max_depth=1
        )
        self.assertTrue(result["has_closed_route"])
        self.assertEqual(result["routes"][0]["path_node_ids"], [])
        derivation = {
            "steps": [{"step_id": 0, "fact": gap, "source": "available_fact"}]
        }
        checked = verify_derivation(
            derivation, goal=gap, available_facts=[gap], nodes=[]
        )
        self.assertTrue(checked["ok"])
        # This is reachability only; the formal A1b handoff gate rejects goal-as-leaf.


if __name__ == "__main__":
    unittest.main()
