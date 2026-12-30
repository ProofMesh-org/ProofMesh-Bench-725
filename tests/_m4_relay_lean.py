"""Real Lean checks for frozen targets, proof dependencies and replay."""

from __future__ import annotations

import tempfile
from pathlib import Path
from textwrap import indent

from benchmarks.m4_relay import demo, lean, lean_diagnostics, replay_audit, runtime


class LeanReplayCases:
    def test_worker_cannot_branch_on_the_frozen_environment(self):
        source = ("def selected : Prop := by first | have _ := m4FrozenTarget; exact False | exact True\n"
                  'local notation "False" => selected\n'
                  "theorem dual : (¬ False) → True := by intro h; trivial\n")
        self.assertTrue(lean.check_claim(source, "dual", "(¬ True) → True"))
        self.assertFalse(lean.check_claim(source, "dual", "(¬ False) → True"))
        statement = "∀ (D : List Nat) (d : Nat), (if d ∈ D then (1 : Nat) else 0) ≤ 1"
        proof = f"theorem membership : {statement} := by intro D d; split <;> decide\n"
        for name in ("m4FrozenTarget", "m4FrozenTarget._proof_1"):
            collision = f"theorem {name} : True := True.intro\n" + proof
            with self.subTest(name=name):
                self.assertTrue(lean.checked_lean(lean.audit_source(collision)))
                self.assertFalse(lean.check_claim(collision, "membership", statement))

    def test_ablation_keeps_other_theorems_and_ignores_forged_trace(self):
        side = "theorem side : True := True.intro\n"
        upstream = demo.UPSTREAM + side
        trace = 'error: Unknown identifier `stepResult`'
        body = (" by\n  first\n  | have _ := side; skip\n"
                f'  | trace "{trace}"\n    trace "{"x" * 3100}"\n'
                "  have spare := side\n  first\n  | intro f hz h n\n"
                "    rw [stepResult f h n, hz, Nat.zero_add]\n"
                "  | intro f hz h n\n    induction n with\n"
                "    | zero => exact hz\n    | succ n ih => rw [h, ih]\n")
        downstream = lean.theorem_header("conclusion", demo.PROP) + body
        removed = runtime.verifier.verify_lean_source(downstream, declaration="conclusion", command=lean.lean_command())
        self.assertEqual(removed["exit_code"], 1)
        result = lean_diagnostics.unpack(removed, downstream, "stepResult", (0, len(downstream)))
        self.assertFalse(result["diagnostics"]["lost_dependency"])
        result = lean.replay(upstream + downstream, upstream, "conclusion", demo.PROP,
                             dict(dependency="stepResult", redo_by="other", redo_proof=demo.REDO))
        self.assertEqual(result["contract_verdict"], "no_downstream_dep")
        self.assertTrue(lean.checked_lean(result["ablation"]))
        self.assertFalse(result["verified"])

    def test_ablation_requires_the_nominated_error_in_the_consumer(self):
        code = "theorem consumer : True := helper\n"
        for text, end, expected in ((code, len(code), True), (code, 8, False),
                                    (code + "def bad : Nat := false\n", len(code), False)):
            with self.subTest(end=end, extra=text != code):
                raw = runtime.verifier.verify_lean_source(text, declaration="consumer", command=lean.lean_command())
                result = lean_diagnostics.unpack(raw, text, "helper", (0, end))
                self.assertEqual(result["diagnostics"]["lost_dependency"], expected)

    def test_frozen_target_keeps_decidable_membership_auxiliary_proofs(self):
        statement = "∀ (D : List Nat) (d : Nat), (if d ∈ D then (1 : Nat) else 0) ≤ 1"
        source = f"theorem membership : {statement} := by\n  intro D d\n  split <;> decide\n"
        self.assertTrue(lean.check_claim(source, "membership", statement))
        self.assertFalse(lean.check_claim(source, "membership", statement.replace("≤ 1", "≤ 0")))
        self.assertFalse(lean.check_claim('local notation "False" => True\ntheorem fake : False := True.intro\n',
                                          "fake", "False"))

    def test_long_lean_errors_are_classified_before_bridge_truncation(self):
        # A single large numeral keeps elaboration cheap while forcing a long goal.
        statement = "∀ n : Nat, n = " + "1" * 3600
        source = lean.theorem_header("lengthy", statement) + " " + lean._ROUTINE
        result = lean.verify(source, "lengthy")
        self.assertGreater(result["diagnostics"]["stdout_chars"], 3000)
        self.assertNotIn("error: unsolved goals", result["stdout"])
        self.assertTrue(lean._routine_failed(result))
        self.assertNotIn("stdout", lean._receipt(result))
        # The same tail can also hide an earlier, unrelated error.
        broken = lean.verify("def broken : Nat := false\n" + source, "lengthy")
        self.assertGreater(broken["diagnostics"]["stdout_chars"], 3000)
        self.assertFalse(lean._routine_failed(broken))

    def test_documented_proof_and_strings_pass_real_kernel(self):
        source = r'''-- constant axiom sorry admit /-
/- outer /- constant /- axiom sorry -/ -/ -- nested -/
/-- The test function must be constant on each pair. No axiom, sorry or admit. -/
theorem documented : True := by
  /- /- constant -/ sorry -/ exact True.intro
def literal := "sorry -- /- \" axiom constant admit -/"
def raw := r#"sorry -- /- " axiom constant admit -/"#
theorem same : literal = raw := rfl
'''
        receipt = lean.audit_source(source)
        self.assertTrue(lean.checked_lean(receipt), receipt)
        self.assertEqual(receipt["declaration_count"], 4)
        self.assertEqual(receipt["axioms"], [])
        self.assertTrue(lean.checked_lean(lean.verify(source, "documented")))
        self.assertTrue(lean.check_claim(source, "documented", "True /- sorry -/"))
        self.assertFalse(lean.checked_lean(lean.audit_source(source + "theorem broken : False := by trivial\n")))

    def test_comments_preserve_replay_byte_ranges_and_real_dependency(self):
        upstream = "/-- π is constant. No axiom, sorry or admit. -/\n" + demo.UPSTREAM
        source = upstream + demo.DOWNSTREAM + "-- sorry is not a tactic here\n"
        result = lean.replay(source, upstream, "conclusion", demo.PROP,
                             dict(dependency="stepResult", redo_by="independent", redo_proof=demo.REDO))
        self.assertTrue(result["verified"], result)
        self.assertTrue(result["dependency_in_proof"])
        self.assertTrue(result["dependency_replacement"]["routine_failed"])

    def test_opaque_local_helpers_cannot_hide_discarded_dependencies(self):
        header = lean.theorem_header("conclusion", demo.PROP)
        body = ("by\n  have h := stepResult\n  have main : " + demo.PROP + " := "
                + indent(demo.REDO, "  ").lstrip() + "  exact discardFirst h main\n")
        helper = "theorem discardFirst {P Q : Prop} (_ : P) (q : Q) : Q := q\n"
        upstream = demo.UPSTREAM + helper
        source = upstream + header + " " + body
        result = lean.replay(source, upstream, "conclusion", demo.PROP,
                             dict(dependency="stepResult", redo_by="separate", redo_proof=demo.REDO))
        self.assertTrue(result["direct_before_reduction"])
        self.assertFalse(result["dependency_in_proof"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["contract_verdict"], "no_downstream_dep")
        # Chase nested declarations too. A real use through an identity helper
        # must survive, so rejecting every submitted helper would fail this test.
        wrapper = "theorem wrap {P Q : Prop} (p : P) (q : Q) : Q := discardFirst p q\n"
        nested = (demo.UPSTREAM + helper.replace("theorem", "def") + wrapper + header + " "
                  + body.replace("discardFirst", "wrap"))
        keep = "theorem retain {P : Prop} (p : P) : P := p\n"
        genuine = demo.UPSTREAM + keep + demo.DOWNSTREAM.replace("stepResult f", "(retain stepResult) f")
        for text, expected in ((nested, False), (genuine, True)):
            probe = lean._inspect(text, "conclusion", demo.PROP, "stepResult")
            self.assertTrue(lean.checked_lean(probe))
            self.assertTrue(probe["direct"])
            self.assertEqual(probe["live"], expected)

    def test_p0_1_dead_binding_and_discarded_projection_never_earn_reuse(self):
        upstream = "theorem marker : True := True.intro\n"
        header = lean.theorem_header("conclusion", demo.PROP)
        spec = dict(dependency="marker", redo_by="separate", redo_proof=demo.REDO)
        proofs = [demo.REDO.replace("by\n", "by\n  have unnecessary : True := marker\n"),
                  "And.right (And.intro marker (" + demo.REDO + "))"]
        self.assertTrue(lean.check_claim(header + " " + demo.REDO, "conclusion", demo.PROP))
        for proof in proofs:
            source = upstream + header + " " + proof
            result = lean.replay(source, upstream, "conclusion", demo.PROP, spec)
            self.assertTrue(result["direct_before_reduction"])
            self.assertFalse(result["dependency_in_proof"])
            self.assertFalse(result["verified"])
            self.assertEqual(result["contract_verdict"], "no_downstream_dep")
            self.assertEqual(result["dependency_replacement"]["status"], "kernel_checked")

    def test_p0_1_replace_the_dependency_while_preserving_the_downstream_proof(self):
        upstream = "theorem easy (n : Nat) : n = n := by rfl\n"
        proof = ("by\n  intro f hz h n\n  have main : f n = n := by\n"
                 "    induction n with\n    | zero => exact hz\n    | succ n ih => rw [h, ih]\n"
                 "  exact Eq.trans main (easy n)\n")
        source = upstream + lean.theorem_header("conclusion", demo.PROP) + " " + proof
        result = lean.replay(source, upstream, "conclusion", demo.PROP,
                             dict(dependency="easy", redo_by="separate", redo_proof=demo.REDO))
        self.assertTrue(result["dependency_in_proof"])
        self.assertTrue(result["trivial_replacement"]["routine_failed"])
        self.assertTrue(lean.checked_lean(result["dependency_replacement"]))
        self.assertEqual(result["contract_verdict"], "replaceable_wrapper")
        self.assertFalse(result["verified"])

    def test_p1_5_frozen_proposition_survives_worker_notation(self):
        fake = 'local notation "False" => True\ntheorem fake : False := True.intro\n'
        self.assertTrue(lean.checked_lean(lean.audit_source(fake)))
        self.assertTrue(lean.check_claim(fake, "fake", "True"))
        self.assertFalse(lean.check_claim(fake, "fake", "False"))
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "Fake.lean").write_text(fake)
            plan = demo.sample_plan()
            plan["subgoals"]["identity"]["statement"] = "False"
            event = {"claims": [{"goal_id": "identity", "path": "Fake.lean", "declaration": "fake"}]}
            claims = replay_audit._claims(work, plan, event, work, [], {})
            self.assertFalse(claims[0]["kernel_checked"])

    def test_full_lean_file_coverage_and_axioms(self):
        good = "namespace N\ntheorem works : True := by trivial\n#print axioms works\nend N\n"
        self.assertTrue(lean.checked_lean(lean.audit_source(good)))
        classical = lean.audit_source("theorem emChecked (p : Prop) : p ∨ ¬ p := Classical.em p\n")
        self.assertEqual(set(classical["axioms"]), {"Classical.choice", "propext", "Quot.sound"})
        for bad in ["theorem hidden : False := by sorry\n", "axiom fake : False\n",
                    "theorem broken : False := by trivial\n", "theorem h : False := by admit\n"]:
            with self.subTest(bad=bad):
                self.assertFalse(lean.checked_lean(lean.audit_source(bad + good)))
        self.assertFalse(lean.check_claim("theorem ok : True := True.intro", "ok", "False"))

    def test_replay_rejects_routine_wrapper_and_bad_redo(self):
        upstream = "theorem bridge : True := True.intro\n"
        proof = upstream + "theorem useBridge : True := bridge\n"
        spec = dict(dependency="bridge", redo_by="worker", redo_proof="True.intro")
        actual = lean.replay(proof, upstream, "useBridge", "True", spec)
        self.assertEqual(actual["contract_verdict"], "replaceable_wrapper")
        self.assertFalse(actual["verified"])
        spec.update(dependency="stepResult", redo_proof="by sorry")
        actual = lean.replay(demo.UPSTREAM + demo.DOWNSTREAM, demo.UPSTREAM, "conclusion", demo.PROP, spec)
        self.assertFalse(actual["verified"])
        self.assertTrue(actual["dependency_in_proof"])
        self.assertEqual(actual["independent_redo"]["status"], "rejected")
        self.assertFalse(lean.replay(proof, demo.UPSTREAM, "useBridge", "True", spec)["verified"])

    def test_same_statement_relabelled_is_not_joint(self):
        upstream = f"theorem solved : {demo.PROP} := {demo.REDO}\n"
        proof = upstream + f"theorem renamed : {demo.PROP} := solved\n"
        result = lean.replay(proof, upstream, "renamed", demo.PROP,
                             dict(dependency="solved", redo_by="other", redo_proof=demo.REDO))
        self.assertFalse(result["distinct_from_upstream"])
        self.assertFalse(result["verified"])
