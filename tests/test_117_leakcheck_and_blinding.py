"""Regression coverage for Issue 117 E3 and E4."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from benchmarks.blind.blindlib.canonical import load_json
from benchmarks.m4_relay import blinding, cli, demo, workspace
from benchmarks.m4_relay.leakcheck import scan_text
from benchmarks.m4_relay.manifest import write
from benchmarks.m4_relay.schema import ARMS, now


class LeakcheckE3Tests(unittest.TestCase):
    def test_lean_locations_and_math_identifiers_are_allowed(self):
        valid = (
            "g",
            "at g",
            "at g'",
            "at g_1",
            "at g1",
            "simpa [h] at g",
            "rw [h] at g",
            "have h := x at g",
        )
        for source in valid:
            with self.subTest(source=source):
                scan_text(source, [], lean_source=True)

    def test_unicode_subscripted_lean_locations_are_rejected(self):
        for value in ("simp at g₁", "simp at g₂", "rw [h] at g₁"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "leakcheck"):
                scan_text(value, [], lean_source=True)

    def test_comments_strings_and_disguised_acronyms_remain_blocked(self):
        for source in (
            "-- simp at g",
            'def text := "simp at g"',
            "A.T.G",
            "A_T_G",
            "A-T-G",
            "A T G",
            "ATG",
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "prohibited"):
                scan_text(source, [], lean_source=True)

    def test_common_tactic_wrappers_keep_legal_locations_allowed(self):
        for tactic in ("first | simp at g", "all_goals simp at g", "case h => simp at g",
                       "try simp at g", "simp_all at g"):
            for suffix in ("g", "g'", "g_1", "g1"):
                source = tactic.replace("at g", "at " + suffix)
                with self.subTest(source=source):
                    scan_text(source, [], lean_source=True)


class BlindingE4Tests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name) / "run"

    def _build_complete_run(self):
        plan = demo.init_sample(self.root)
        with patch.object(workspace, "atlas_state", return_value={}):
            for arm in ARMS:
                for index, baton in enumerate(plan["baton_ids"]):
                    work = workspace.start_baton(
                        self.root,
                        arm,
                        baton,
                        agent_id=f"agent-{arm}-{index}",
                        session_id=f"session-{arm}-{index}",
                        history_messages=0,
                    )
                    (work / "note.md").write_text(
                        f"Observation {index}.\nThe invariant is x₀ ∈ ℕ.\n", encoding="utf-8"
                    )
                    (work / "proof.lean").write_text(
                        "by\n  simpa [h] at g\n  rw [h] at g1\n  have h' := x at g'\n",
                        encoding="utf-8",
                    )
                    observation = dict(
                        first_substantive_action_at=now(),
                        tokens_used=None,
                        truncated=False,
                        stop_reason=None,
                        attempted_routes=[],
                        review_files=["note.md", "proof.lean"],
                        review=dict(
                            reviewer_id="checker",
                            decision="accepted",
                            note="Checked the recorded step.",
                        ),
                        sources=[],
                        claims=[],
                    )
                    if arm == "C":
                        observation["handoff"] = dict(
                            goal="Prove the registered identity.",
                            findings="The invariant is preserved.",
                            assumptions=[],
                            barriers="None recorded.",
                            evidence=["See the attached proof."],
                            next_steps=["Check the boundary case."],
                        )
                    workspace.seal_baton(self.root, arm, baton, observation)

    def test_complete_abc_projection_and_render_audit(self):
        self._build_complete_run()
        report = blinding.blind(self.root)
        self.assertTrue(report["leak_audit_passed"])
        self.assertTrue(blinding.verify_blind(self.root)["leak_audit_passed"])
        self.assertEqual(set(report["artifact_hashes"]), {f"PACKET-{i:02d}/submission.json" for i in range(1, 4)})
        for packet in blinding.PACKETS:
            submission = load_json(self.root / "packets" / packet / "submission.json")
            self.assertEqual(set(submission), {"problem", "work"})
            self.assertEqual(len(submission["work"]), 3)

    def test_rendered_arm_and_tool_fingerprints_are_rejected(self):
        self._build_complete_run()
        blinding.blind(self.root)
        path = self.root / "packets/PACKET-01/submission.json"
        original = path.read_bytes()
        for leak in ("Arm A", "pm-atlas"):
            path.chmod(0o600)
            value = json.loads(original)
            value["work"][0] += "\n" + leak
            path.write_text(json.dumps(value), encoding="utf-8")
            with self.subTest(leak=leak), self.assertRaises(ValueError):
                blinding.audit_packets(self.root / "packets", [], 3)
            path.write_bytes(original)
            path.chmod(0o400)

    def test_work_element_boundaries_cannot_split_a_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            packets = Path(directory)
            for work in (("pm-", "atlas"), ("Arm", " A"), ("Ａｒｍ", " Ａ"),
                         ("research", "handoff")):
                for packet in blinding.PACKETS:
                    write(packets / packet / "submission.json", {"problem": "ok", "work": list(work)})
                with self.subTest(work=work), self.assertRaises(ValueError):
                    blinding.audit_packets(packets, [], 2)
                for packet in blinding.PACKETS:
                    (packets / packet / "submission.json").chmod(0o600)
                    (packets / packet / "submission.json").unlink()

    def test_blind_failure_does_not_block_independent_audit_arm_archives(self):
        root = self.root
        with contextlib.redirect_stderr(io.StringIO()):
            with patch.object(cli, "blind", side_effect=ValueError("synthetic blind failure")):
                self.assertEqual(cli.main(["blind", "--run", str(root)]), 1)

        def fake_audit_arm(run_root: Path, arm: str):
            report = {"arm": arm, "batons": [{"lean_clean": True}]}
            path = run_root / "audits" / f"{arm}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report), encoding="utf-8")
            return report

        with patch.object(cli, "audit_arm", side_effect=fake_audit_arm):
            for arm in ARMS:
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(cli.main(["audit-arm", "--run", str(root), "--arm", arm]), 0)
                result = json.loads(output.getvalue())
                self.assertTrue(result["lean_clean"])
                self.assertTrue((root / "audits" / f"{arm}.json").is_file())


if __name__ == "__main__":
    unittest.main()
