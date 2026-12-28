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
import handoff as handoff_module
from handoff import check_pm_draft, handoff_from_dict, promote_draft_to_kb_v3
from mcp_server import Research1227App
from verifier import verify_host_leaf

from scripts import run_real_host_relay_e2e as relay

BAD_STATEMENT = "theorem harmless : True"
BAD_PROOF = "by exact False.elim"
SPOOF = {"status": "kernel_checked", "axioms": []}


class HandoffWireTests(unittest.TestCase):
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

    def test_leaf_proof_has_top_level_proof_body_on_wire_and_in_knowledge(self):
        fields = dict(self.fields, delivery_kind="leaf_proof", trust_state="verified")
        for bad in ("", "  ", None, 1):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "proof_body"):
                handoff_from_dict(dict(fields, proof_body=bad))
        proof = "by\n  exact Nat.not_lt_of_ge (Nat.mul_le_mul h h)"
        handoff = handoff_from_dict(dict(fields, proof_body=proof))
        payload = handoff.prepare_pm_delivery(self.pm, **self.args)["payload"]
        self.assertEqual(payload["kind"], "leaf_proof")
        body = json.loads(payload["content"])
        self.assertEqual(body["proof_body"], proof)
        self.assertEqual(body["category"], "lemmas")
        self.assertEqual(body["trust_state"], "draft")
        self.assertEqual(body["verification_status"], "unverified")
        self.assertEqual(json.loads(handoff.to_pm_knowledge_entry("draft")["content"]), body)
        self.assertNotIn("proof_body", handoff_from_dict(self.fields).to_dict())

    def test_only_missing_timestamp_is_restored_on_retry(self):
        old = "2001-01-01T00:00:00Z"
        initial = handoff_from_dict(dict(self.fields, created_at=old))
        prepared = initial.prepare_pm_delivery(self.pm, **self.args)
        other = relay.bridge.PMBridgeClient(self.pm.base_url, outbox_dir=self.pm.outbox_dir)
        retry = handoff_from_dict(self.fields)
        self.assertEqual(retry.prepare_pm_delivery(other, **self.args), prepared)
        self.assertEqual(retry.created_at, old)
        for change in ({"created_at": "2001-01-02T00:00:00Z"}, {"findings": "changed"}):
            with self.subTest(change=change), self.assertRaises(relay.bridge.BridgeError) as caught:
                handoff_from_dict(self.fields | change).prepare_pm_delivery(other, **self.args)
            self.assertEqual(caught.exception.error_code, "request_id_conflict")
        self.assertEqual(other.load_outbox("project", "work", "retry"), prepared)

    def test_cross_account_recount_detects_changed_finite_observations(self):
        result = relay.survey(0)
        self.assertEqual((result["through"], result["rough_pairs"], result["prime_pairs"]), (1000, 27556, 8054))
        relay.reproduce_counts(result)
        with self.assertRaisesRegex(AssertionError, "prime_pairs"):
            relay.reproduce_counts(result | {"prime_pairs": result["prime_pairs"] + 1})

    def test_refutation_marker_matches_host_literal_prefix(self):
        for note in ("STATEMENT_FALSE", "STATEMENT_FALSE: 25 survives"):
            self.assertTrue(relay.bridge.is_statement_false_note(note))
        for note in ("statement_false:", "no STATEMENT_FALSE:", "STATEMENT_FALSE_POSITIVE", "STATEMENT-FALSE:"):
            self.assertFalse(relay.bridge.is_statement_false_note(note))
        self.pm.dry_run = True
        reply = self.pm.review_delivery(
            project_id="project",
            delivery_id="delivery",
            version=1,
            decision="needs_revision",
            note="  STATEMENT_FALSE: 25 survives",
            statement_false=True,
            reviewer_id="agent-c",
            author_id="agent-b",
        )
        self.assertEqual(reply["body"]["note"], "STATEMENT_FALSE: 25 survives")

    def test_draft_must_match_delivery_and_cannot_change_during_review(self):
        handoff = handoff_from_dict(self.fields)
        prepared = handoff.prepare_pm_delivery(self.pm, **self.args, category="conjectures")
        receipt = dict(
            self.args,
            author_id="agent-b",
            delivery_id="first",
            version=2,
            content_sha256=prepared["expected_content_sha256"],
            bench_id="research-1227",
            manifest_version="3.0.0",
        )
        receipt.pop("entry_id")
        remote = dict(receipt, content=prepared["payload"]["content"])
        path = handoff.save_draft(self.kb, "draft", category="conjectures", delivery_receipt=receipt)
        snapshot = check_pm_draft(self.kb, "draft", remote, "agent-b", 2)
        self.assertEqual(snapshot["category"], "conjectures")
        for key, value in (
            ("delivery_id", "other"),
            ("author_id", "other"),
            ("version", 1),
            ("project_id", "other"),
            ("content_sha256", "0" * 64),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                check_pm_draft(self.kb, "draft", remote | {key: value}, "agent-b", 2)
        path.write_text(json.dumps(dict(snapshot, findings="unreviewed")), encoding="utf-8")
        with self.assertRaises(ValueError):
            check_pm_draft(self.kb, "draft", remote, "agent-b", 2)
        with self.assertRaises(ValueError):
            promote_draft_to_kb_v3(
                self.kb,
                "draft",
                decision="accepted",
                reviewer_id="agent-c",
                author_id="agent-b",
                expected_draft=snapshot,
            )
        self.assertEqual(list(self.kb.rglob("*.json")), [path])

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

    def test_no_direct_promotion_from_reviewer_json(self):
        path, _ = self._bound_draft(
            delivery_kind="leaf_proof", findings=BAD_STATEMENT, proof_body=BAD_PROOF, conditionality="unconditional"
        )
        self.assertEqual(relay.read(path)["proof_body"], BAD_PROOF)
        result = promote_draft_to_kb_v3(
            self.kb, "draft", decision="accepted", reviewer_id="agent-c", author_id="agent-b", lean_receipt=SPOOF
        )
        doc = relay.read(result)
        self.assertEqual(doc["trust_state"], "reviewed")
        self.assertNotIn("lean_receipt", doc["review"])
        claimed = handoff_from_dict(dict(self.fields, trust_state="verified"), allow_trusted_state=True)
        with self.assertRaises(ValueError):
            claimed.save_to_kb_v3(self.kb, "self-report")

    def test_custodian_cannot_substitute_artifacts_or_bypass_host_l1(self):
        raw = b"theorem localProof : True := True.intro\n"
        fields = dict(self.fields, artifact_paths=["proof.lean"], artifact_hashes={"proof.lean": relay.digest(raw)})
        handoff_from_dict(fields).save_draft(self.kb, "offline")
        self._bound_draft(**fields)
        with patch.object(handoff_module, "verify_lean_source") as kernel:
            for entry, data in (("offline", raw + b" "), ("draft", raw)):
                with self.subTest(entry=entry), self.assertRaises(ValueError):
                    promote_draft_to_kb_v3(
                        self.kb, entry, decision="accepted", reviewer_id="agent-c", author_id="agent-b",
                        lean_artifact=("proof.lean", data, "localProof"),
                    )
                self.assertTrue((self.kb / "_drafts" / f"{entry}.json").is_file())
            kernel.assert_not_called()

    def test_failed_or_unreproducible_leaf_cannot_be_verified(self):
        path, remote = self._bound_draft(
            delivery_kind="leaf_proof", findings=BAD_STATEMENT, proof_body=BAD_PROOF, conditionality="unconditional"
        )
        args = {
            "project_id": "project",
            "delivery_id": "first",
            "version": 2,
            "decision": "accepted",
            "reviewer_id": "agent-c",
            "author_id": "agent-b",
            "note": "audit",
            "entry_id": "draft",
            "lean_receipt": SPOOF,
            "lean_verification": SPOOF,
            "sync_knowledge": True,
        }
        app = Research1227App(pm_client=self.pm, kb_v3_root=self.kb, telemetry_path=self.kb.parent / "calls")
        host_review = {"delivery_id": "first", "version": 2, "review_status": "accepted", "reviewer_id": "agent-c"}
        with (
            patch.object(self.pm, "get_delivery", return_value=remote),
            patch.object(self.pm, "review_delivery", return_value=host_review),
            patch.object(self.pm, "record_knowledge", return_value={}) as publish,
            patch.object(self.pm, "get_work", side_effect=AssertionError("unverified delivery")),
        ):
            reply = app.call_tool("pm1227_pm_review", args)
            self.assertFalse(reply["isError"], reply)
            self.assertEqual(publish.call_args.kwargs["metadata"]["trust_state"], "reviewed")
            self.assertFalse(path.exists())
        # Even a claimed Host pass must fail closed when the exact source cannot be checked.
        remote["verification_status"] = "verified"
        work = dict(
            remote,
            kind="theorem_node",
            spec={"frozen_statement": BAD_STATEMENT, "imports": ["Init"]},
            manifest={
                "bench_id": relay.LEAN,
                "version": "0.1.0",
                "delivery_kinds": {"leaf_proof": {"auto_verify_capability": "lean4:l1"}},
            },
        )
        with (
            patch.object(self.pm, "get_work", return_value=work),
            patch.dict(os.environ, {"PATH": "", "PM_LEAN_BIN": "", "LEAN_COMMAND": ""}),
            patch("local_contract.lean_check") as launch,
        ):
            self.assertIsNone(verify_host_leaf(self.pm, remote))
            launch.assert_not_called()
        with patch.object(self.pm, "get_work", return_value=work), patch("verifier.verify_lean_source") as kernel:
            for failure in [
                {"status": "rejected", "exit_code": 1},
                {"status": "unverified", "reason": "lean_missing"},
                {"status": "kernel_checked", "exit_code": 0, "axioms": ["sorryAx"]},
            ]:
                kernel.return_value = failure
                self.assertIsNone(verify_host_leaf(self.pm, remote))
                kernel.assert_called_with(
                    relay.lean_source(BAD_STATEMENT, BAD_PROOF), declaration="harmless", command=None
                )
            kernel.reset_mock()
            self.assertIsNone(verify_host_leaf(self.pm, dict(remote, content_sha256="0" * 64)))
            work["delivery_id"] = "another"
            self.assertIsNone(verify_host_leaf(self.pm, remote))
            kernel.assert_not_called()

    def test_only_legacy_drafts_allow_documented_differences(self):
        path, remote = self._bound_draft(created_at="2025-12-31T23:59:59Z")
        strict = relay.read(path)
        old = dict(strict)
        old.pop("_pm_draft_format")
        override = {"category": "conjectures", "kind": "conjecture"}
        next_second = {"created_at": "2026-01-01T00:00:00Z"}
        for change in (override, next_second, override | next_second):
            with self.subTest(change=change):
                path.write_text(json.dumps(strict | change))
                with self.assertRaises(ValueError):
                    check_pm_draft(self.kb, "draft", remote, "agent-b", 2)
                path.write_text(json.dumps(old | change))
                self.assertEqual(check_pm_draft(self.kb, "draft", remote, "agent-b", 2), strict)
                self.assertEqual(relay.read(path), strict)
        for change in (
            {"kind": "conjecture"},
            {"created_at": "2026-01-01T00:00:01Z"},
            override | {"findings": "not in delivery"},
            next_second | {"assumptions": ["extra"]},
        ):
            path.write_text(json.dumps(old | change))
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_pm_draft(self.kb, "draft", remote, "agent-b", 2)
        path.write_text(json.dumps(old | override))
        with self.assertRaises(ValueError):
            check_pm_draft(self.kb, "draft", dict(remote, content=remote["content"] + " "), "agent-b", 2)
        with self.assertRaises(relay.bridge.BridgeError):
            handoff_from_dict(self.fields).prepare_pm_delivery(self.pm, **self.args, category="conjectures")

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


class LiveHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        host = os.environ.get("PM_HOST_BIN")
        if not host or not Path(host).is_file():
            raise unittest.SkipTest("live relay needs PM_HOST_BIN")
        if not relay.local_pg16():
            raise unittest.SkipTest("live relay needs a local cached PostgreSQL 16 container image")

    def test_four_agent_dual_bench_relay(self):
        self.assertEqual(
            relay.exercise(),
            {
                "works": 9,
                "deliveries": 10,
                "sources": 11,
                "cross_bench": 5,
                "artifacts": 18,
                "knowledge": 9,
                "drafts": 1,
            },
        )

    def test_failed_l1_never_reaches_unconditional_search(self):
        with (
            relay.live_stack() as stack,
            relay.Agent("agent-d", stack.actor_env("agent-d")) as author,
            relay.Agent("agent-c", stack.actor_env("agent-c")) as reviewer,
        ):
            spec = {"frozen_statement": BAD_STATEMENT, "imports": ["Init"], "allowed_imports": ["Init"]}
            author.create("badleaf", bench=relay.LEAN, spec=spec)
            receipt = author.submit(
                author.claim("badleaf"),
                "badleaf",
                BAD_STATEMENT,
                delivery_kind="leaf_proof",
                proof_body=BAD_PROOF,
                conditionality="unconditional",
                evidence_level="formal",
            )
            source = relay.lean_source(BAD_STATEMENT, BAD_PROOF)
            relay.trusted_receipt(stack, reviewer.delivery(receipt), source, expected_outcome="failed")
            remote = reviewer.delivery(receipt)
            self.assertEqual(remote["verification_status"], "unverified")
            independent = reviewer.rpc(
                "tools/call", {"name": "pm1227_lean_verify", "arguments": {"source": source, "declaration": "harmless"}}
            )
            self.assertTrue(independent["isError"])
            self.assertEqual(json.loads(independent["content"][0]["text"])["status"], "rejected")
            doc = reviewer.review(remote, "Review the failure record only.", lean=SPOOF)
            self.assertNotIn("lean_receipt", doc["review"])
            self.assertEqual(doc["verification_status"], "reviewed")
            knowledge = stack.admin.get_knowledge(relay.PROJECT, "badleaf")
            for item in (doc, knowledge["metadata"], json.loads(knowledge["content"]), reviewer.hit("badleaf")):
                self.assertEqual(item["trust_state"], "reviewed")
            self.assertIsNone(reviewer.hit("badleaf", unconditional_only=True))
            self.assertEqual(reviewer.delivery(receipt)["verification_status"], "unverified")

    def test_review_preflight_and_durable_knowledge_recovery(self):
        with (
            relay.live_stack() as stack,
            relay.Agent("agent-a", stack.actor_env("agent-a")) as author,
            relay.Agent("agent-c", stack.actor_env("agent-c")) as reviewer,
        ):
            author.create("longtag")
            receipt = author.submit(author.claim("longtag"), "longtag", "invalid tag", tags=["界" * 43])
            pending = reviewer.delivery(receipt)
            error = reviewer.review(pending, "must stay pending", error="invalid_project_request")
            self.assertIn("tag", error["message"])
            reviewer.call(
                "pm_review",
                **relay.pointer(pending),
                entry_id="longtag",
                decision="needs_revision",
                note="please clarify",
                reviewer_id="agent-c",
                author_id="agent-a",
                statement_false="false",
                error="ValueError",
            )
            self.assertEqual(reviewer.delivery(receipt)["review_status"], "pending")
            self.assertTrue((stack.kb / "_drafts/longtag.json").is_file())
            self.assertFalse(relay.knowledge_ids(stack))
            self.assertFalse((stack.kb / "barriers/longtag.json").exists())

            author.create("sync")
            args = author.submission(author.claim("sync"), "sync", "retry publication")
            sent = author.call("pm_submit_handoff", **args)
            remote = reviewer.delivery(sent["receipt"])
            with (
                relay.lose_ack(stack, "/knowledge", before_forward=True) as (url, unavailable),
                relay.Agent("agent-c", dict(stack.actor_env("agent-c"), PM_BASE_URL=url)) as unavailable_client,
            ):
                unavailable_client.review(remote, "publish", error="bridge_error")
            promoted = stack.kb / "handoffs/sync.json"
            self.assertEqual(reviewer.delivery(sent["receipt"])["review_status"], "accepted")
            self.assertIn(promoted, unavailable["files"])
            self.assertFalse(relay.knowledge_ids(stack))
            self.assertFalse(Path(sent["draft_path"]).exists())
            before = promoted.read_bytes()
            with (
                relay.lose_ack(stack, "/knowledge") as (url, lost),
                relay.Agent("agent-c", dict(stack.actor_env("agent-c"), PM_BASE_URL=url)) as interrupted,
            ):
                interrupted.review(remote, "publish", error="bridge_error")
            self.assertEqual(unavailable["payload"], lost["payload"])
            self.assertEqual(relay.knowledge_ids(stack), {"sync"})
            reviewer.review(remote, "different review", error="ValueError")
            reviewer.review(dict(remote, version=2), "publish", error="ValueError")
            reviewer.review(pending, "publish", entry="sync", error="ValueError")
            # A new process must recover from disk even if Host committed the lost POST.
            with relay.Agent("agent-c", stack.actor_env("agent-c")) as restart:
                reply = restart.call(
                    "pm_review",
                    **relay.pointer(remote),
                    entry_id="sync",
                    decision="accepted",
                    note="publish",
                    author_id="agent-a",
                    reviewer_id="agent-c",
                    sync_knowledge=True,
                    refresh_atlas=True,
                )
                self.assertEqual(reply["knowledge_receipt"], lost["receipt"])
                self.assertEqual(restart.hit("sync")["trust_state"], "reviewed")
            self.assertEqual(relay.knowledge_ids(stack), {"sync"})
            events = reviewer.work("sync")["events"]
            self.assertEqual(sum(e["event_kind"] == "delivery.accepted" for e in events), 1)
            self.assertIsNone(author.call("pm_submit_handoff", **args)["draft_path"])
            self.assertEqual(before, promoted.read_bytes())
            self.assertFalse(Path(sent["draft_path"]).exists())

    def test_concurrent_first_send_with_a_lost_ack(self):
        with (
            relay.live_stack() as stack,
            relay.Agent("agent-a", stack.actor_env("agent-a")) as author,
            relay.lose_ack(stack) as (url, lost),
            relay.Agent("agent-a", dict(stack.actor_env("agent-a"), PM_BASE_URL=url)) as other,
        ):
            author.create("cold")
            args = author.submission(author.claim("cold"), "cold", "identical first sends")
            start = threading.Barrier(2, timeout=10)

            def submit(agent, error):
                start.wait()
                return agent.call("pm_submit_handoff", error=error, **args)

            with ThreadPoolExecutor(2) as pool:
                left = pool.submit(submit, author, None)
                right = pool.submit(submit, other, "bridge_error")
                receipt = left.result()["receipt"]
                self.assertIn("network error", right.result()["message"])
            self.assertEqual(receipt, lost["receipt"])
            with relay.Agent("agent-a", stack.actor_env("agent-a")) as retry:
                self.assertEqual(retry.call("pm_submit_handoff", **args)["receipt"], receipt)
            record = relay.read(next(Path(author.env["PM_OUTBOX_DIR"]).glob("*.json")))
            self.assertEqual(record["payload"], lost["payload"])
            self.assertEqual(record["receipt"], receipt)
            self.assertEqual(len(stack.admin.list_deliveries(relay.PROJECT)["items"]), 1)
            self.assertEqual(relay.read(stack.kb / "_drafts/cold.json")["pm_delivery_receipt"], receipt)

    def test_legacy_wire_replay_and_draft_ownership(self):
        with (
            relay.live_stack() as stack,
            relay.Agent("agent-a", stack.actor_env("agent-a")) as a,
            relay.Agent("agent-b", stack.actor_env("agent-b")) as b,
            relay.Agent("agent-c", stack.actor_env("agent-c")) as c,
        ):
            a.create("old")
            args = a.submission(a.claim("old"), "shared", "legacy finding", created_at="2026-01-01T00:00:00Z")
            # Reproduce #106: default category on the wire, override and next second on disk.
            handoff = handoff_from_dict(args["handoff"])
            pm = stack.client("agent-a")
            pm.outbox_dir = Path(a.env["PM_OUTBOX_DIR"])
            text, cfg, fp = handoff.to_pm_delivery_content(entry_id="shared")
            record = pm.prepare_delivery(
                project_id=relay.PROJECT,
                work_id="old",
                work_version=1,
                lease_epoch=1,
                request_id=args["request_id"],
                kind=handoff.delivery_kind,
                config_sha256=cfg,
                input_fingerprint=fp,
                evidence_level=handoff.evidence_level,
                content_text=text,
            )
            receipt = pm.submit_delivery(record)
            local = dict(
                json.loads(text),
                pm_delivery_receipt=receipt,
                category="conjectures",
                kind="conjecture",
                created_at="2026-01-01T00:00:01Z",
            )
            path = stack.kb / "_drafts/shared.json"
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(local), encoding="utf-8")
            replay = a.call("pm_submit_handoff", **args, category="conjectures")
            self.assertEqual(replay["receipt"], receipt)
            b.create("competing")
            other = b.submission(b.claim("competing"), "shared", "distinct finding")
            b.call("pm_submit_handoff", **other, error="ValueError")
            self.assertEqual(b.work("competing")["status"], "LEASED")
            self.assertEqual(relay.read(path), local)
            doc = c.review(c.delivery(receipt), "review original")
            self.assertEqual(doc["category"], "handoffs")
            self.assertEqual(doc["created_at"], json.loads(text)["created_at"])
            replay = a.call("pm_submit_handoff", **args, category="conjectures")
            self.assertIsNone(replay["draft_path"])
            self.assertFalse(path.exists())
            self.assertEqual(len(stack.admin.list_deliveries(relay.PROJECT)["items"]), 1)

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
