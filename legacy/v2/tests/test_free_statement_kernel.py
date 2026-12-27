"""单元测试：自由数学陈述 Lean 4.36 内核现场核验器（#90）。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.relation_evidence import free_statement as fs

DEFAULT_LEAN = Path(os.environ.get("PM_LEAN_BIN", ""))
SLOT = ROOT / "research" / "relation_evidence" / "slot.json"

try:
    fs.resolve_lean_cmd(
        slot=json.loads(SLOT.read_text(encoding="utf-8")),
        explicit_bin=DEFAULT_LEAN if str(DEFAULT_LEAN) and DEFAULT_LEAN.is_file() else None,
    )
    LEAN_MISSING = ""
except fs.FreeLeanUnavailable as exc:
    LEAN_MISSING = str(exc)


class FreeStatementStaticTests(unittest.TestCase):
    def test_security_gate_blocks_injection_and_sorry(self) -> None:
        bad_cases = [
            {"goal_proof": "sorry"},
            {"goal_proof": "by admit"},
            {"goal_proof": "exact Lean.ofReduceBool true"},
            {"goal_proof": "native_decide"},
            {"goal_proof": "decide +kernel"},
            {"goal_proof": "run_cmd IO.println \"pwn\""},
            {"goal_proof": "macro_rules | `(tactic| foo) => `(tactic| rfl)"},
            {"goal_proof": "local notation \"x\" => 1"},
            {"goal_proof": "rfl; #eval 1"},
            {"goal_proof": "exact h_bridge -- comment"},
            {"goal_proof": "exact?"},
            {"goal": "1 = 1) := by exact h_bridge hp\r#eval (Nat.succ 41)"},
            {"goal_proof": "run_tac Lean.logInfo m!\"pwn\""},
            {"goal_proof": "dbg_trace \"hi\"; omega"},
            {"goal_proof": "exact «IO».println \"pwn\""},
            {"bridge_conc": "P) (h : sorry) : (P"},
            {"bridge_conc": "P) (Q"},
        ]
        for idx, patch in enumerate(bad_cases):
            req = {
                "schema": fs.REQUEST_SCHEMA,
                "case_id": f"sec-{idx}",
                "mode": "primitive",
                "var_binders": [{"name": "P", "type": "Prop"}, {"name": "Q", "type": "Prop"}],
                "context": [{"name": "hP", "type": "P"}, {"name": "hQ", "type": "Q"}],
                "bridge": {"premises": ["P"], "conclusion": patch.get("bridge_conc", "Q")},
                "goal": patch.get("goal", "P ∧ Q"),
                "proof_hints": {"goal_proof": patch["goal_proof"]} if "goal_proof" in patch else {},
            }
            valid = fs.validate_request(req)
            self.assertTrue(fs.static_security_findings(valid), f"expected security block for {patch}")

    def test_parse_audit_json_requires_unique_nonce_marker(self) -> None:
        marker = "PM725_AUDIT_deadbeef:"
        self.assertIsNone(fs._parse_audit_json('PM725_AUDIT_JSON:{"ok":true}', audit_marker=marker))
        self.assertIsNone(fs._parse_audit_json(f'{marker}{{"a":1}}\n{marker}{{"a":2}}', audit_marker=marker))
        self.assertEqual(fs._parse_audit_json(f'noise\n{marker}{{"ok":true}}', audit_marker=marker), {"ok": True})

    def test_v4_blocks_full_context_restatement_and_premise_echo(self) -> None:
        base = {
            "schema": fs.REQUEST_SCHEMA,
            "case_id": "v4-1",
            "mode": "primitive",
            "var_binders": [{"name": "P", "type": "Prop"}, {"name": "Q", "type": "Prop"}],
            "context": [{"name": "hP", "type": "P"}, {"name": "hQ", "type": "Q"}],
            "bridge": {"premises": ["P", "Q"], "conclusion": "Q"},
            "goal": "P ∧ Q",
        }
        self.assertEqual(fs.v4_degeneracy_reason(fs.validate_request(base)), "v4_trivial_premise_echo")
        restate = dict(base, bridge={"premises": ["P", "Q"], "conclusion": "P ∧ Q"})
        self.assertEqual(fs.v4_degeneracy_reason(fs.validate_request(restate)), "v4_trivial_restatement")
        empty = dict(base, bridge={"premises": [], "conclusion": "P ∧ Q"})
        self.assertEqual(fs.v4_degeneracy_reason(fs.validate_request(empty)), "v4_empty_premises")

    def test_validate_rejects_duplicate_or_reserved_context_names(self) -> None:
        req = {
            "schema": fs.REQUEST_SCHEMA,
            "case_id": "bad-name",
            "mode": "primitive",
            "context": [{"name": "h_bridge", "type": "True"}],
            "bridge": {"premises": ["True"], "conclusion": "True"},
            "goal": "True",
        }
        with self.assertRaises(fs.FreeStatementError):
            fs.validate_request(req)

    def test_slot_path_escape_is_rejected(self) -> None:
        with self.assertRaises(fs.FreeStatementError):
            fs._load_slot_verified(ROOT / ".." / "outside_slot.json", ROOT)


@unittest.skipIf(bool(LEAN_MISSING), f"Lean 4.36 unavailable: {LEAN_MISSING}")
class FreeStatementLeanKernelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lean_bin = DEFAULT_LEAN if str(DEFAULT_LEAN) and DEFAULT_LEAN.is_file() else None
        self._cache_td = tempfile.TemporaryDirectory(prefix="pm725-fs-olean-")
        self.cache_dir = Path(self._cache_td.name)

    def tearDown(self) -> None:
        self._cache_td.cleanup()

    def test_primitive_multi_premise_bridge_supported(self) -> None:
        req = {
            "schema": fs.REQUEST_SCHEMA,
            "case_id": "prim-ok",
            "mode": "primitive",
            "var_binders": [
                {"name": "p", "type": "Nat"},
                {"name": "q", "type": "Nat"},
                {"name": "N", "type": "Nat"},
            ],
            "context": [
                {"name": "hp", "type": "2 ≤ p"},
                {"name": "hq", "type": "2 ≤ q"},
                {"name": "hsum", "type": "N = p + q"},
                {"name": "hdistr", "type": "0 ≤ p"},
            ],
            "bridge": {"premises": ["2 ≤ p", "2 ≤ q", "N = p + q"], "conclusion": "4 ≤ N"},
            "goal": "(4 : Int) ≤ (N : Int)",
            "check_premises_from_context": True,
            "verify_bridge_self_proof": True,
            "check_minimality": True,
            "proof_hints": {
                "bridge_proof": "intro h1 h2 h3; omega",
                "goal_proof": "have h4 := h_bridge hp hq hsum; omega",
            },
        }
        res = fs.verify_free_statement(req, lean_bin=self.lean_bin, repo_root=ROOT)
        self.assertEqual(res["verdict"], "supported", res)
        self.assertEqual(res["reason"], "kernel_checked")
        self.assertTrue(res["kernel_verified"])
        self.assertTrue(res["bridge_self_verified"])
        self.assertTrue(res["bridge_used"])
        self.assertTrue(res["premises_ok"])
        self.assertTrue(res["bridge_self_ok"])
        self.assertEqual(res["disallowed_axioms"], [])
        self.assertEqual(res["hidden_hits"], [])
        # 不应报假阳性 necessary=True；此处各探针在无反例下为 None/inconclusive 或 False
        self.assertTrue(all(m["necessary"] is not True for m in res["minimality"]), res["minimality"])

    def test_all_six_unused_bridge_bypasses_are_rejected(self) -> None:
        bypasses = {
            "let_discard": "let _ := h_bridge; omega",
            "fun_discard": "exact (fun _ => by omega) h_bridge",
            "match_discard": "match h_bridge with | _ => omega",
            "id_fun_discard": "exact id (fun _ => by omega) h_bridge",
            "let_used_in_dead_branch": "let h := h_bridge; exact (fun _ => by omega) h",
            "have_used_in_eq_refl": "have _ := @Eq.refl _ h_bridge; omega",
            "let_shadow": "let x := h_bridge; let y := (fun _ => (by omega : (4 : Int) ≤ (N : Int))) x; exact y",
            "and_proj_discard": "exact (And.intro (by omega : (4 : Int) ≤ (N : Int)) h_bridge).1",
            "pprod_proj_discard": "let x := PProd.mk (by omega : (4 : Int) ≤ (N : Int)) h_bridge; exact x.1",
        }
        for name, tactic in bypasses.items():
            with self.subTest(bypass=name):
                req = {
                    "schema": fs.REQUEST_SCHEMA,
                    "case_id": f"bypass-{name}",
                    "mode": "primitive",
                    "var_binders": [{"name": "p", "type": "Nat"}, {"name": "q", "type": "Nat"}, {"name": "N", "type": "Nat"}],
                    "context": [
                        {"name": "hp", "type": "2 ≤ p"},
                        {"name": "hq", "type": "2 ≤ q"},
                        {"name": "hsum", "type": "N = p + q"},
                        {"name": "hdistr", "type": "0 ≤ p"},
                    ],
                    "bridge": {"premises": ["2 ≤ p", "2 ≤ q"], "conclusion": "4 ≤ p + q"},
                    "goal": "(4 : Int) ≤ (N : Int)",
                    "require_bridge_used": True,
                    "proof_hints": {"goal_proof": tactic},
                }
                res = fs.verify_free_statement(req, lean_bin=self.lean_bin, repo_root=ROOT)
                self.assertEqual(res["verdict"], "conflict", f"{name}: {res}")
                self.assertEqual(res["reason"], "bridge_unused", f"{name}: {res}")

    def test_false_bridge_blocked_with_self_proof_and_marked_conditional_without(self) -> None:
        base = {
            "schema": fs.REQUEST_SCHEMA,
            "case_id": "false-bridge",
            "mode": "primitive",
            "var_binders": [{"name": "p", "type": "Nat"}],
            "context": [{"name": "hp", "type": "2 ≤ p"}, {"name": "hd", "type": "0 ≤ p"}],
            "bridge": {"premises": ["2 ≤ p"], "conclusion": "False"},
            "goal": "1 = 2",
            "proof_hints": {"goal_proof": "exact False.elim (h_bridge hp)"},
        }
        cond = fs.verify_free_statement(dict(base, verify_bridge_self_proof=False), lean_bin=self.lean_bin, repo_root=ROOT)
        self.assertEqual(cond["verdict"], "supported", cond)
        self.assertEqual(cond["reason"], "conditional_kernel_checked")
        self.assertFalse(cond["bridge_self_verified"])

        strict = fs.verify_free_statement(dict(base, verify_bridge_self_proof=True), lean_bin=self.lean_bin, repo_root=ROOT)
        self.assertNotEqual(strict["verdict"], "supported", strict)
        self.assertFalse(strict["bridge_self_verified"])

    def test_minimality_probe_does_not_report_false_positive_necessary(self) -> None:
        req = {
            "schema": fs.REQUEST_SCHEMA,
            "case_id": "min-fp",
            "mode": "primitive",
            "var_binders": [{"name": "f", "type": "Nat → Nat"}, {"name": "a", "type": "Nat"}, {"name": "b", "type": "Nat"}],
            "context": [{"name": "h1", "type": "a = b"}, {"name": "h2", "type": "0 ≤ a"}, {"name": "h3", "type": "0 ≤ b"}],
            "bridge": {"premises": ["a = b", "0 ≤ a"], "conclusion": "f (a + b) = f (b + a)"},
            "goal": "f (a + b) = f (b + a)",
            "check_premises_from_context": True,
            "verify_bridge_self_proof": True,
            "check_minimality": True,
            "proof_hints": {
                "bridge_proof": "intro _ _; rw [Nat.add_comm]",
                "goal_proof": "exact h_bridge h1 h2",
            },
        }
        res = fs.verify_free_statement(req, lean_bin=self.lean_bin, repo_root=ROOT)
        self.assertEqual(res["verdict"], "supported", res)
        for m in res["minimality"]:
            self.assertFalse(m["necessary"], f"expected redundant premise detected: {res['minimality']}")

    def test_slot_hidden_dependency_blocked_and_legit_bridge_supported(self) -> None:
        bad_req = {
            "schema": fs.REQUEST_SCHEMA,
            "case_id": "slot-hidden-leak",
            "mode": "slot",
            "var_binders": [
                {"name": "R", "type": "Type"},
                {"name": "D", "type": "Parity725.HeathBrownKit.DirichletRing R"},
                {"name": "a", "type": "R"},
                {"name": "b", "type": "R"},
            ],
            "context": [
                {"name": "h_zero", "type": "Parity725.HeathBrownKit.sub D a b = D.zero"},
                {"name": "h_aux", "type": "D.add a D.zero = a"},
            ],
            "bridge": {"premises": ["Parity725.HeathBrownKit.sub D a b = D.zero"], "conclusion": "a = b"},
            "goal": "a = b",
            "hidden_declarations": ["Parity725.HeathBrownKit.eq_of_sub_eq_zero"],
            "allow_full_context_bridge": True,
            "check_premises_from_context": True,
            "verify_bridge_self_proof": True,
            "proof_hints": {
                "bridge_proof": "intro h; exact Parity725.HeathBrownKit.eq_of_sub_eq_zero D h",
                "goal_proof": "exact h_bridge h_zero",
            },
        }
        bad_res = fs.verify_free_statement(bad_req, lean_bin=self.lean_bin, repo_root=ROOT, olean_cache_dir=self.cache_dir)
        self.assertEqual(bad_res["verdict"], "conflict", bad_res)
        self.assertEqual(bad_res["reason"], "hidden_dependency")
        self.assertIn("Parity725.HeathBrownKit.eq_of_sub_eq_zero", bad_res["hidden_hits"])

        good_req = dict(
            bad_req,
            case_id="slot-legit",
            proof_hints={
                "bridge_proof": "intro h; exact (Parity725.HeathBrownKit.sub_eq_zero_iff D a b).mp h",
                "goal_proof": "exact h_bridge h_zero",
            },
        )
        good_res = fs.verify_free_statement(good_req, lean_bin=self.lean_bin, repo_root=ROOT, olean_cache_dir=self.cache_dir)
        self.assertEqual(good_res["verdict"], "supported", good_res)
        self.assertTrue(good_res["kernel_verified"])
        self.assertTrue(good_res["bridge_self_verified"])


if __name__ == "__main__":
    unittest.main()
