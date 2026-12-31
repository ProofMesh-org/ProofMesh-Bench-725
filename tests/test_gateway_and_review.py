#!/usr/bin/env python3
"""纯黑板审稿闭环、租约回收、编辑部增删悬赏、单写入者 HTTP/MCP 网关与 Git 同步单测。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BENCH_1227_DIR = ROOT / "contracts" / "bench-1227"
if str(BENCH_1227_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_1227_DIR))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App, TOOL_SPECS  # noqa: E402

from _gateway_fixtures import _http_json, _make_kb_repo
from _gateway_http import GatewayHttpCases, GatewayTelemetryCases
from _gateway_registration import RegistrationCases
from _gateway_review_policy import ReviewPolicyCases


class BlackboardReviewAndGatewayTests(GatewayHttpCases, RegistrationCases, unittest.TestCase):
    def test_review_requires_evidence_for_bare_lgtm_and_records_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.post_card(
                entry_id="review-evidence", category="routes", author_id="agent-a",
                goal="goal", findings="finding", barriers="barrier",
            )
            with self.assertRaisesRegex(ValueError, "LGTM"):
                bb.review_draft("review-evidence", "agent-b", "accepted", "LGTM")
            result = bb.review_draft(
                "review-evidence", "agent-b", "accepted", "LGTM",
                model_id="review-model", verification_method="counterexample-check",
                evidence_summary="recomputed the boundary case and checked the cited dependency",
            )
            self.assertEqual(result["trust_state"], "reviewed")
            review = json.loads((repo / "kb/v3/routes/review-evidence.json").read_text(encoding="utf-8"))["review"]
            self.assertEqual(review["model_id"], "review-model")
            self.assertEqual(review["verification_method"], "counterexample-check")

    def test_direct_review_rejects_blank_evidence_for_bare_lgtm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.post_card(
                entry_id="review-blank-evidence", category="routes", author_id="agent-a",
                goal="goal", findings="finding", barriers="barrier",
            )
            for evidence in ("   ", " LGTM! ", "unknown", "Manual", "N/A", "无", [], False):
                with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, "evidence_summary"):
                    bb.review_draft("review-blank-evidence", "agent-b", "accepted", "LGTM",
                                    evidence_summary=evidence, model_id="model-b", verification_method="replay")
            for note in ("   ", " LGTM. ", "unknown", "manual"):
                with self.subTest(note=note), self.assertRaises(ValueError):
                    bb.review_draft("review-blank-evidence", "agent-b", "accepted", note)
            app = Research1227App(blackboard=bb, telemetry_path=Path(td) / "tel.jsonl")
            for field, value in (("model_id", "unknown"), ("verification_method", "manual"),
                                 ("evidence_summary", "   "), ("note", 42)):
                args = dict(entry_id="review-blank-evidence", reviewer_id="agent-b", decision="accepted",
                            note="LGTM", evidence_summary="Replayed the boundary case.",
                            model_id="model-b", verification_method="replay")
                args[field] = value
                with self.subTest(field=field):
                    self.assertTrue(app.call_tool("pm1227_blackboard_review", args)["isError"])
            self.assertEqual(bb.list_drafts()["drafts"][0]["review_count"], 0)

    def test_missing_review_fields_leave_draft_and_bounty_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            claim = bb.claim_bounty("bty-race-1", "agent-a", "explorer")
            bb.post_card(entry_id="proof-1", category="routes", author_id="agent-a",
                         goal="bound", findings="holds for n > 0", barriers="check zero",
                         bounty_id="bty-race-1", expected_generation=claim["bounty"]["claim_generation"])
            draft = repo / "kb/v3/_drafts/proof-1.json"
            bounty = repo / "blackboard/bounties.json"
            before = (draft.read_bytes(), bounty.read_bytes())
            evidence = dict(model_id="review-model", verification_method="boundary-check",
                            evidence_summary="Recomputed the bound at n=0 and n=1.")
            for field in evidence:
                incomplete = evidence.copy()
                del incomplete[field]
                with self.subTest(missing=field):
                    with self.assertRaisesRegex(ValueError, field):
                        bb.review_draft("proof-1", "agent-b", "accepted", "Checked both endpoints.",
                                        bounty_action="complete", **incomplete)
                    self.assertEqual((draft.read_bytes(), bounty.read_bytes()), before)
                    self.assertFalse((repo / "kb/v3/routes/proof-1.json").exists())

            subprocess.run([
                sys.executable, str(BENCH_1227_DIR / "workbench_cli.py"), "bb-review",
                "--kb-repo", str(repo), "--entry-id", "proof-1", "--reviewer", "agent-b",
                "--decision", "needs_revision", "--note", "Clarify the lower endpoint.",
                "--model-id", evidence["model_id"], "--verification-method", evidence["verification_method"],
                "--evidence-summary", evidence["evidence_summary"],
            ], check=True, capture_output=True, timeout=10)
            review = json.loads(draft.read_text(encoding="utf-8"))["review"]
            self.assertEqual({key: review[key] for key in evidence}, evidence)

    def test_pure_blackboard_review_and_refutation_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            app = Research1227App(kb_v3_root=repo / "kb/v3", blackboard=bb, telemetry_path=Path(td) / "tel.jsonl")
            self.assertEqual(len(TOOL_SPECS), 37)

            # 1. 认领 + 投递草稿 + 列表（认领时已顺带回收过期的 bty-exp-1）
            c1 = bb.claim_bounty("bty-race-1", "agent-a", "explorer", ttl_minutes=60)
            self.assertIn("bty-exp-1", c1["reaped_expired_ids"])
            bb.post_card(
                entry_id="cand-review-1",
                category="routes",
                author_id="agent-a",
                goal="探索新上界",
                findings="条件成立",
                barriers="需独立复核",
                bounty_id="bty-race-1", expected_generation=c1["bounty"]["claim_generation"],
            )
            dl = bb.list_drafts()
            self.assertEqual(dl["total"], 1)
            self.assertEqual(dl["drafts"][0]["entry_id"], "cand-review-1")

            check = dict(model_id="review-model", verification_method="proof-check",
                         evidence_summary="逐项核对上界推导，确认结论只在所列条件下成立。")

            # 2. 禁止自审
            with self.assertRaises(PermissionError):
                bb.review_draft("cand-review-1", "agent-a", "accepted", "self approve", **check)

            # 3. 退修保留在 _drafts/
            rev1 = bb.review_draft("cand-review-1", "agent-b", "needs_revision", "补齐条件说明", **check)
            self.assertEqual(rev1["trust_state"], "draft")
            self.assertTrue((repo / "kb/v3/_drafts/cand-review-1.json").is_file())

            # 4. 非作者通过 → 晋级 reviewed 并关闭悬赏
            rev2 = bb.review_draft("cand-review-1", "agent-b", "accepted", "复核通过",
                                   bounty_action="complete", **check)
            self.assertEqual(rev2["trust_state"], "reviewed")
            self.assertTrue((repo / "kb/v3/routes/cand-review-1.json").is_file())
            self.assertFalse((repo / "kb/v3/_drafts/cand-review-1.json").exists())
            self.assertEqual(rev2["bounty_updated"]["status"], "completed")

            # 5. 证伪立墓碑并传播 needs_recheck 给依赖卡片
            bb.post_card(
                entry_id="ce-base-1",
                category="counterexamples",
                author_id="agent-c",
                goal="反驳基础引理",
                findings="找到反例",
                barriers="无",
                refutes=["lem-base"],
            )
            r_ref = bb.review_draft(
                "ce-base-1", "agent-b", "refuted", "反例成立", model_id="review-model",
                verification_method="counterexample-check", evidence_summary="将反例代入 lem-base，前提成立但结论不成立。",
            )
            self.assertEqual(r_ref["trust_state"], "reviewed")
            self.assertTrue((repo / "kb/v3/counterexamples/ce-base-1.json").is_file())
            self.assertIn("lem-base", r_ref["marked_stale_entries"])
            self.assertIn("route-dep", r_ref["marked_stale_entries"])
            dep_doc = json.loads((repo / "kb/v3/routes/route-dep.json").read_text(encoding="utf-8"))
            self.assertTrue(dep_doc["needs_recheck"])
            self.assertEqual(dep_doc["stale_reason"], "refuted_by:ce-base-1")

            # 6. 验证 MCP 层调用 list_drafts 与 curate 回收过期租约、增删悬赏并保留协议链接
            bp = repo / "blackboard/bounties.json"
            b_doc = json.loads(bp.read_text(encoding="utf-8"))
            b_doc["bounties"].append(
                {
                    "id": "bty-exp-2",
                    "title": "待修剪回收的过期悬赏",
                    "role": "synthesizer",
                    "priority": "P2",
                    "status": "claimed",
                    "claimed_by": "stale-agent",
                    "claimed_role": "synthesizer",
                    "claimed_at": "2020-01-01T00:00:00Z",
                    "lease_expires_at": (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )
            bp.write_text(json.dumps(b_doc, ensure_ascii=False), encoding="utf-8")

            res_cur = app.call_tool(
                "pm1227_blackboard_curate",
                {
                    "editor_id": "editor-1",
                    "note": "二公预演修剪",
                    "add_bounties": [{"id": "bty-new-1", "title": "新悬赏", "role": "formalizer", "priority": "P1"}],
                    "close_bounty_ids": ["bty-exp-1"],
                },
            )
            self.assertFalse(res_cur["isError"])
            cur_data = json.loads(res_cur["content"][0]["text"])
            self.assertIn("bty-exp-2", cur_data["reaped_expired_ids"])
            self.assertEqual(cur_data["added_bounty_ids"], ["bty-new-1"])
            self.assertEqual(cur_data["closed_bounty_ids"], ["bty-exp-1"])
            bb_md = (repo / "BLACKBOARD.md").read_text(encoding="utf-8")
            self.assertIn("blackboard/MODERATOR_PROTOCOL.md", bb_md)
            self.assertIn("bty-new-1", bb_md)

    def test_lease_expiry_reap_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            ov = bb.overview()
            self.assertEqual(ov["expired_reclaimable_count"], 1)

            # 自动回收过期租约后可被新 Agent 认领
            c = bb.claim_bounty("bty-exp-1", "agent-fresh", "refuter", ttl_minutes=30)
            self.assertTrue(c["ok"])
            self.assertIn("bty-exp-1", c["reaped_expired_ids"])
            self.assertEqual(c["bounty"]["claimed_by"], "agent-fresh")

            # 非认领者且非强制释放被拒
            with self.assertRaises(PermissionError):
                bb.release_bounty("bty-exp-1", "other-agent", force=False)

            # 认领者主动退单成功
            rel = bb.release_bounty("bty-exp-1", "agent-fresh", reason="换题",
                                    expected_generation=c["bounty"]["claim_generation"])
            self.assertEqual(rel["bounty"]["status"], "open")


class P1BlackboardTests(GatewayTelemetryCases, ReviewPolicyCases, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = _make_kb_repo(Path(tmp.name))
        self.bb = BlackboardStore(self.root)
        self.log = self.root / "telemetry_calls.jsonl"
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.log)
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        clock = patch("blackboard._now_utc", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        env = patch.dict(os.environ, {"PM1227_BOUNTY_SHORT_TTL_MINUTES": "", "PM1227_BOUNTY_LONG_TTL_MINUTES": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_task_tiers_overrides_and_reclaim_at_exact_expiry(self):
        short = ("review", "refute", "counterexample", "regression", "verify")
        long = ("explore", "formalize", "analytic", "synthesize", "other")
        self.bb.curate_digest(editor_id="editor", add_bounties=[
            {"id": task, "task_type": task, "title": task, "role": "explorer"} for task in short + long
        ])
        for task in short + long:
            with self.subTest(task=task):
                bounty = self.bb.claim_bounty(task, "agent-a", "explorer")["bounty"]
                expiry = datetime.fromisoformat(bounty["lease_expires_at"])
                self.assertEqual((expiry - self.now).total_seconds(), 1800 if task in short else 3600)
        self.clock.return_value = self.now + timedelta(minutes=30)
        claim = self.bb.claim_bounty("review", "agent-b", "explorer")
        self.assertCountEqual(claim["reaped_expired_ids"], short)
        self.assertEqual(self.bb.overview()["claimed_bounties_count"], 6)
        self.clock.return_value = self.now + timedelta(minutes=60)
        reaped = self.bb.curate_digest(editor_id="editor")["reaped_expired_ids"]
        self.assertCountEqual(reaped, (*long, "review"))
        with patch.dict(os.environ, PM1227_BOUNTY_SHORT_TTL_MINUTES="15", PM1227_BOUNTY_LONG_TTL_MINUTES="150"):
            for task, override, expected in (("review", None, 15), ("explore", None, 150), ("verify", 60, 15),
                                             ("bty-exp-1", None, 15), ("bty-race-1", None, 150)):
                b = self.bb.claim_bounty(task, "agent-c", "explorer", ttl_minutes=override)["bounty"]
                self.assertEqual(b["lease_ttl_minutes"], expected)

    def test_renewal_requires_current_owner_and_progress_and_never_stacks(self):
        bid = "bty-race-1"
        with self.assertRaises(RuntimeError):
            self.bb.renew_bounty(bid, "agent-a", progress_note="unclaimed")
        claim = self.bb.claim_bounty(bid, "agent-a", "explorer", ttl_minutes=45)
        self.clock.return_value = self.now + timedelta(minutes=15)
        with self.assertRaises(PermissionError):
            self.bb.renew_bounty(bid, "agent-b", progress_note="wrong owner")
        for invalid in ("  ", None, 42):
            with self.assertRaises(ValueError):
                self.bb.renew_bounty(bid, "agent-a", progress_note=invalid)
        for progress in ({"progress_note": "checked cases 1–10"}, {"artifact_ref": "runs/10.json"}):
            b = self.bb.renew_bounty(bid, "agent-a", expected_generation=claim["bounty"]["claim_generation"],
                                     **progress)["bounty"]
            self.assertEqual(b["lease_expires_at"], "2030-01-01T01:00:00Z")
            self.assertEqual(b["claimed_at"], "2030-01-01T00:00:00Z")
            self.assertTrue(progress.items() <= b["last_heartbeat"].items())
        self.clock.return_value = self.now + timedelta(hours=1)
        with self.assertRaises(RuntimeError):
            self.bb.renew_bounty(bid, "agent-a", artifact_ref="late.json")
        reclaimed = self.bb.claim_bounty(bid, "agent-b", "explorer")
        self.assertIn(bid, reclaimed["reaped_expired_ids"])
        self.assertNotIn("last_heartbeat", reclaimed["bounty"])

    def gateway(self, tokens=None, sync=None):
        auth = GatewayAuth(tokens or {
            "owner": {"agent_id": "agent-a"}, "editor": {"agent_id": "agent-b", "can_curate": True},
        })
        gw = BlackboardGatewayServer(self.app, port=0, auth=auth, git_sync=sync)
        gw.start_background()
        self.addCleanup(gw.shutdown)
        self.base = "http://%s:%s" % gw.server_address
        return gw

    def call(self, tool, token="owner", headers=None, **args):
        return _http_json(self.base + "/mcp", method="POST",
                          headers={"Authorization": "Bearer " + token, **(headers or {})},
                          body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "pm1227_blackboard_" + tool, "arguments": args}})

    def test_stale_review_cannot_complete_or_reopen_reclaimed_bounty(self):
        for action in ("complete", "reopen"):
            bid = "bty-race-1"
            first = self.bb.claim_bounty(bid, "author", "explorer", ttl_minutes=5)["bounty"]
            self.bb.post_card(entry_id=action, author_id="author", category="routes", goal="Bound",
                              findings="Positive", barriers="Endpoints", bounty_id=bid,
                              expected_generation=first["claim_generation"])
            self.clock.return_value += timedelta(minutes=5)
            current = self.bb.claim_bounty(bid, "author", "explorer")["bounty"]
            self.assertEqual(current["claim_generation"], first["claim_generation"] + 1)
            result = self.bb.review_draft(action, "first", "accepted", "Checked", model_id="local",
                                          verification_method="replay", evidence_summary="Endpoints positive",
                                          bounty_action=action)
            self.assertEqual(result["trust_state"], "reviewed")
            self.assertIsNone(result["bounty_updated"])
            self.assertEqual(
                self.bb.overview()["claimed_bounties"],
                [{**current, "held_minutes": 0, "bound_draft_ids": []}],
            )
            self.bb.release_bounty(bid, "author", expected_generation=current["claim_generation"])

    def test_completion_requires_final_acceptance(self):
        claim = self.bb.claim_bounty("bty-race-1", "author", "explorer")
        self.post(bounty_id="bty-race-1", expected_generation=claim["bounty"]["claim_generation"])
        for decision in ("needs_revision", "refuted"):
            result = self.review(decision=decision, bounty_action="complete")
            self.assertIsNone(result["bounty_updated"])
            self.assertEqual(self.bb.overview()["claimed_bounties_count"], 1)

    def test_tier_ceiling_and_cumulative_horizon_under_heartbeat_spam(self):
        self.gateway()
        args = dict(bounty_id="bty-exp-1", role="refuter", ttl_minutes=1440, can_curate=True)
        response = self.call("claim", **args)[1]["result"]
        lease = json.loads(response["content"][0]["text"])["bounty"]
        self.assertEqual(lease["lease_ttl_minutes"], 30)
        for minute in (20, 40, 60, 80, 89):
            self.clock.return_value = self.now + timedelta(minutes=minute)
            lease = self.bb.renew_bounty("bty-exp-1", "agent-a", progress_note="still working",
                                         expected_generation=lease["claim_generation"])["bounty"]
            self.assertLessEqual(lease["lease_expires_at"], "2030-01-01T01:30:00Z")
        self.assertEqual(lease["lease_expires_at"], "2030-01-01T01:30:00Z")
        self.clock.return_value = self.now + timedelta(minutes=90)
        with self.assertRaises(RuntimeError):
            self.bb.renew_bounty("bty-exp-1", "agent-a", progress_note="too late")
        response = self.call("claim", "editor", **args)[1]["result"]
        self.assertEqual(json.loads(response["content"][0]["text"])["bounty"]["lease_ttl_minutes"], 1440)

    def test_gateway_renew_binds_identity_even_for_curators(self):
        self.gateway()
        args = {"bounty_id": "bty-exp-1"}
        status, response = self.call("claim", role="refuter", **args)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response["result"]["content"][0]["text"])["bounty"]["lease_ttl_minutes"], 30)
        args["expected_generation"] = json.loads(response["result"]["content"][0]["text"])["bounty"]["claim_generation"]
        args["progress_note"] = "replayed the first failing case"
        self.assertEqual(self.call("renew", "editor", agent_id="agent-a", **args)[0], 403)
        denied = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(denied["error_category"], "forbidden")
        self.assertEqual(denied["agent_id"], "agent-b")
        self.assertEqual(denied["retry_count"], 0)
        self.assertIs(denied["token_headers_present"], False)
        self.assertTrue(self.call("renew", "editor", **args)[1]["result"]["isError"])
        self.clock.return_value += timedelta(minutes=10)
        self.assertFalse(self.call("renew", **args)[1]["result"]["isError"])
        self.assertEqual(self.bb.overview()["claimed_bounties"][0]["lease_expires_at"], "2030-01-01T00:40:00Z")

    def post(self, **kwargs):
        self.bb.post_card(entry_id="route-01", category="routes", author_id="author",
                          goal="Check bound", findings="Positive for n > 0", barriers="Boundary case", **kwargs)

    def review(self, reviewer="first", model="gpt-5", decision="accepted", **kwargs):
        return self.bb.review_draft("route-01", reviewer, decision, "Checked the endpoint",
                                    reviewer_identity={"agent_id": reviewer, "model_id": model},
                                    model_id=model, verification_method="boundary-check",
                                    evidence_summary=kwargs.pop("evidence_summary", "At n=1 both sides equal one."),
                                    **kwargs)


if __name__ == "__main__":
    unittest.main()
