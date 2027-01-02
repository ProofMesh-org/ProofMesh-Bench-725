"""Synthetic online Lean tests. No network, Lean installation or live credentials."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

BENCH = Path(__file__).resolve().parents[1] / "contracts" / "bench-1227"
sys.path[:0] = [str(BENCH), str(BENCH.parents[1] / "tests")]

import handoff  # noqa: E402
import verifier  # noqa: E402
from _gateway_fixtures import _make_kb_repo  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from mcp_server import Research1227App  # noqa: E402

bridge = verifier.local_contract
SOURCE = "theorem demo : True := trivial"
ARG = {"source": SOURCE, "declaration": "demo"}
RESULT = {"status": "kernel_checked", "exit_code": 0, "axioms": []}


class OnlineBudgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = 1000.0
        self.cancel = False
        self.meta = {
            "identity": {"agent_id": "reader", "can_review": True},
            "lean_cancelled": lambda: self.cancel,
        }
        self.enterContext(patch.dict(os.environ, {
            "PM1227_LEAN_MAX_TIMEOUT_SECS": "600", "PM1227_LEAN_DEFAULT_TIMEOUT_SECS": "60",
            "PM1227_LEAN_ALLOWLIST": "reader", "PM1227_DISABLE_LEAN_VERIFIED": "0",
            "PM1227_LEAN_REQUIRE_SANDBOX": "1",
        }))
        self.enterContext(patch.object(verifier, "time", SimpleNamespace(monotonic=lambda: self.clock)))
        self.enterContext(patch.object(verifier, "_wrap_in_bwrap_sandbox", return_value=["sandbox-standin"]))
        self.enterContext(patch.object(verifier, "_detect_lean_version", return_value="mock"))
        self.driver = self.enterContext(patch.object(bridge, "lean_check", side_effect=lambda *a, **kw: dict(RESULT)))
        self.app = Research1227App(telemetry_path=self.root / "a.jsonl", lean_command=["mock-lean"])

    def run_tool(self, args, tool="pm1227_lean_verify", app=None):
        response = (app or self.app).call_tool(tool, args, meta=self.meta)
        return json.loads(response["content"][0]["text"])

    def test_short_default_and_explicit_shared_ceiling(self):
        for requested, expected in ((None, 60), (4, 4), (600, 600), (601, 600)):
            data = self.run_tool(dict(ARG, timeout_secs=requested))
            self.assertEqual(data["status"], "kernel_checked")
            self.assertEqual(self.driver.call_args.kwargs["timeout"], expected)
            self.assertEqual(self.driver.call_args.kwargs["online_deadline"], self.clock + expected)
        for value in (0, -1, "60", float("inf"), float("nan"), True):
            self.assertEqual(self.run_tool(dict(ARG, timeout_secs=value))["reason"], "invalid_timeout")
        self.assertEqual(self.driver.call_count, 4)

    def test_shared_remaining_time_and_probe_limit(self):
        def compile_mock(*args, **kwargs):
            self.clock += 7
            return dict(RESULT)

        self.driver.side_effect = compile_mock
        with self.app.lean_slot(self.meta, 15):
            result = verifier.verify_lean_source(SOURCE, declaration="demo", command=["mock"], expected_type="True")
            self.assertTrue(result["target_matched"])
            self.assertEqual([call.kwargs["timeout"] for call in self.driver.call_args_list], [15, 8])
            self.assertEqual(verifier._probe_timeout(), 1)
            self.clock += 1
            with self.assertRaisesRegex(verifier.LeanAdmissionError, "timeout"):
                verifier._probe_timeout()

    def test_untrusted_or_repeated_requests_never_launch(self):
        with patch.dict(os.environ, {"PM1227_LEAN_ALLOWLIST": "*"}):
            self.assertEqual(self.run_tool(ARG)["reason"], "lean_verify_restricted")
        self.meta["retry_count"] = 1
        self.assertEqual(self.run_tool(ARG)["reason"], "lean_retry_blocked")
        self.meta["retry_count"] = 0
        self.cancel = True
        self.assertEqual(self.run_tool(ARG)["reason"], "lean_disconnected")
        self.driver.assert_not_called()

    def test_late_success_is_not_a_receipt(self):
        def late(*args, **kwargs):
            self.clock += 600.25
            return dict(RESULT)

        self.driver.side_effect = late
        out = self.run_tool(dict(ARG, timeout_secs=600))
        self.assertEqual((out["status"], out["reason"]), ("unverified", "timeout"))
        self.assertFalse(out["retryable"])
        self.assertIsNone(verifier._ONLINE_LEAN_DEADLINE.get())

    def test_process_wide_slot_and_cleanup_latch(self):
        other = Research1227App(telemetry_path=self.root / "b.jsonl", lean_max_concurrency=9)
        with self.app.lean_slot(self.meta):
            self.assertEqual(self.run_tool(ARG, app=other)["reason"], "lean_busy")
            listing = self.run_tool({}, "pm1227_extensions_list", app=other)
            self.assertNotIn("reason", listing)
        self.driver.assert_not_called()
        with patch.object(verifier, "_CLEANUP_FAILED", threading.Event()):
            self.driver.side_effect = lambda *a, **kw: {"status": "unverified", "reason": "lean_cleanup_unconfirmed"}
            for app in (self.app, other):
                self.assertEqual(self.run_tool(ARG, app=app)["reason"], "lean_cleanup_unconfirmed")
            self.assertEqual(self.driver.call_count, 1)

    def test_board_disconnect_during_document_build_preserves_original(self):
        root = _make_kb_repo(self.root / "kb")
        bb = self.app.blackboard = BlackboardStore(root)
        bb.post_card(entry_id="demo-card", category="lemmas", author_id="author",
                     goal="g", findings="f", barriers="b", target_statement="True")
        draft = root / "kb/v3/_drafts/demo-card.json"
        original = draft.read_bytes()
        build = bb._build_canonical_promoted_doc

        def disconnect(**kwargs):
            doc = build(**kwargs)
            self.cancel = True
            return doc

        args = {
            "entry_id": "demo-card", "reviewer_id": "reader", "decision": "accepted",
            "note": "Checked the frozen target against the compiled statement",
            "lean_source": SOURCE, "lean_declaration": "demo", "model_id": "review-model",
            "verification_method": "lean_kernel", "evidence_summary": "Both checks passed",
        }
        with patch.object(bb, "_build_canonical_promoted_doc", side_effect=disconnect):
            result = self.run_tool(args, "pm1227_blackboard_review")
        self.assertEqual(result["reason"], "lean_disconnected")
        self.assertEqual(draft.read_bytes(), original)
        self.assertFalse(list((root / "kb/v3/lemmas").glob("demo-card.*")))

    def test_handoff_compiles_without_writer_then_rechecks_under_lock(self):
        lock = threading.Lock()
        pm = Mock()
        row = {"project_id": "p", "delivery_id": "d", "version": 1}
        pm.get_delivery.side_effect = [row, dict(row, version=2)]
        observed = []

        def check(pm, delivery, *, lean_guard, **kwargs):
            with lean_guard():
                observed.append(lock.locked())
                return dict(RESULT)

        path = self.root / handoff.DRAFTS_DIRNAME / "demo.json"
        with (
            patch.object(handoff, "_entry_lock", return_value=nullcontext()),
            patch.object(handoff, "_existing_entry", return_value=path),
            patch.object(handoff, "_check_draft_locked", return_value={}),
            patch.object(handoff, "verify_host_leaf", side_effect=check),
            self.assertRaisesRegex(ValueError, "交付、版本或草稿"),
        ):
            handoff.review_pm_handoff(
                pm, self.root, "demo", project_id="p", delivery_id="d", version=1,
                decision="accepted", note="checked", reviewer_id="reader", author_id="author",
                statement_false=False, sync_knowledge=False, lean_command=None,
                lean_guard=lambda: self.app.lean_slot(self.meta), writer_lock=lock,
            )
        self.assertEqual(observed, [False])
        self.assertFalse(lock.locked())
        pm.review_delivery.assert_not_called()


class SupervisorTests(unittest.TestCase):
    def test_disconnect_terminates_and_reaps_before_return(self):
        proc = Mock(pid=1234)
        proc.communicate.side_effect = subprocess.TimeoutExpired("mock-driver", 0.25)
        kill = Mock(side_effect=[None, ProcessLookupError()])
        peer = Mock(side_effect=[False, False, True])
        with (
            patch.object(bridge, "os", SimpleNamespace(name="posix", killpg=kill)),
            patch.object(bridge, "signal", SimpleNamespace(SIGKILL=9)),
            patch.object(bridge, "_sanitized_lean_env", return_value={}),
            patch.object(bridge.subprocess, "Popen", return_value=proc) as start,
            patch.object(bridge, "time", SimpleNamespace(monotonic=lambda: 1)),
            self.assertRaisesRegex(bridge._OnlineAbort, "lean_disconnected"),
        ):
            bridge._online_driver(["mock"], "body", 600, peer)
        self.assertTrue(start.call_args.kwargs["start_new_session"])
        self.assertEqual(start.call_count, 1)
        self.assertEqual(proc.communicate.call_count, 1)
        self.assertEqual(kill.call_args_list[0].args, (1234, 9))
        proc.wait.assert_called_once_with(timeout=1.0)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close.assert_called_once()

    def test_failed_cleanup_invalidates_an_otherwise_successful_response(self):
        proc = Mock(pid=1234, returncode=0)
        proc.communicate.return_value = ("stdout", "stderr")
        with (
            patch.object(bridge, "os", SimpleNamespace(name="posix")),
            patch.object(bridge, "_sanitized_lean_env", return_value={}),
            patch.object(bridge.subprocess, "Popen", return_value=proc),
            patch.object(bridge, "time", SimpleNamespace(monotonic=lambda: 1)),
            patch.object(bridge, "_reap_online_driver", return_value=False),
            self.assertRaisesRegex(bridge._OnlineAbort, "lean_cleanup_unconfirmed"),
        ):
            bridge._online_driver(["mock"], "body", 600, None)
