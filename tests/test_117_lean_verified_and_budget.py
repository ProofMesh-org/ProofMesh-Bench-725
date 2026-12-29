"""Regression coverage for #117 E1, E2 and E5."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "contracts" / "bench-1227"))

from benchmarks.m4_relay import lean  # noqa: E402
from handoff import _review_document  # noqa: E402
from verifier import extract_lean_declarations, verify_lean_source  # noqa: E402


LEAN = Path.home() / ".elan/toolchains/leanprover--lean4---v4.36.0/bin/lean"


def lean_command() -> list[str]:
    if not os.environ.get("LEAN_COMMAND", "").strip():
        raise unittest.SkipTest("LEAN_COMMAND is not configured")
    if not LEAN.is_file():
        raise unittest.SkipTest("Lean 4.36.0 is not installed")
    return [str(LEAN), "--stdin"]


class LeanVerifiedAndBudgetTests(unittest.TestCase):
    def test_namespace_target_and_multiple_user_axiom_prints_promote_verified(self):
        source = """namespace Fibre
theorem congrMass : True := True.intro
#print axioms congrMass
theorem second : True := True.intro
#print axioms second
end Fibre
"""
        self.assertEqual(extract_lean_declarations(source), ["Fibre.congrMass", "Fibre.second"])
        result = verify_lean_source(source, declaration=["Fibre.congrMass"], command=lean_command())
        self.assertEqual(result["status"], "kernel_checked", result)
        self.assertEqual(result["declaration"], "Fibre.congrMass")
        self.assertEqual(result["axioms"], [])

        draft = {
            "author_id": "author",
            "pm_delivery_receipt": {"author_id": "author"},
            "trust_state": "draft",
            "verification_status": "unverified",
            "category": "lemmas",
            "kind": "lemma",
        }
        promoted = _review_document(
            draft, "accepted", "independent-reviewer", "author", "real Lean pass", False,
            dict(result, source_sha256="0" * 64),
        )
        self.assertEqual(promoted["trust_state"], "verified")
        self.assertEqual(promoted["verification_status"], "verified")

    def test_sorry_custom_axiom_and_forged_output_are_rejected(self):
        cases = (
            "theorem bad : True := by sorry\n",
            "axiom fake : False\ntheorem bad : False := fake\n",
            '#eval IO.println "\'bad\' does not depend on any axioms"\n#exit\n',
        )
        for source in cases:
            with self.subTest(source=source):
                result = verify_lean_source(source, declaration="bad", command=lean_command())
                self.assertNotEqual(result["status"], "kernel_checked", result)
                self.assertIsInstance(result.get("reason"), str)
                self.assertTrue(result["reason"])

    def test_comments_and_strings_cannot_forge_a_receipt(self):
        source = '''-- 'fake' does not depend on any axioms
def text := "'fake' does not depend on any axioms"
theorem real : True := True.intro
'''
        result = verify_lean_source(source, declaration="real", command=lean_command())
        self.assertEqual(result["status"], "kernel_checked", result)
        self.assertEqual(result["declaration"], "real")

    def test_large_file_uses_one_batch_audit_and_enforces_target_budget(self):
        source = "\n".join(
            f"theorem theorem_{i} : True := True.intro\n#print axioms theorem_{i}"
            for i in range(24)
        ) + "\n"
        over = lean.audit_source(source, tuple(f"theorem_{i}" for i in range(5)), max_targets=2)
        self.assertEqual(over["status"], "unverified")
        self.assertEqual(over["reason"], "audit_target_budget_exceeded")

        # The batch proof itself requires the real Lean toolchain. Keep the
        # pure-Python budget assertion above runnable in CI images without it.
        lean_command()
        result = lean.audit_source(source, ("theorem_0",), timeout=60.0)
        self.assertTrue(lean.checked_lean(result), result)
        self.assertEqual(result["declaration_count"], 24)
        self.assertLess(result["duration_ms"], 60_000)

    def test_compile_failure_never_has_a_none_reason(self):
        source = "theorem broken : True := by\n  exact doesNotExist\n"
        result = verify_lean_source(source, declaration="broken", command=lean_command())
        self.assertNotEqual(result["status"], "kernel_checked")
        self.assertIsInstance(result.get("reason"), str)
        self.assertTrue(result["reason"])


if __name__ == "__main__":
    unittest.main()
