"""Offline custody must verify the declared type, even when the source compiles."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "contracts/bench-1227"))
import handoff
from blackboard import BlackboardStore

SOURCE = b"theorem fixedZero : (0 : Nat) = 0 := rfl"
RIGHT = "(0 : Nat) = 0"
WRONG = "∀ n : Nat, n = 0"


class OfflineTargetTests(unittest.TestCase):
    def promote(self, root, target):
        name = "kb/v3/lemmas/fixed.lean"
        path = root / name
        path.parent.mkdir(parents=True)
        path.write_bytes(SOURCE)
        item = handoff.handoff_from_dict(dict(
            goal="Prove the requested equality", target_statement=target, findings="See fixedZero",
            assumptions=[], barriers="None", evidence=[name], next_steps=["Review"],
            author_id="alice", conditionality="unconditional", artifact_paths=[name]))
        item.compute_artifact_hashes(root)
        kb = root / "kb/v3"
        draft = item.save_draft(kb, "fixed", category="lemmas")
        self.assertEqual(json.loads(draft.read_bytes()).get("target_statement"), target)
        out = handoff.promote_draft_to_kb_v3(
            kb, "fixed", decision="accepted", reviewer_id="bob", author_id="alice",
            lean_artifact=(name, SOURCE, "fixedZero"))
        return json.loads(out.read_bytes())

    def test_missing_target_is_only_reviewed(self):
        with tempfile.TemporaryDirectory() as td, patch.object(handoff, "verify_lean_source") as verify:
            doc = self.promote(Path(td), None)
            verify.assert_not_called()
            self.assertEqual(doc["trust_state"], "reviewed")
            self.assertNotIn("lean_receipt", doc["review"])

    def test_offline_verifier_receives_frozen_type(self):
        result = dict(status="kernel_checked", exit_code=0, axioms=[], declaration="fixedZero",
                      expected_type=RIGHT, target_matched=True)
        with patch.object(handoff, "verify_lean_source", return_value=result) as verify:
            with tempfile.TemporaryDirectory() as td:
                self.assertEqual(self.promote(Path(td), RIGHT)["trust_state"], "verified")
                self.assertEqual(verify.call_args.kwargs["expected_type"], RIGHT)
            with tempfile.TemporaryDirectory() as td, self.assertRaises(ValueError):
                self.promote(Path(td), WRONG)
            self.assertEqual(verify.call_args.kwargs["expected_type"], WRONG)

    def test_incomplete_receipt_never_promotes(self):
        for value in ({}, {"target_matched": 1}, {"target_matched": False}):
            result = dict(status="kernel_checked", exit_code=0, axioms=[], expected_type=RIGHT,
                          declaration="fixedZero", **value)
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td:
                with patch.object(handoff, "verify_lean_source", return_value=result):
                    with self.assertRaises(ValueError):
                        self.promote(Path(td), RIGHT)
                store = BlackboardStore(Path(td))
                store.post_card(entry_id="bb", category="lemmas", author_id="alice", goal="Prove it",
                                findings="See fixedZero", barriers="None", target_statement=RIGHT)
                with patch.object(store, "_run_lean_verify", return_value=result):
                    with self.assertRaises(RuntimeError):
                        store.review_draft("bb", "bob", "accepted", "Checked proof", model_id="local",
                                           verification_method="Lean", evidence_summary="Checked fixedZero",
                                           lean_source=SOURCE.decode(), lean_declaration="fixedZero")

    @unittest.skipUnless(os.environ.get("LEAN_COMMAND"), "LEAN_COMMAND is not configured")
    def test_real_lean_offline_target(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(ValueError, "target_type_mismatch"):
                self.promote(Path(td), WRONG)
            self.assertTrue((Path(td) / "kb/v3/_drafts/fixed.json").exists())
            self.assertFalse((Path(td) / "kb/v3/lemmas/fixed.json").exists())
        with tempfile.TemporaryDirectory() as td:
            doc = self.promote(Path(td), RIGHT)
            self.assertEqual(doc["trust_state"], "verified")
            receipt = doc["review"]["lean_receipt"]
            self.assertIs(receipt["target_matched"], True)
            self.assertEqual(receipt["target_statement"], RIGHT)
