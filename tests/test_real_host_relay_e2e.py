"""Regression checks for wire issues reproduced against ProofMesh v4 and a live opt-in relay."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "contracts/bench-1227")]
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import handoff as handoff_module
from handoff import check_pm_draft, handoff_from_dict, promote_draft_to_kb_v3
from mcp_server import Research1227App

from scripts import run_real_host_relay_e2e as relay

from _real_host_delivery import DeliveryCases
from _real_host_live import LiveRelayCases


class HandoffWireTests(DeliveryCases, unittest.TestCase):
    """These run even on CI without a Host, a container engine or Lean."""

    def setUp(self):
        scratch = Path(os.environ.get("PM_RELAY_SCRATCH", Path.home() / ".cache/pm725-relay"))
        scratch.mkdir(parents=True, exist_ok=True)
        root = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(root.cleanup)
        self.kb = Path(root.name) / "kb/v3"
        self.pm = relay.bridge.PMBridgeClient("http://127.0.0.1:1", outbox_dir=Path(root.name) / "outbox")
        self.fields = {
            "goal": "Exclude squares in the strict window",
            "findings": "p ≤ k implies p² ≤ k².",
            "assumptions": [],
            "evidence": ["proof.lean"],
            "barriers": "Endpoint equality remains possible.",
            "next_steps": ["Check the endpoint."],
            "author_id": "agent-b",
        }
        self.args = {
            "project_id": "project",
            "work_id": "work",
            "work_version": 2,
            "lease_epoch": 3,
            "entry_id": "draft",
            "request_id": "retry",
        }

    def _bound_draft(self, **fields):
        handoff = handoff_from_dict(self.fields | fields)
        record = handoff.prepare_pm_delivery(self.pm, **self.args)
        leaf = handoff.delivery_kind == "leaf_proof"
        receipt = {k: v for k, v in self.args.items() if k != "entry_id"}
        receipt.update(
            author_id="agent-b",
            delivery_id="first",
            version=2,
            content_sha256=record["expected_content_sha256"],
            bench_id=relay.LEAN if leaf else relay.RESEARCH,
            manifest_version="0.1.0" if leaf else "3.0.0",
        )
        remote = dict(
            receipt,
            content=record["payload"]["content"],
            kind=handoff.delivery_kind,
            verification_status="unverified",
            review_status="pending",
        )
        path = handoff.save_draft(self.kb, "draft", delivery_receipt=receipt)
        return path, remote

    def test_two_first_senders_share_one_frozen_timestamp(self):
        self._assert_first_send_serialized()

    def test_exclusive_create_fallback_also_serializes_first_send(self):
        with patch.object(relay.bridge, "fcntl", None):
            self._assert_first_send_serialized()
        self.assertFalse(list(self.pm.outbox_dir.glob("*.lock")))

    def _assert_first_send_serialized(self):
        def prepare():
            client = relay.bridge.PMBridgeClient(self.pm.base_url, outbox_dir=self.pm.outbox_dir)
            return handoff_from_dict(self.fields).prepare_pm_delivery(client, **self.args)

        entered, release, contender = threading.Event(), threading.Event(), threading.Event()
        real_write, real_lock = relay.bridge._atomic_write_json, relay.bridge.file_lock

        def slow_write(path, record):
            entered.set()
            self.assertTrue(release.wait(5))
            real_write(path, record)

        def observe_lock(path):
            if entered.is_set():
                contender.set()
            return real_lock(path)

        with (
            ThreadPoolExecutor(2) as pool,
            patch.object(relay.bridge, "file_lock", observe_lock),
            patch.object(relay.bridge, "_atomic_write_json", side_effect=slow_write) as writes,
            patch.object(handoff_module, "datetime") as clock,
        ):
            clock.now.side_effect = [relay.datetime(2026, 1, 1, 0, 0, 0), relay.datetime(2026, 1, 1, 0, 0, 1)]
            first = pool.submit(prepare)
            try:
                self.assertTrue(entered.wait(5))
                second = pool.submit(prepare)
                self.assertTrue(contender.wait(5))
                self.assertFalse(second.done())
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5), second.result(timeout=5))
            self.assertEqual(writes.call_count, 1)
            self.assertEqual(clock.now.call_count, 1)
        self.assertEqual(prepare(), first.result())

    def test_draft_save_and_promotion_are_serialized(self):
        path, remote = self._bound_draft()
        other = handoff_from_dict(dict(self.fields, findings="second"))
        another = dict(relay.read(path)["pm_delivery_receipt"], delivery_id="second", content_sha256="a" * 64)
        old = check_pm_draft(self.kb, "draft", remote, "agent-b", 2)
        real_write = handoff_module._atomic_write_bytes
        started, release, saving = threading.Event(), threading.Event(), threading.Event()

        def slow_write(target, data):
            started.set()
            self.assertTrue(release.wait(5))
            real_write(target, data)

        def save():
            saving.set()
            other.save_draft(self.kb, "draft", delivery_receipt=another)

        with ThreadPoolExecutor(2) as pool, patch.object(handoff_module, "_atomic_write_bytes", slow_write):
            publish = pool.submit(
                promote_draft_to_kb_v3,
                self.kb,
                "draft",
                decision="accepted",
                reviewer_id="agent-c",
                author_id="agent-b",
                expected_draft=old,
            )
            try:
                self.assertTrue(started.wait(5))
                second = pool.submit(save)
                self.assertTrue(saving.wait(5))
                self.assertFalse(second.done())
                self.assertEqual(relay.read(path), old)
            finally:
                release.set()
            target = publish.result(timeout=5)
            with self.assertRaises(ValueError):
                second.result(timeout=5)
        self.assertEqual(relay.read(target)["findings"], self.fields["findings"])
        self.assertFalse(path.exists())

    def test_uncoordinated_newer_draft_survives_unlink(self):
        path, _ = self._bound_draft()
        fresh = relay.read(path)
        fresh["pm_delivery_receipt"]["delivery_id"] = "newer"
        original = handoff_module._atomic_write_bytes

        def swap_during_commit(target, data):
            original(path, json.dumps(fresh).encode())
            original(target, data)

        with patch.object(handoff_module, "_atomic_write_bytes", swap_during_commit):
            promote_draft_to_kb_v3(self.kb, "draft", decision="accepted", reviewer_id="agent-c", author_id="agent-b")
        self.assertEqual(relay.read(path), fresh)

    def test_preview_does_not_consult_or_mutate_live_files(self):
        path, _ = self._bound_draft()
        source = self.kb.parent / "input.json"
        fields = dict(self.fields, findings="preview differs from the frozen record")
        source.write_text(json.dumps(fields))

        def snapshot():
            return {
                f: f.read_bytes() if f.is_file() else None
                for root in (self.kb, self.pm.outbox_dir)
                for f in root.rglob("*")
            }

        before = snapshot()
        out = relay.run(
            [
                sys.executable,
                relay.CLI,
                "submit-handoff",
                "--host",
                self.pm.base_url,
                "--project",
                "project",
                "--work",
                "work",
                "--work-version",
                "2",
                "--lease-epoch",
                "3",
                "--request-id",
                "retry",
                "--entry-id",
                "draft",
                "--handoff-json",
                source,
                "--kb-v3-root",
                self.kb,
                "--outbox",
                self.pm.outbox_dir,
                "--dry-run",
            ],
            cwd=self.kb.parent,
            env=relay.clean_env(self.kb.parent),
        )
        preview = json.loads(out)
        self.assertTrue(preview["receipt"]["dry_run"])
        self.assertIsNone(preview["draft_path"])
        self.pm.dry_run = True
        app = Research1227App(pm_client=self.pm, kb_v3_root=self.kb, telemetry_path=self.kb.parent / "calls")
        reply = app.call_tool("pm1227_pm_submit_handoff", dict(self.args, handoff=fields))
        self.assertFalse(reply["isError"])
        self.assertIsNone(json.loads(reply["content"][0]["text"])["draft_path"])
        self.assertEqual(before, snapshot())
        self.assertIn("pm_delivery_receipt", relay.read(path))

    def test_invalid_flags_and_missing_sync_target_leave_review_unposted(self):
        app = Research1227App(pm_client=self.pm, kb_v3_root=self.kb, telemetry_path=self.kb.parent / "calls")
        args = {
            "project_id": "project",
            "delivery_id": "first",
            "version": 2,
            "decision": "needs_revision",
            "note": "please clarify",
            "reviewer_id": "agent-c",
            "author_id": "agent-b",
        }
        with patch.object(self.pm, "_request") as request:
            for value in ("false", "true", 0, 1, [], None):
                reply = app.call_tool("pm1227_pm_review", dict(args, statement_false=value))
                self.assertTrue(reply["isError"])
                self.assertIn("statement_false", reply["content"][0]["text"])
            reply = app.call_tool("pm1227_pm_review", dict(args, sync_knowledge=True))
            self.assertTrue(reply["isError"])
            self.assertIn("entry_id", reply["content"][0]["text"])
            request.assert_not_called()


def _signal_probe(during_teardown=False):
    """Executed by a supervised unittest child. Report only its own resources."""
    prior = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    run = relay.run
    state = None
    verified = False

    def rendezvous():
        marker = stack.root.parent / "ready"
        marker.with_suffix(".part").write_text(json.dumps(state))
        marker.with_suffix(".part").replace(marker)
        relay.until((marker.parent / "resume").exists, "supervisor did not signal", 15)

    def observe(cmd, **kwargs):
        nonlocal verified
        result = run(cmd, **kwargs)
        if state is None:
            return result
        if cmd == [*stack.engine, "ps", "-aq", "--filter", "name=" + stack.container]:
            # Hold the real remove_database between the existence check and rm.
            relay.check(result, "expected live PG16 at teardown")
            rendezvous()
        if cmd == [*stack.engine, "ps", "-a", "-q", "--filter", "name=" + stack.container]:
            verified = not result
        return result

    try:
        with (
            patch.object(relay, "run", observe if during_teardown else run),
            relay.live_stack() as stack,
            relay.Agent("agent-a", stack.actor_env("agent-a")) as agent,
        ):
            agent.call("atlas_refresh")
            pid = agent.proc.pid
            children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
            relay.check(children, "Atlas was not running")
            state = {
                "root": str(stack.root),
                "container": stack.container,
                "pids": [pid, *children, *(proc.pid for proc in stack.daemons)],
            }
            if not during_teardown:
                rendezvous()
    except KeyboardInterrupt as exc:
        relay.check(str(exc) == "SIGTERM", "unexpected signal")
        relay.check(not during_teardown or verified, "interrupted before PG16 removal was verified")
        relay.check(all(signal.getsignal(sig) == handler for sig, handler in prior.items()), "handlers not restored")
        return
    raise AssertionError("SIGTERM did not unwind the fixture")


class LiveHostTests(LiveRelayCases, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        host = os.environ.get("PM_HOST_BIN")
        if not host or not Path(host).is_file():
            raise unittest.SkipTest("live relay needs PM_HOST_BIN")
        if not relay.local_pg16():
            raise unittest.SkipTest("live relay needs a local cached PostgreSQL 16 container image")

    def test_cleanup_on_interrupted_run(self):
        old_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        with (
            self.assertRaisesRegex(RuntimeError, "injected interruption"),
            relay.live_stack() as stack,
            relay.Agent("agent-a", stack.actor_env("agent-a")) as agent,
        ):
            agent.call("atlas_refresh")
            pid = agent.proc.pid
            children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
            self.assertTrue(children, "the MCP process must have a resident Atlas child")
            raise RuntimeError("injected interruption")
        self.assertIsNotNone(agent.proc.poll())
        self.assertFalse(any(Path("/proc", pid).exists() for pid in children))
        self.assertTrue(all(proc.poll() is not None for proc in stack.daemons))
        self.assertFalse(stack.root.exists())
        self.assertFalse(relay.run([*stack.engine, "ps", "-aq", "--filter", "name=" + stack.container]))
        for sig, prior in old_handlers.items():
            self.assertEqual(signal.getsignal(sig), prior)

    def test_sigterm_unwinds_unittest_fixture(self):
        self._supervise_sigterm(during_teardown=False)

    def test_sigterm_during_database_removal(self):
        self._supervise_sigterm(during_teardown=True)

    def _supervise_sigterm(self, *, during_teardown):
        engine, _ = relay.local_pg16()
        scratch = Path(os.environ.get("PM_RELAY_SCRATCH", Path.home() / ".cache/pm725-relay"))
        scratch.mkdir(parents=True, exist_ok=True)
        with relay._fixture_signals(), tempfile.TemporaryDirectory(dir=scratch) as directory:
            root = Path(directory).resolve()
            marker = root / "ready"
            program = (
                "import unittest; from tests.test_real_host_relay_e2e import _signal_probe; "
                f"result = unittest.TextTestRunner().run(unittest.FunctionTestCase(lambda: _signal_probe({during_teardown}))); "
                "raise SystemExit(not result.wasSuccessful())"
            )
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", program],
                cwd=ROOT,
                start_new_session=True,
                env=dict(os.environ, PM_RELAY_SCRATCH=str(root)),
            )
            container = None
            clean = False
            try:
                relay.until(lambda: marker.is_file() or child.poll() is not None, "unittest child startup", 90)
                self.assertTrue(marker.is_file(), "child exited before starting the fixture")
                state = relay.read(marker)
                self.assertEqual(Path(state["root"]).parent, root)
                self.assertRegex(state["container"], r"^pm725-relay-[a-f0-9]{20}$")
                container = state["container"]
                pids = [Path("/proc", str(pid)) for pid in state["pids"]]
                if not during_teardown:
                    self.assertTrue(all(p.exists() for p in pids))
                child.terminate()
                (root / "resume").touch()
                self.assertEqual(child.wait(timeout=30), 0)
                self.assertFalse(any(p.exists() for p in pids), "a fixture child survived SIGTERM")
                self.assertFalse(Path(state["root"]).exists())
                self.assertFalse(relay.run([*engine, "ps", "-aq", "--filter", "name=" + container]))
                clean = True
            finally:
                # Contain a failing regression too. Assertions above precede this fallback.
                if not clean:
                    if child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=20)
                        except subprocess.TimeoutExpired:
                            pass
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait(timeout=10)
                if container and relay.run([*engine, "ps", "-aq", "--filter", "name=" + container]):
                    relay.run([*engine, "rm", "--force", "--volumes", container])


if __name__ == "__main__":
    unittest.main()
