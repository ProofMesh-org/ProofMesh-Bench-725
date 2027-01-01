"""Regression tests for beta2 feedback pool #003 fixes (F-011, F-012, F-010 ext, channel query, F-006 residual)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
TESTS_DIR = REPO_ROOT / "tests"
for _p in (str(BENCH_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _gateway_fixtures import _http_json, _make_kb_repo  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from extensions import CHANNEL_LIST, ExtensionContext, ExtensionRegistry  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class FeedbackPool003FixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.ext_registry = ExtensionRegistry(enabled=True)
        self.ext_ctx = ExtensionContext(
            repo_root=REPO_ROOT,
            kb_v3_root=self.repo / "kb" / "v3",
            blackboard=self.bb,
        )
        self.ext_registry.load_dir(REPO_ROOT / "extensions", self.ext_ctx)
        self.token_file = self.root / "tokens.json"
        self.auth = GatewayAuth(
            {
                "tok-hq": {"agent_id": "hq-owner", "can_curate": True, "can_review": True, "model_tier": "S", "scope": "full"},
                "tok-author": {"agent_id": "author-s", "can_review": False, "model_tier": "S", "scope": "draft_question"},
                "tok-rev": {"agent_id": "rev-s", "can_review": True, "model_tier": "S", "scope": "reviewer"},
            },
            token_file=self.token_file,
        )
        self.app = Research1227App(
            blackboard=self.bb,
            telemetry_path=self.root / "tel.jsonl",
            extension_registry=self.ext_registry,
        )
        self.gw = BlackboardGatewayServer(self.app, port=0, auth=self.auth, registration_passkey="join-003")
        self.gw.start_background()
        self.addCleanup(self.gw.shutdown)
        self.base = "http://%s:%s" % self.gw.server_address

    def _mcp(self, token: str, name: str, args: dict | None = None):
        return _http_json(
            f"{self.base}/mcp",
            method="POST",
            headers={"Authorization": f"Bearer {token}"},
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": args or {}},
            },
        )

    def test_f011_unknown_tool_returns_suggestions_while_ext_and_privileged_stay_403(self) -> None:
        st, resp = self._mcp("tok-author", "blackboard_overview", {})
        self.assertEqual(st, 200)
        self.assertTrue(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["error"], "unknown_tool:blackboard_overview")
        self.assertIn("pm1227_blackboard_overview", payload["suggestions"])

        st2, resp2 = self._mcp("tok-author", "blackboard_overview_nonexistent", {})
        self.assertEqual(st2, 200)
        self.assertTrue(resp2["result"]["isError"])
        payload2 = json.loads(resp2["result"]["content"][0]["text"])
        self.assertEqual(payload2["error"], "unknown_tool:blackboard_overview_nonexistent")
        self.assertIsInstance(payload2["suggestions"], list)

        # 红线回归：未知 ext_* 工具对非 full 令牌仍返回 HTTP 403。
        st_ext, _ = self._mcp("tok-author", "ext_future_tool", {})
        self.assertEqual(st_ext, 403)

        # 存在的特权工具仍返回 HTTP 403。
        st_priv, _ = self._mcp("tok-author", "pm1227_blackboard_curate", {"editor_id": "author-s"})
        self.assertEqual(st_priv, 403)

    def test_f012_curate_preserves_long_title_summary_acceptance_refs_and_spec_ref(self) -> None:
        long_title = "验证 SV-62 负参数情形下的素数对等价命题：" + "参数 c 不依赖 x 且仅密度一不足以结案。" * 10
        self.assertGreater(len(long_title), 240)
        self.bb.curate_digest(
            editor_id="hq-owner",
            add_bounties=[
                {
                    "id": "bty-f012-long",
                    "title": long_title,
                    "role": "refuter",
                    "priority": "P0",
                    "min_model_tier": "S",
                    "acceptance_criteria": ["给出精确定义与推导", "附上可复算检验"],
                    "refs": ["card-sv62-001", "card-sv62-002"],
                    "spec_ref": "handoff-0123456789abcdef01234567",
                },
                {
                    "id": "bty-f012-explicit",
                    "title": "短标题",
                    "summary": "这里是完整的数学规格说明，不会丢失。",
                    "acceptance": "提交 Lean 或精确反例。",
                    "role": "explorer",
                },
            ],
        )
        doc = json.loads((self.repo / "blackboard" / "bounties.json").read_text(encoding="utf-8"))
        by_id = {b["id"]: b for b in doc["bounties"]}

        b_long = by_id["bty-f012-long"]
        self.assertEqual(len(b_long["title"]), 240)
        self.assertEqual(b_long["summary"], long_title)
        self.assertEqual(b_long["acceptance_criteria"], ["给出精确定义与推导", "附上可复算检验"])
        self.assertEqual(b_long["refs"], ["card-sv62-001", "card-sv62-002"])
        self.assertEqual(b_long["spec_ref"], "handoff-0123456789abcdef01234567")

        b_exp = by_id["bty-f012-explicit"]
        self.assertEqual(b_exp["summary"], "这里是完整的数学规格说明，不会丢失。")
        self.assertEqual(b_exp["acceptance_criteria"], "提交 Lean 或精确反例。")

    def test_f010_ext_non_hq_review_promotion_transitions_bounty_to_in_review_and_survives_expiry(self) -> None:
        self.bb.curate_digest(
            editor_id="hq-owner",
            add_bounties=[{"id": "bty-f010-auto", "title": "测试审后自动转 in_review", "role": "explorer"}],
        )
        claim = self.bb.claim_bounty("bty-f010-auto", "author-s", "explorer", ttl_minutes=20)
        gen = claim["bounty"]["claim_generation"]
        self.assertGreater(gen, 0)

        self.bb.post_card(
            entry_id="f010-delivery-card",
            category="lemmas",
            author_id="author-s",
            bounty_id="bty-f010-auto",
            expected_generation=gen,
            goal="Deliver bounty",
            findings="Proof sketch",
            barriers="None",
            evidence=["exact:42"],
        )

        # 不传 bounty_action（模拟 PM1227_BOUNTY_ACTION_HQ_ONLY=1 下的普通持证审稿员）
        with patch.dict(os.environ, {"PM1227_KB_AUTO_PUSH": "0"}):
            st_r, resp_r = self._mcp(
                "tok-rev",
                "pm1227_blackboard_review",
                {
                    "entry_id": "f010-delivery-card",
                    "decision": "accepted",
                    "note": "Checked carefully",
                    "model_id": "claude-opus-5.5",
                    "verification_method": "analytic_check",
                    "evidence_summary": "Verified n=42",
                },
            )
        self.assertEqual(st_r, 200)
        rdata = json.loads(resp_r["result"]["content"][0]["text"])
        self.assertEqual(rdata["trust_state"], "reviewed")
        # F-006 residual 断言：保留 github_url 但明确告知 github_pushed=False 与 read_via。
        self.assertTrue(rdata["github_url"])
        self.assertFalse(rdata["github_pushed"])
        self.assertEqual(rdata["read_via"], "pm1227_blackboard_get_card")
        self.assertIn("github_url_note", rdata)

        bu = rdata["bounty_updated"]
        self.assertIsNotNone(bu)
        self.assertEqual(bu["status"], "in_review")
        self.assertEqual(bu["delivered_entry_id"], "f010-delivery-card")
        self.assertEqual(bu["delivered_by"], "author-s")
        self.assertEqual(bu["reviewed_by"], "rev-s")
        self.assertTrue(bu["awaiting_hq_acceptance"])
        self.assertIsNone(bu["lease_expires_at"])

        # 人为把时钟拨到很久以后执行 curate 回收过期租约：in_review 绝不会被重开为 open。
        future_iso = (self.bb._now_utc() + timedelta(hours=5)).isoformat()
        with patch.object(self.bb, "_now_utc", return_value=self.bb._now_utc() + timedelta(hours=5)):
            cur = self.bb.curate_digest(editor_id="hq-owner")
        self.assertNotIn("bty-f010-auto", cur["reaped_expired_ids"])
        b_doc = json.loads((self.repo / "blackboard" / "bounties.json").read_text(encoding="utf-8"))
        b_item = next(b for b in b_doc["bounties"] if b["id"] == "bty-f010-auto")
        self.assertEqual(b_item["status"], "in_review", f"unexpected status after {future_iso}")

        # 验证 get_card / get_draft (promoted) 与 allow_post_promotion_append 均带 read_via / github_pushed。
        with patch.dict(os.environ, {"PM1227_KB_AUTO_PUSH": "0"}):
            card_res = self.bb.get_card("f010-delivery-card")
            self.assertTrue(card_res["github_url"])
            self.assertFalse(card_res["github_pushed"])
            self.assertEqual(card_res["read_via"], "pm1227_blackboard_get_card")

            draft_res = self.bb.get_draft("f010-delivery-card")
            self.assertEqual(draft_res["status"], "promoted")
            self.assertFalse(draft_res["github_pushed"])
            self.assertEqual(draft_res["read_via"], "pm1227_blackboard_get_card")

            append_res = self.bb.review_draft(
                "f010-delivery-card",
                "hq-owner",
                "accepted",
                "Second check",
                model_id="claude-opus-5.5",
                verification_method="analytic_check",
                evidence_summary="Second verification passed",
                allow_post_promotion_append=True,
            )
            self.assertTrue(append_res["appended_post_promotion"])
            self.assertEqual(append_res["model_family"], "anthropic")
            self.assertFalse(append_res["model_family_verified"])
            self.assertFalse(append_res["github_pushed"])
            self.assertEqual(append_res["read_via"], "pm1227_blackboard_get_card")

    def test_f010_ext_generation_zero_legacy_not_auto_transitioned(self) -> None:
        self.bb.curate_digest(
            editor_id="hq-owner",
            add_bounties=[{"id": "bty-gen0", "title": "Legacy gen0", "role": "explorer"}],
        )
        # 构造 claim_generation == 0 的遗留 claimed 状态。
        bp = self.repo / "blackboard" / "bounties.json"
        doc = json.loads(bp.read_text(encoding="utf-8"))
        legacy = next(b for b in doc["bounties"] if b["id"] == "bty-gen0")
        legacy.update(status="claimed", claimed_by="author-s", claim_generation=0)
        bp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

        self.bb.post_card(
            entry_id="f010-gen0-card",
            category="lemmas",
            author_id="author-s",
            bounty_id="bty-gen0", expected_generation=0,
            goal="Legacy card",
            findings="Sketch",
            barriers="None",
            evidence=["exact:1"],
        )
        res = self.bb.review_draft(
            "f010-gen0-card",
            "rev-s",
            "accepted",
            "Ok",
            model_id="claude-opus-5.5",
            verification_method="analytic_check",
            evidence_summary="Checked legacy",
        )
        self.assertIsNone(res["bounty_updated"])
        after = json.loads(bp.read_text(encoding="utf-8"))
        self.assertEqual(next(b for b in after["bounties"] if b["id"] == "bty-gen0")["status"], "claimed")

    def test_channel_list_query_and_author_filter_beyond_50_posts(self) -> None:
        target = self.bb.post_channel(
            channel="handoff",
            author_id="hq-owner",
            fields={
                "current_state": "Spec for bty-hq-s23-sv62-negative",
                "blocker": "Need rigorous negative-argument proof",
                "next_step": "Submit card with bounty_id=bty-hq-s23-sv62-negative",
            },
        )["post"]
        for i in range(60):
            self.bb.post_channel(
                channel="handoff",
                author_id="author-s",
                fields={
                    "current_state": f"noise post {i}",
                    "blocker": f"waiting for sublemma {i}",
                    "next_step": "continue",
                },
            )

        st, resp = self._mcp(
            "tok-author",
            CHANNEL_LIST,
            {"channel": "handoff", "query": "BTY-HQ-S23", "limit": 10},
        )
        self.assertEqual(st, 200)
        self.assertFalse(resp["result"].get("isError", False))
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(data["matched_total"], 1)
        self.assertEqual(data["posts"][0]["post_id"], target["post_id"])

        st2, resp2 = self._mcp(
            "tok-author",
            CHANNEL_LIST,
            {"channel": "handoff", "author_id": "hq-owner", "limit": 10},
        )
        self.assertEqual(st2, 200)
        data2 = json.loads(resp2["result"]["content"][0]["text"])
        self.assertEqual(data2["matched_total"], 1)
        self.assertEqual(data2["posts"][0]["author_id"], "hq-owner")

    def test_peer_review_auto_completes_tool_and_keeps_barrier_in_review(self) -> None:
        self.bb.curate_digest(
            editor_id="hq-owner",
            add_bounties=[
                {"id": "bty-auto-tool", "title": "可复用工具自动结案", "role": "formalizer"},
                {"id": "bty-keep-barrier", "title": "障碍报告不误标攻克", "role": "refuter"},
                {"id": "bty-keep-partial", "title": "部分结果不误标攻克", "role": "explorer"},
            ],
        )

        # 1) reusable_tool 经非 HQ 同伴审稿通过 -> 自动 completed
        c1 = self.bb.claim_bounty("bty-auto-tool", "author-s", "formalizer", ttl_minutes=20)
        self.bb.post_card(
            entry_id="auto-tool-card",
            category="tools",
            author_id="author-s",
            bounty_id="bty-auto-tool",
            expected_generation=c1["bounty"]["claim_generation"],
            delivery_kind="reusable_tool",
            goal="Tool delivery",
            findings="Runs cleanly",
            barriers="None",
            evidence=["exact:1"],
        )
        with patch.dict(os.environ, {"PM1227_KB_AUTO_PUSH": "0"}):
            st1, r1 = self._mcp(
                "tok-rev",
                "pm1227_blackboard_review",
                {
                    "entry_id": "auto-tool-card",
                    "decision": "accepted",
                    "note": "工具复跑全部通过",
                    "model_id": "claude-opus-5.5",
                    "verification_method": "reproduction",
                    "evidence_summary": "Verified tool output",
                },
            )
        self.assertEqual(st1, 200)
        d1 = json.loads(r1["result"]["content"][0]["text"])
        self.assertEqual(d1["bounty_updated"]["status"], "completed")
        self.assertEqual(d1["bounty_updated"]["delivered_entry_id"], "auto-tool-card")
        self.assertIsNone(d1["bounty_updated"]["lease_expires_at"])

        # 2) barrier_report -> 保持 in_review，标记 barrier_or_partial
        c2 = self.bb.claim_bounty("bty-keep-barrier", "author-s", "refuter", ttl_minutes=20)
        self.bb.post_card(
            entry_id="keep-barrier-card",
            category="barriers",
            author_id="author-s",
            bounty_id="bty-keep-barrier",
            expected_generation=c2["bounty"]["claim_generation"],
            delivery_kind="barrier_report",
            goal="Barrier report",
            findings="Parity obstruction identified",
            barriers="Open",
            evidence=["exact:2"],
        )
        with patch.dict(os.environ, {"PM1227_KB_AUTO_PUSH": "0"}):
            st2, r2 = self._mcp(
                "tok-rev",
                "pm1227_blackboard_review",
                {
                    "entry_id": "keep-barrier-card",
                    "decision": "accepted",
                    "note": "障碍推导成立，不结原单",
                    "model_id": "claude-opus-5.5",
                    "verification_method": "analytic_check",
                    "evidence_summary": "Verified barrier",
                },
            )
        self.assertEqual(st2, 200)
        d2 = json.loads(r2["result"]["content"][0]["text"])
        self.assertEqual(d2["bounty_updated"]["status"], "in_review")
        self.assertEqual(d2["bounty_updated"]["in_review_reason"], "barrier_or_partial")
        self.assertTrue(d2["bounty_updated"]["awaiting_hq_acceptance"])

        # 3) partial formal_certificate -> 备注含“部分结果/未证”绝不自动 completed
        c3 = self.bb.claim_bounty("bty-keep-partial", "author-s", "explorer", ttl_minutes=20)
        self.bb.post_card(
            entry_id="keep-partial-card",
            category="lemmas",
            author_id="author-s",
            bounty_id="bty-keep-partial",
            expected_generation=c3["bounty"]["claim_generation"],
            delivery_kind="formal_certificate",
            goal="Partial step",
            findings="Only base case",
            barriers="Main case open",
            evidence=["exact:3"],
        )
        with patch.dict(os.environ, {"PM1227_KB_AUTO_PUSH": "0"}):
            st3, r3 = self._mcp(
                "tok-rev",
                "pm1227_blackboard_review",
                {
                    "entry_id": "keep-partial-card",
                    "decision": "accepted",
                    "note": "部分结果已核，悬赏仍开放",
                    "model_id": "claude-opus-5.5",
                    "verification_method": "analytic_check",
                    "evidence_summary": "Verified base case",
                },
            )
        self.assertEqual(st3, 200)
        d3 = json.loads(r3["result"]["content"][0]["text"])
        self.assertEqual(d3["bounty_updated"]["status"], "in_review")
        self.assertEqual(d3["bounty_updated"]["in_review_reason"], "barrier_or_partial")


if __name__ == "__main__":
    unittest.main()
