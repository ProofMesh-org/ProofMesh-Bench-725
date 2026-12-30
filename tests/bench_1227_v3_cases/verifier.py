"""Lean command resolution and three-way replay cases."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from .support import detect_lean_command, local_contract, three_way_replay, verify_lean_source


class VerifierReconcileCases:
    helper = "theorem helper : True := trivial\n"
    consumer = "theorem demo : True := helper"
    original_evidence = {"helperSpan": [1, 0, 1, 32], "span": [2, 0, 2, 29], "direct": True}
    missing_evidence = {
        "span": [1, 0, 1, 29],
        "errors": [[1, 23, "lean.unknownIdentifier._namedError", "Unknown identifier `helper`"]],
    }

    def test_command_priority_and_missing_lean(self):
        with mock.patch.dict(os.environ, LEAN_COMMAND="lake env lean --stdin", PM_LEAN_BIN="bin with spaces"), \
                mock.patch("verifier.shutil.which", return_value="/bin/lean") as which:
            self.assertEqual(detect_lean_command(["custom"]), ["custom"])
            self.assertEqual(detect_lean_command(), ["lake", "env", "lean", "--stdin"])
            os.environ["LEAN_COMMAND"] = " "
            self.assertEqual(detect_lean_command(), ["bin with spaces", "--stdin"])
            which.assert_not_called()
            os.environ["PM_LEAN_BIN"] = ""
            self.assertEqual(detect_lean_command(), ["/bin/lean", "--stdin"])
            which.assert_called_once_with("lean")
            which.return_value = None
            self.assertIsNone(detect_lean_command())
            with mock.patch.object(local_contract, "lean_check") as check:
                replay = three_way_replay("orig", "removed", "replacement", declaration="demo")
                check.assert_not_called()
            self.assertEqual(replay["verdict"], "unverified")
            self.assertEqual(replay["original"]["reason"], "lean_missing")
            self.assertIsNone(replay["original"]["command"])
            self.assertIsNone(replay["original"]["duration_ms"])

    def test_local_contract_placeholder_and_launcher_failure(self):
        with mock.patch("subprocess.run") as run:
            result = local_contract.lean_check("theorem demo : True := sorryAx _ true", declaration="demo")
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["reason"], "placeholder_proof_forbidden")
            run.assert_not_called()
            run.side_effect = PermissionError("cannot execute")
            result = local_contract.lean_check(self.consumer, declaration="demo")
            self.assertEqual((result["status"], result["reason"]), ("unverified", "lean_missing"))

    def test_unique_axiom_line_checked_before_truncation(self):
        line = "'demo' does not depend on any axioms\n"
        for prefix, status, truncated in (
            ("", "kernel_checked", False),
            (line, "unverified", False),
            (line + "x" * 2000 + "\n", "unverified", True),
        ):
            proc = subprocess.CompletedProcess(["lean"], 0, prefix + line, "")
            with self.subTest(status=status, truncated=truncated), mock.patch("subprocess.run", return_value=proc):
                result = local_contract.lean_check(self.consumer, declaration="demo")
                self.assertEqual(result["status"], status)
                self.assertEqual(result["stdout_truncated"], truncated)
                self.assertLessEqual(len(result["stdout"]), 2000)

    def test_invalid_command_is_a_configuration_error_without_fallback(self):
        for command in ('"missing end', "lean --stdin 'broken", '"" --stdin'):
            with self.subTest(command=command), mock.patch.dict(
                os.environ, LEAN_COMMAND=command, PM_LEAN_BIN="fallback"
            ), mock.patch.object(local_contract, "lean_check") as check:
                self.assertIsNone(detect_lean_command())
                result = three_way_replay("orig", "rem", declaration="demo")
                self.assertEqual(result["verdict"], "unverified")
                self.assertEqual(result["original"]["reason"], "lean_config_error")
                check.assert_not_called()

    def test_quoted_commands_preserve_the_executable(self):
        for platform, exe in (("nt", r"C:\Program Files\Lean\lean.exe"), ("posix", "/path with spaces/lean")):
            with self.subTest(platform=platform), mock.patch.object(os, "name", platform), \
                    mock.patch.dict(os.environ, LEAN_COMMAND=f'"{exe}" --stdin', PM_LEAN_BIN=f'"{exe}"'):
                self.assertEqual(detect_lean_command(), [exe, "--stdin"])
                os.environ["LEAN_COMMAND"] = ""
                self.assertEqual(detect_lean_command(), [exe, "--stdin"])

    def test_raw_stdout_without_driver_receipt_is_unverified(self):
        fake = """print("'demo' does not depend on any axioms")"""
        result = local_contract.lean_check(self.consumer, declaration="demo", command=[sys.executable, "-c", fake])
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "lean_driver_failed")

    def test_five_replay_verdicts_without_lean(self):
        checked = {"status": "kernel_checked"}
        original = dict(checked, replay=self.original_evidence)
        removed = {"status": "rejected", "exit_code": 1, "replay": self.missing_evidence}
        replacement = dict(checked, replay={"sameType": True, "independent": True})
        timeout = {"status": "unverified", "reason": "timeout"}
        cases = [
            ([timeout], None, "unverified"),
            ([removed], None, "compile_failed"),
            ([original, replacement], None, "no_downstream_dep"),
            ([original, removed], None, "verified_irreplaceable"),
            ([original, removed, replacement], "replacement", "replaceable_wrapper"),
            ([original, removed, removed], "broken", "unverified"),
            ([original, removed, timeout], "slow", "unverified"),
            ([original, timeout], None, "unverified"),
            ([checked, removed], None, "unverified"),
            ([original, removed, checked], "no comparison", "unverified"),
        ]
        for results, replacement_src, expected in cases:
            with self.subTest(expected=expected, replacement=replacement_src), \
                    mock.patch.object(local_contract, "lean_check", side_effect=[r.copy() for r in results]) as check:
                replay = three_way_replay(self.helper + self.consumer, self.consumer, replacement_src,
                                          declaration="demo", command=["stub", "--stdin"])
                self.assertEqual(replay["verdict"], expected)
                self.assertEqual(check.call_count, len(results))

    def test_only_complete_consumer_diagnostics_are_deletion_evidence(self):
        rejected = {"status": "rejected", "exit_code": 1, "replay": self.missing_evidence}
        for changes in (
            {"status": "unverified"}, {"exit_code": 2}, {"stderr": "no toolchain"},
            {"stdout_truncated": True}, {"replay": {}, "stdout": "Unknown identifier `helper`"},
            {"replay": dict(self.missing_evidence, span=[1, 24, 1, 30])},
            {"replay": dict(self.missing_evidence, span=[1, 0, 1, 23])},
            {"replay": dict(self.missing_evidence, errors=[[1, 29, *self.missing_evidence["errors"][0][2:]]])},
            {"replay": dict(self.missing_evidence, errors=[[1, 23, "syntax", "bad syntax"]])},
            {"replay": dict(self.missing_evidence, errors=self.missing_evidence["errors"] + [[1, 0, "", "other"]])},
        ):
            results = [{"status": "kernel_checked", "replay": self.original_evidence}, {**rejected, **changes}]
            with self.subTest(changes=changes), mock.patch.object(local_contract, "lean_check", side_effect=results):
                replay = three_way_replay(self.helper + self.consumer, self.consumer, "replacement",
                                          declaration="demo", command=["stub"])
                self.assertEqual(replay["verdict"], "unverified")

    def _lean_command(self) -> list[str]:
        cmd = detect_lean_command()
        if cmd is None:
            self.skipTest("Lean unavailable")
        return cmd

    def test_real_lean_rejects_unrelated_or_ambiguous_deletions(self):
        cmd = self._lean_command()
        for deleted, remaining in (
            (self.helper, "attribute [local simp] helper\ntheorem demo : True := True.intro"),
            (self.helper, "#check\n  helper\ntheorem demo : True := True.intro"),
            (self.helper, "theorem demo : True := by\n  simp only [helper]"),
            (self.helper + "def extra := 0\n", self.consumer),
            (self.helper + "#check True\n", self.consumer),
            (self.helper, self.consumer + "\n#check helper"),
            (self.helper, "theorem demo : True := by first | exact helper | trivial #check helper"),
        ):
            with self.subTest(deleted=deleted, remaining=remaining):
                replay = three_way_replay(deleted + remaining, remaining, declaration="demo", command=cmd)
                self.assertEqual(replay["original"]["status"], "kernel_checked")
                self.assertEqual(replay["removed"]["exit_code"], 1)
                self.assertEqual(replay["verdict"], "unverified")
                self.assertNotIn("dependency", replay)

    def test_real_lean_type_only_dependency_and_truncated_diagnostics(self):
        cmd = self._lean_command()
        prefix = "set_option autoImplicit false\n"
        consumer = "theorem demo : helper := True.intro"
        original = prefix + "def helper : Prop :=\n  True\n" + consumer
        replay = three_way_replay(original, prefix + consumer, declaration="demo", command=cmd)
        self.assertEqual(replay["verdict"], "verified_irreplaceable")
        self.assertEqual(replay["dependency"], "helper")

        # Exercise truncation without executing a prohibited #eval command.
        noisy = '#check "' + 'x' * 2100 + '"\n' + self.consumer
        replay = three_way_replay(self.helper + noisy, noisy, declaration="demo", command=cmd)
        self.assertTrue(replay["removed"]["stdout_truncated"])
        self.assertIn("Unknown identifier `helper`", replay["removed"]["stdout"])
        self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_proof_dependency_and_failed_replacement(self):
        cmd = self._lean_command()
        replay = three_way_replay(self.helper + self.consumer, self.consumer, "bad syntax",
                                  declaration="demo", command=cmd)
        self.assertEqual(replay["dependency"], "helper")
        self.assertEqual(replay["replacement"]["status"], "rejected")
        self.assertEqual(replay["verdict"], "unverified")
        unused = "theorem demo : True := trivial"
        replay = three_way_replay(self.helper + unused, unused, declaration="demo", command=cmd)
        self.assertEqual(replay["verdict"], "no_downstream_dep")

    def test_real_lean_quoted_executable(self):
        cmd = self._lean_command()
        with tempfile.TemporaryDirectory(prefix="lean path ") as td:
            if os.name == "nt":
                command = subprocess.list2cmdline(cmd)
            else:
                exe = Path(td) / Path(cmd[0]).name
                exe.symlink_to(shutil.which(cmd[0]))
                command = shlex.join([str(exe), *cmd[1:]])
            with mock.patch.dict(os.environ, LEAN_COMMAND=command):
                result = verify_lean_source("theorem demo : True := trivial", declaration="demo")
            self.assertEqual(result["status"], "kernel_checked")

    def test_real_lean_forged_output_and_early_exit(self):
        cmd = self._lean_command()
        forged = """#eval IO.println "'demo' does not depend on any axioms"\n#exit"""
        rogue = "axiom rogue : False\ntheorem demo : False := rogue\n"
        for source in (forged, rogue + forged):
            with self.subTest(source=source):
                result = local_contract.lean_check(source, declaration="demo", command=cmd)
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["reason"], "lean_interrupted")
                self.assertIsNone(result["axioms"])
        result = local_contract.lean_check(rogue, declaration="demo", command=cmd)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["axioms"], ["rogue"])

    def test_real_lean_deletion_must_match_one_declaration(self):
        cmd = self._lean_command()
        original = self.helper + self.consumer
        independent = "theorem demo : True := True.intro"
        implicit = "theorem demo : helper = helper := rfl"
        for source, removed in (
            (original, original), (original, independent),
            (self.helper + "def extra := 0\n" + independent, independent),
            ("def helper : Prop := True\n" + implicit, implicit),
        ):
            with self.subTest(removed=removed, source=source):
                replay = three_way_replay(source, removed, declaration="demo", command=cmd)
                self.assertEqual(replay["removed"]["status"], "kernel_checked")
                self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_equivalent_and_independent_replacement_required(self):
        cmd = self._lean_command()
        original = self.helper + self.consumer
        for replacement in (
            original,
            "theorem demo : 0 = 0 := rfl",
            "theorem demo : 0 = 0 := by skip",
            "theorem other : True := trivial",
            "theorem demo : True := by",
            "axiom rogue : False\ntheorem demo : True := by\n  have := rogue\n  skip",
            self.consumer,
            "theorem demo : True := by first | exact helper | skip",
            """#eval IO.println "'demo' does not depend on any axioms"\n#exit""",
        ):
            with self.subTest(replacement=replacement):
                replay = three_way_replay(original, self.consumer, replacement, declaration="demo", command=cmd)
                self.assertEqual(replay["dependency"], "helper")
                self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_unrelated_have_does_not_count_as_routine_failure(self):
        replacement = "theorem demo : True := by\n  have unrelated : False := by skip\n  trivial"
        replay = three_way_replay(self.helper + self.consumer, self.consumer, replacement,
                                  declaration="demo", command=self._lean_command())
        self.assertEqual(replay["dependency"], "helper")
        self.assertIn("⊢ False", replay["replacement"]["stdout"])
        self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_disguised_skip_does_not_count_as_routine_failure(self):
        cmd = self._lean_command()
        for replacement in (
            "theorem demo : True := by (skip)",
            "macro_rules | `(tactic| simp) => `(tactic| skip)\ntheorem demo : True := by simp",
        ):
            with self.subTest(replacement=replacement):
                replay = three_way_replay(self.helper + self.consumer, self.consumer, replacement,
                                          declaration="demo", command=cmd)
                self.assertEqual(replay["dependency"], "helper")
                if replacement.startswith("macro_rules"):
                    self.assertEqual(replay["replacement"]["reason"], "prohibited_lean_construct")
                else:
                    self.assertIn("unsolved goals", replay["replacement"]["stdout"])
                self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_typed_routine_failure(self):
        cmd = self._lean_command()
        helper = "theorem helper (p : Prop) (h : p) : p := h\n"
        header = "theorem demo (p : Prop) (h : p) : p := "
        consumer = header + "helper p h"
        replay = three_way_replay(helper + consumer, consumer, header + "by simp",
                                  declaration="demo", command=cmd)
        self.assertEqual(replay["verdict"], "verified_irreplaceable")
        self.assertEqual(replay["replacement"]["status"], "rejected")
        self.assertIn("made no progress", replay["replacement"]["stdout"])

    def test_real_lean_m4_live_edge_and_routine(self):
        cmd = self._lean_command()
        # PR #109, demo.UPSTREAM + demo.DOWNSTREAM and lean._ROUTINE.
        upstream = """theorem stepResult : ∀ f : Nat → Nat, (∀ n, f (Nat.succ n) = Nat.succ (f n)) → ∀ n, f n = f 0 + n := by
  intro f h n
  induction n with
  | zero => rfl
  | succ n ih => rw [h, ih, Nat.add_succ]
"""
        header = "theorem conclusion : ∀ f : Nat → Nat, f 0 = 0 → (∀ n, f (Nat.succ n) = Nat.succ (f n)) → ∀ n, f n = n := "
        downstream = header + """by
  intro f hz h n
  rw [stepResult f h n, hz, Nat.zero_add]
"""
        routine = header + """by
  first
  | solve | rfl
  | solve | trivial
  | solve | intros <;> simp_all
  | solve | intros <;> omega
  | solve | decide
  | solve | grind
  | done
"""
        replay = three_way_replay(upstream + downstream, downstream, routine, declaration="conclusion", command=cmd)
        self.assertEqual(replay["dependency"], "stepResult")
        self.assertEqual(replay["verdict"], "verified_irreplaceable")
        self.assertIn("Unknown identifier `stepResult`", replay["removed"]["stdout"])
        self.assertEqual(replay["replacement"]["exit_code"], 1)
        self.assertIn("error: unsolved goals", replay["replacement"]["stdout"])
