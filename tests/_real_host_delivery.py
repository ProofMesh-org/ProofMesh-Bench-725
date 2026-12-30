"""Handoff payloads, replay, draft binding and proof verification."""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import handoff as handoff_module
from handoff import check_pm_draft, handoff_from_dict, promote_draft_to_kb_v3
from mcp_server import Research1227App
from verifier import verify_host_leaf

from scripts import run_real_host_relay_e2e as relay

BAD_STATEMENT = "theorem harmless : True"
BAD_PROOF = "by exact False.elim"
SPOOF = {"status": "kernel_checked", "axioms": []}


class DeliveryCases:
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
