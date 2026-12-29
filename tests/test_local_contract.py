import importlib.util
import json
import os
import signal
import tempfile
import unittest
from unittest.mock import patch
import subprocess
import sys
from pathlib import Path

MOD = Path(__file__).resolve().parents[1] / "contracts/pm-bridge/local_contract.py"
spec = importlib.util.spec_from_file_location("local_contract", MOD)
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

class LocalContractTests(unittest.TestCase):
    def test_review_excludes_submitter_and_preserves_exact_replay_idempotency(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = m.Ledger(Path(td) / "events.jsonl")
            bound = m.binding("t", "a", "v1", b"artifact", "alice")
            ledger.append("dispatch", "dispatch", bound)
            m.claim(ledger, event_id="claim", bound=bound, worker="bob", expires_at=100, now=10)
            m.submission(ledger, event_id="submission", bound=bound, submitter="bob",
                         request_id="q", content_sha256=bound["artifact_sha256"], receipt={}, now=10)
            receipt = dict(bound, author_id="alice", reviewer_id="bob", expires_at=99)
            with self.assertRaisesRegex(m.ContractError, "submitter"):
                m.record_review(ledger, event_id="bob-review", bound=bound, reviewer="bob",
                                accepted=True, receipt=receipt, now=10)
            receipt["reviewer_id"] = "cara"
            first = m.record_review(ledger, event_id="cara-review", bound=bound, reviewer="cara",
                                    accepted=True, receipt=receipt, now=10)
            replay = m.record_review(ledger, event_id="cara-review", bound=bound, reviewer="cara",
                                     accepted=True, receipt=receipt, now=200)
            self.assertFalse(first["replayed"])
            self.assertTrue(replay["replayed"])
            self.assertEqual(first["data"]["submission_event_id"], "submission")
            self.assertEqual(first["data"]["submitter_id"], "bob")
            with self.assertRaises(m.ContractError):
                m.record_review(ledger, event_id="different-review", bound=bound, reviewer="dana",
                                accepted=True, receipt=dict(receipt, reviewer_id="dana"), now=10)
            with self.assertRaises(m.ContractError):
                m.record_review(ledger, event_id="cara-review", bound=bound, reviewer="cara",
                                accepted=False, receipt=receipt, now=10)
            self.assertEqual(sum(e["kind"] == "review" for e in ledger.events()), 1)

    def test_active_claim_of_someone_else_cannot_substitute_for_submitter(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = m.Ledger(Path(td) / "events.jsonl")
            bound = m.binding("t", "a", "v1", b"artifact", "alice")
            ledger.append("dispatch", "dispatch", bound)
            m.claim(ledger, event_id="bob-claim", bound=bound, worker="bob", expires_at=15, now=10)
            m.submission(ledger, event_id="submission", bound=bound, submitter="bob", request_id="q",
                         content_sha256=bound["artifact_sha256"], receipt={}, now=10)
            m.claim(ledger, event_id="cara-claim", bound=bound, worker="cara", expires_at=100, now=10)
            receipt = dict(bound, author_id="alice", reviewer_id="dana", expires_at=99)
            with self.assertRaisesRegex(m.ContractError, "submitter claim lease"):
                m.record_review(ledger, event_id="review", bound=bound, reviewer="dana",
                                accepted=True, receipt=receipt, now=20)

    def test_review_rejects_ambiguous_submissions_and_tampered_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "events.jsonl"
            ledger = m.Ledger(path)
            bound = m.binding("t", "a", "v1", b"artifact", "alice")
            ledger.append("dispatch", "dispatch", bound)
            m.claim(ledger, event_id="claim", bound=bound, worker="bob", expires_at=100, now=10)
            m.submission(ledger, event_id="submission-1", bound=bound, submitter="bob", request_id="submission-1",
                         content_sha256=bound["artifact_sha256"], receipt={}, now=10)
            changed_bound = m.binding("t", "a", "v1", b"different artifact", "alice")
            ledger.append("submission-2", "submission", changed_bound,
                          {"submitter_id":"bob", "request_id":"submission-2",
                           "content_sha256":changed_bound["artifact_sha256"], "receipt":{}})
            receipt = dict(bound, author_id="alice", reviewer_id="cara", expires_at=99)
            with self.assertRaisesRegex(m.ContractError, "exactly one submission"):
                m.record_review(ledger, event_id="review", bound=bound, reviewer="cara",
                                accepted=True, receipt=receipt, now=10)
            raw = path.read_text(encoding="utf-8").replace('"worker_id":"bob"', '"worker_id":"cara"')
            path.write_text(raw, encoding="utf-8")
            with self.assertRaisesRegex(m.ContractError, "digest mismatch"):
                ledger.events()

    def test_axiom_parser_requires_complete_single_line_brackets(self):
        cases = [
            ("'smoke_true' depends on axioms: [propext, Classical.choice]", "kernel_checked", ["propext", "Classical.choice"]),
            ("'smoke_true' does not depend on any axioms", "kernel_checked", []),
            ("'smoke_true' depends on axioms: [propext, Classical.choice", "unverified", None),
            ("'smoke_true' depends on axioms: [propext,\n Classical.choice]", "unverified", None),
            ("'smoke_true' depends on axioms: [propext] trailing", "unverified", None),
        ]
        for output, expected_status, expected_axioms in cases:
            with self.subTest(output=output):
                proc = subprocess.CompletedProcess(["lean"], 0, output + "\n", "")
                with patch.object(m.subprocess, "run", return_value=proc):
                    result = m.lean_check("theorem smoke_true : True := trivial")
                self.assertEqual(result["status"], expected_status)
                self.assertEqual(result["axioms"], expected_axioms)

    def _check_driver_packet(self, **data):
        # Exercise both subprocess boundaries with a deterministic Lean stand-in.
        packet = json.dumps({"noise": "", "data": data})
        stub = (
            "import json, sys; "
            "args = sys.stdin.read().rsplit('run_cmd report ', 1)[1]; "
            "tag, _ = json.JSONDecoder().raw_decode(args); "
            "print(tag + sys.argv[1])"
        )
        return m.lean_check("theorem demo : True := by skip", declaration="demo",
                            command=[sys.executable, "-c", stub, packet])

    def test_ambiguous_axiom_output_fails_closed(self):
        result = self._check_driver_packet(
            output="'demo' does not depend on any axioms\n'demo' depends on axioms: [propext]",
            target="demo", axioms=[], failed=False,
        )
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "ambiguous_axiom_output")
        self.assertIsNone(result["axioms"])

    def test_failed_lean_diagnostics_with_empty_stderr(self):
        end = {"line": 1, "column": 8}
        result = self._check_driver_packet(
            output="unsolved", failed=True, errors=[[1, 0, "Tactic.unsolvedGoals", "unsolved"]],
            errorEnds=[end],
        )
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "lean_compile_failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["stderr"], "")
        self.assertTrue(result["diagnostics"]["single_unsolved"])
        self.assertEqual(result["error_ranges"][0]["endPos"], end)

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_timeout_kills_descendant_after_group_leader_exits(self):
        # Reap the leader before the timeout. Its child inherits both output
        # pipes, so EOF proves that cleanup reached the surviving group.
        leader = (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)']); "
            "print('started')"
        )
        with subprocess.Popen([sys.executable, "-c", leader], start_new_session=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                self.assertEqual(proc.wait(timeout=5), 0)
                with self.assertRaises(subprocess.TimeoutExpired):
                    proc.communicate(timeout=0.05)
                m._kill_process_group(proc)
                self.assertEqual(proc.communicate(timeout=2), ("started\n", ""))
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_timeout_bounds_drain_when_group_is_gone_but_pipes_stay_open(self):
        with patch.object(m.subprocess, "Popen") as launch, \
                patch.object(os, "killpg", side_effect=ProcessLookupError) as killpg:
            proc = launch.return_value
            proc.pid = 123
            proc.poll.return_value = proc.returncode = 0
            proc.communicate.side_effect = subprocess.TimeoutExpired("lean", 0.1)
            self.assertEqual(m._run_lean_command(["lean"], "source", 0.1), (0, "", "", True))
            killpg.assert_called_once_with(proc.pid, signal.SIGKILL)
            self.assertEqual(proc.communicate.call_count, 2)
            self.assertLess(proc.communicate.call_args.kwargs["timeout"], 5)
            self.assertLess(proc.wait.call_args.kwargs["timeout"], 5)
            proc.stdout.close.assert_called_once()
            proc.stderr.close.assert_called_once()

    def test_timeout_kills_the_lean_process_group_and_reports_timeout(self):
        result = m.lean_check(
            "theorem demo : True := trivial",
            declaration="demo",
            command=[sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=0.05,
        )
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "timeout")

    def test_replay_binding_review_and_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = m.Ledger(Path(td) / "events.jsonl")
            bound = m.binding("t", "a", "v1", b"fixed artifact", "alice")
            first = ledger.append("dispatch-1", "dispatch", bound)
            self.assertFalse(first["replayed"])
            self.assertTrue(ledger.append("dispatch-1", "dispatch", bound)["replayed"])
            m.claim(ledger, event_id="claim-1", bound=bound, worker="node", expires_at=100, now=10)
            receipt = {"r": "ok"}
            m.submission(ledger, event_id="submit-1", bound=bound, submitter="node", request_id="q", content_sha256=bound["artifact_sha256"], receipt=receipt, now=10)
            m.readback(ledger, event_id="submit-1", bound=bound, request_id="q", content_sha256=bound["artifact_sha256"], receipt=receipt)
            with self.assertRaises(m.ContractError): m.readback(ledger, event_id="submit-1", bound=dict(bound, task_id="wrong"), request_id="q", content_sha256=bound["artifact_sha256"], receipt=receipt)
            with self.assertRaises(m.ContractError): m.readback(ledger, event_id="submit-1", bound=bound, request_id="wrong", content_sha256=bound["artifact_sha256"], receipt=receipt)
            with self.assertRaises(m.ContractError): ledger.append("dispatch-1", "claim", bound)
            receipt = dict(bound, reviewer_id="bob", author_id="alice", expires_at=99)
            with self.assertRaises(m.ContractError): m.record_review(ledger, event_id="r0", bound=bound, reviewer="alice", accepted=True, receipt=receipt, now=10)
            wrong = dict(receipt, attempt_id="other")
            with self.assertRaises(m.ContractError): m.record_review(ledger, event_id="r1", bound=bound, reviewer="bob", accepted=True, receipt=wrong)
            with self.assertRaises(m.ContractError): m.claim(ledger, event_id="c0", bound=bound, worker="node", expires_at=9, now=10)
            with self.assertRaises(m.ContractError): m.validate_receipt(bound, dict(receipt, expires_at=9), now=10)
            m.record_review(ledger, event_id="r2", bound=bound, reviewer="bob", accepted=True, receipt=receipt, now=10)
            with self.assertRaises(m.ContractError): m.record_review(ledger, event_id="r3", bound=bound, reviewer="cara", accepted=True, receipt=dict(receipt, reviewer_id="cara"), now=10)
            self.assertEqual(len(ledger.events()), 5)

    def test_stage_states_never_conflate(self):
        s = m.stages(exploration="report", accepted=None, kernel={"status":"unverified"}, axioms=["fake"])
        self.assertEqual((s["human_acceptance"], s["lean_kernel"], s["axiom_check"]), (None, "unverified", "unverified"))
        fake_kernel = {"status":"kernel_checked", "axioms":["Surprise.ax"]}
        self.assertEqual(m.stages(exploration="report", accepted=True, kernel=fake_kernel, axioms=["Surprise.ax"])["axiom_check"], "unverified")
        self.assertEqual(m.stages(exploration="report", accepted=True, kernel={"status":"kernel_checked"}, axioms=[])["axiom_check"], "unverified")
        with self.assertRaises(m.ContractError): m.validate_receipt({"task_id":"t","attempt_id":"a","source_version":"v","artifact_sha256":"x"}, {"task_id":"t","attempt_id":"a","source_version":"v","artifact_sha256":"x"})

if __name__ == "__main__": unittest.main()
