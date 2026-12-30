#!/usr/bin/env python3
"""T01 & T02 回归测试：目标命题绑定、双审防换源、LF 摘要、多跳证伪传播与语义一致性。"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BENCH_1227_DIR = ROOT / "contracts" / "bench-1227"
if str(BENCH_1227_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_1227_DIR))

from blackboard import BlackboardStore  # noqa: E402
from verifier import verify_lean_source  # noqa: E402


def _make_kb(base: Path) -> Path:
    for rel in (
        "blackboard",
        "tools",
        "kb/v3/lemmas",
        "kb/v3/routes",
        "kb/v3/barriers",
        "kb/v3/counterexamples",
        "kb/v3/handoffs",
        "kb/v3/_drafts",
    ):
        (base / rel).mkdir(parents=True, exist_ok=True)
    (base / "blackboard/state.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    (base / "blackboard/bounties.json").write_text(json.dumps({"schema_version": 1, "bounties": []}), encoding="utf-8")
    (base / "tools/registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
    return base


class T01TargetBindingTests(unittest.TestCase):
    def test_lean_verified_requires_frozen_target_statement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.post_card(
                entry_id="untargeted-1",
                category="lemmas",
                author_id="author-a",
                goal="∀ n : Nat, n = 0",
                findings="claimed proof",
                barriers="none",
            )
            with self.assertRaisesRegex(ValueError, "target_statement"):
                bb.review_draft(
                    "untargeted-1",
                    "reviewer-b",
                    "accepted",
                    "try promote without target",
                    lean_source="theorem fixedZero : (0 : Nat) = 0 := rfl",
                    lean_declaration="fixedZero",
                    model_id="gpt-6",
                    verification_method="lean4",
                    evidence_summary="checked fixedZero",
                )

    def test_lean_target_mismatch_rejected_and_match_records_lf_sha_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb(Path(td) / "kb")
            bb = BlackboardStore(repo)
            src_crlf = "theorem fixedZero : (0 : Nat) = 0 := rfl\r\n"
            expected_lf_sha = hashlib.sha256(src_crlf.replace("\r\n", "\n").encode("utf-8")).hexdigest()

            bb.post_card(
                entry_id="bad-target-1",
                category="lemmas",
                author_id="author-a",
                goal="∀ n : Nat, n = 0",
                target_statement="∀ n : Nat, n = 0",
                findings="claimed",
                barriers="none",
            )
            with patch(
                "blackboard._run_lean_verify",
                return_value={"status": "rejected", "reason": "target_type_mismatch", "exit_code": 1, "axioms": []},
            ):
                with self.assertRaisesRegex(RuntimeError, "target_type_mismatch"):
                    bb.review_draft(
                        "bad-target-1",
                        "reviewer-b",
                        "accepted",
                        "checked",
                        lean_source=src_crlf,
                        lean_declaration="fixedZero",
                        model_id="gpt-6",
                        verification_method="lean4",
                        evidence_summary="checked declaration type",
                    )

            bb.post_card(
                entry_id="good-target-1",
                category="lemmas",
                author_id="author-a",
                goal="(0 : Nat) = 0",
                target_statement="(0 : Nat) = 0",
                findings="fixed zero",
                barriers="none",
            )
            with patch(
                "blackboard._run_lean_verify",
                return_value={
                    "status": "kernel_checked",
                    "exit_code": 0,
                    "declaration": "Demo.fixedZero",
                    "axioms": [],
                    "stdout": "'Demo.fixedZero' does not depend on any axioms",
                    "stderr": "",
                    "lean_version": "Lean (version 4.36.0, test)",
                    "target_matched": True,
                },
            ):
                ok = bb.review_draft(
                    "good-target-1",
                    "reviewer-b",
                    "accepted",
                    "verified exact match",
                    lean_source=src_crlf,
                    lean_declaration="fixedZero",
                    model_id="gpt-6",
                    verification_method="lean4",
                    evidence_summary="kernel verified exact target",
                )
            self.assertEqual(ok["trust_state"], "verified")
            receipt = ok["lean_receipt"]
            self.assertEqual(receipt["declaration"], "Demo.fixedZero")
            self.assertEqual(receipt["target_statement"], "(0 : Nat) = 0")
            self.assertEqual(receipt["lean_version"], "Lean (version 4.36.0, test)")
            self.assertEqual(receipt["source_sha256"], expected_lf_sha)
            lean_file_bytes = (repo / receipt["source_path"]).read_bytes()
            self.assertNotIn(b"\r\n", lean_file_bytes)
            self.assertEqual(hashlib.sha256(lean_file_bytes).hexdigest(), expected_lf_sha)

    def test_double_review_rejects_swapped_lean_source_or_refutes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.post_card(
                entry_id="dbl-1",
                category="lemmas",
                author_id="author-a",
                goal="goal",
                target_statement="(0 : Nat) = 0",
                findings="f",
                barriers="b",
                core_route=True,
            )
            bb.review_draft(
                "dbl-1",
                "rev-1",
                "accepted",
                "first ok",
                lean_source="theorem a : (0 : Nat) = 0 := rfl",
                lean_declaration="a",
                model_id="gpt-6",
                verification_method="lean4",
                evidence_summary="first check ok",
                reviewer_identity={"agent_id": "rev-1", "model_family": "openai"},
            )
            with self.assertRaisesRegex(ValueError, "首审绑定不一致"):
                bb.review_draft(
                    "dbl-1",
                    "rev-2",
                    "accepted",
                    "swap source",
                    lean_source="theorem b : (0 : Nat) = 0 := rfl",
                    lean_declaration="b",
                    model_id="claude-4",
                    verification_method="lean4",
                    evidence_summary="second check ok",
                    reviewer_identity={"agent_id": "rev-2", "model_family": "anthropic"},
                )

    def test_verify_lean_source_rejects_bad_expected_type_syntax(self) -> None:
        res = verify_lean_source("theorem t : True := trivial", declaration="t", expected_type="True := trivial")
        self.assertEqual(res["status"], "rejected")
        self.assertEqual(res["reason"], "invalid_expected_type")


class T02RefutationPropagationTests(unittest.TestCase):
    def test_multihop_propagation_and_self_false_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb(Path(td) / "kb")
            for eid, cat, deps, derivs in (
                ("node-a", "lemmas", [], []),
                ("node-b", "lemmas", ["node-a"], []),
                ("node-c", "routes", ["node-b"], []),
                ("node-d", "handoffs", [], ["node-c"]),
                ("node-u", "lemmas", [], []),
            ):
                (repo / f"kb/v3/{cat}/{eid}.json").write_text(
                    json.dumps(
                        {
                            "entry_id": eid,
                            "id": eid,
                            "category": cat,
                            "title": eid,
                            "trust_state": "reviewed",
                            "depends_on": deps,
                            "derived_from": derivs,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            bb = BlackboardStore(repo)
            # 1. 有 refutes 目标：反例卡自身是有效 reviewed counterexample，多跳下游全标记 needs_recheck
            bb.post_card(
                entry_id="ce-a",
                category="counterexamples",
                author_id="author-c",
                goal="refute A",
                findings="n=1 breaks A",
                barriers="none",
                refutes=["node-a"],
            )
            r = bb.review_draft(
                "ce-a",
                "rev-b",
                "refuted",
                "counterexample confirmed",
                model_id="gpt-6",
                verification_method="counterexample-eval",
                evidence_summary="plugged n=1 into node-a and got 1=0 contradiction",
            )
            self.assertEqual(r["trust_state"], "reviewed")
            self.assertEqual(r["path"], "kb/v3/counterexamples/ce-a.json")
            self.assertCountEqual(r["marked_stale_entries"], ["node-a", "node-b", "node-c", "node-d"])
            d_doc = json.loads((repo / "kb/v3/handoffs/node-d.json").read_text(encoding="utf-8"))
            self.assertTrue(d_doc["needs_recheck"])
            self.assertEqual(d_doc["invalidated_by"], ["ce-a"])
            u_doc = json.loads((repo / "kb/v3/lemmas/node-u.json").read_text(encoding="utf-8"))
            self.assertFalse(u_doc.get("needs_recheck", False))

            # 2. 无 refutes 目标：卡片自身命题错误，落盘 barriers + trust_state=refuted + statement_false=True
            bb.post_card(
                entry_id="bad-self-1",
                category="lemmas",
                author_id="author-x",
                goal="false claim",
                findings="wrong step",
                barriers="broken",
            )
            r2 = bb.review_draft(
                "bad-self-1",
                "rev-b",
                "refuted",
                "statement itself is false",
                model_id="gpt-6",
                verification_method="manual-audit",
                evidence_summary="counterexample n=1 violates claimed identity directly",
            )
            self.assertEqual(r2["trust_state"], "refuted")
            self.assertEqual(r2["path"], "kb/v3/barriers/bad-self-1.json")
            saved = json.loads((repo / r2["path"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["review"]["decision"], "needs_revision")
            self.assertTrue(saved["review"]["statement_false"])


if __name__ == "__main__":
    unittest.main()
