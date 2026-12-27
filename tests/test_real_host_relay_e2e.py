"""Regression checks for wire issues reproduced against ProofMesh v4 and a live opt-in relay."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "contracts/bench-1227")]
from handoff import check_pm_draft, handoff_from_dict, promote_draft_to_kb_v3

from scripts import run_real_host_relay_e2e as relay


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

    def test_cleanup_on_interrupted_run(self):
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


if __name__ == "__main__":
    unittest.main()
