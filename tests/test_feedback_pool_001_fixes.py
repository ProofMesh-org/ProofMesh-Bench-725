"""Regression tests for beta2 feedback pool #001 fixes (F-001..F-004 + lean_verify + get_card)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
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
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class FeedbackPool001FixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.bb.hq_update_route(
            "route-fb-1",
            "hq-owner",
            weight=60,
            status="active",
            note="Init",
            title="FB route",
            create=True,
        )
        self.auth = GatewayAuth(
            {
                "tok-hq": {"agent_id": "hq-owner", "can_curate": True, "can_review": True, "model_tier": "S", "scope": "full"},
                "tok-alice": {"agent_id": "alice-s", "can_review": False, "model_tier": "S", "scope": "draft_question"},
                "tok-rev1": {"agent_id": "rev-one", "can_review": True, "model_tier": "S", "scope": "reviewer"},
                "tok-rev2": {"agent_id": "rev-two", "can_review": True, "model_tier": "S", "scope": "reviewer"},
            }
        )
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        self.gw = BlackboardGatewayServer(self.app, port=0, auth=self.auth)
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

    @patch.dict(os.environ, {"PM1227_LEAN_ALLOWLIST": "rev-one,alice-s"})
    def test_reviewer_can_call_lean_verify_and_draft_question_denied(self) -> None:
        # 名单不能替代工具权限，draft_question 即使在名单中也应被 403 拦截。
        st_d, _ = self._mcp("tok-alice", "pm1227_lean_verify", {"source": "theorem t : True := by trivial", "declaration": "t"})
        self.assertEqual(st_d, 403)

        # 审稿权限和在线核验名单均符合时，允许调用。
        with patch("mcp_server.verify_lean_source", return_value={"status": "kernel_checked", "exit_code": 0, "axioms": []}):
            st_r, resp_r = self._mcp("tok-rev1", "pm1227_lean_verify", {"source": "theorem t : True := by trivial", "declaration": "t"})
        self.assertEqual(st_r, 200)
        self.assertFalse(resp_r["result"]["isError"], resp_r)

    def test_reviewer_without_explicit_lean_admission_cannot_start_verification(self) -> None:
        args = {"source": "theorem t : True := by trivial", "declaration": "t"}
        with patch("mcp_server.verify_lean_source") as verify:
            for allowed in ("", "*", "rev-one-other"):
                with self.subTest(allowed=allowed), patch.dict(os.environ, {"PM1227_LEAN_ALLOWLIST": allowed}):
                    status, response = self._mcp("tok-rev1", "pm1227_lean_verify", args)
                    self.assertEqual(status, 200)
                    self.assertTrue(response["result"]["isError"])
                    body = json.loads(response["result"]["content"][0]["text"])
                    self.assertEqual(body["reason"], "lean_verify_restricted")
                    self.assertFalse(body["retryable"])
            verify.assert_not_called()

    def test_needs_revision_quota_unblock_revises_and_withdraw(self) -> None:
        # alice 连交 3 份草稿并全部被退修（needs_revision）。
        for i in range(1, 4):
            st, resp = self._mcp(
                "tok-alice",
                "pm1227_blackboard_post",
                {
                    "entry_id": f"nr-draft-{i}",
                    "category": "routes",
                    "goal": f"Goal {i}",
                    "findings": f"Finding {i}",
                    "barriers": "Open",
                    "evidence": [f"exact:{i}"],
                },
            )
            self.assertEqual(st, 200)
            self.assertFalse(resp["result"]["isError"], resp)
            st_rev, resp_rev = self._mcp(
                "tok-rev1",
                "pm1227_blackboard_review",
                {
                    "entry_id": f"nr-draft-{i}",
                    "decision": "needs_revision",
                    "note": "Need details",
                    "model_id": "m",
                    "verification_method": "check",
                    "evidence_summary": "Missing endpoint check",
                },
            )
            self.assertEqual(st_rev, 200)
            self.assertFalse(resp_rev["result"]["isError"], resp_rev)

        # 退修稿不占用待审配额 -> 第 4 份可正常投稿，且带 revises 可原子替换旧稿。
        st_4, resp_4 = self._mcp(
            "tok-alice",
            "pm1227_blackboard_post",
            {
                "entry_id": "nr-draft-1-v2",
                "category": "routes",
                "goal": "Goal 1 v2",
                "findings": "Revised finding 1",
                "barriers": "Open",
                "evidence": ["exact:101"],
                "revises": "nr-draft-1",
            },
        )
        self.assertEqual(st_4, 200)
        self.assertFalse(resp_4["result"]["isError"], resp_4)
        d4 = json.loads(resp_4["result"]["content"][0]["text"])
        self.assertEqual(d4["replaced_draft_id"], "nr-draft-1")
        self.assertFalse((self.repo / "kb/v3/_drafts/nr-draft-1.json").exists())
        self.assertTrue((self.repo / "kb/v3/_drafts/nr-draft-1-v2.json").exists())

        # 他人冒名撤回 -> 403 / PermissionError；作者本人可撤回。
        st_bad, resp_bad = self._mcp("tok-rev1", "pm1227_blackboard_withdraw_draft", {"entry_id": "nr-draft-2"})
        self.assertEqual(st_bad, 200)
        self.assertTrue(resp_bad["result"]["isError"])

        st_wd, resp_wd = self._mcp("tok-alice", "pm1227_blackboard_withdraw_draft", {"entry_id": "nr-draft-2", "reason": "superseded"})
        self.assertEqual(st_wd, 200)
        self.assertFalse(resp_wd["result"]["isError"], resp_wd)
        self.assertFalse((self.repo / "kb/v3/_drafts/nr-draft-2.json").exists())

    def test_bounty_action_hq_only_get_card_review_lock_and_post_promotion_append(self) -> None:
        with patch.dict(os.environ, {"PM1227_SINGLE_REVIEW_MODE": "1", "PM1227_BOUNTY_ACTION_HQ_ONLY": "1"}):
            self.bb.curate_digest(editor_id="hq-owner", add_bounties=[{"id": "bty-hq-guard", "title": "Guard", "role": "explorer"}])
            self.bb.post_card(
                entry_id="guard-card-1",
                category="lemmas",
                author_id="alice-s",
                goal="Guard test",
                findings="Exact check",
                barriers="Open",
                evidence=["exact:42"],
                bounty_id="bty-hq-guard",
            )

            # 1. 普通持证审稿员登记 15 分钟审稿软锁；list_drafts 可见 under_review_by；第二人抢锁失败。
            st_lk, resp_lk = self._mcp("tok-rev1", "pm1227_blackboard_claim_review", {"entry_id": "guard-card-1", "ttl_minutes": 15})
            self.assertEqual(st_lk, 200)
            self.assertFalse(resp_lk["result"]["isError"], resp_lk)
            dl = self.bb.list_drafts()
            self.assertEqual(dl["drafts"][0]["under_review_by"], "rev-one")

            _, resp_lk2 = self._mcp("tok-rev2", "pm1227_blackboard_claim_review", {"entry_id": "guard-card-1"})
            self.assertTrue(resp_lk2["result"]["isError"])
            self.assertIn("rev-one", resp_lk2["result"]["content"][0]["text"])

            # 2. F-003: 普通持证审稿员带 bounty_action -> 403！
            st_ba, resp_ba = self._mcp(
                "tok-rev1",
                "pm1227_blackboard_review",
                {
                    "entry_id": "guard-card-1",
                    "decision": "accepted",
                    "note": "Checked",
                    "model_id": "m",
                    "verification_method": "check",
                    "evidence_summary": "Verified n=42",
                    "bounty_action": "complete",
                },
            )
            self.assertEqual(st_ba, 403)
            self.assertIn("bounty_action", resp_ba["error"]["message"])

            # 3. 省略 bounty_action 正常审稿晋级。
            st_ok, resp_ok = self._mcp(
                "tok-rev1",
                "pm1227_blackboard_review",
                {
                    "entry_id": "guard-card-1",
                    "decision": "accepted",
                    "note": "Checked",
                    "model_id": "m",
                    "verification_method": "check",
                    "evidence_summary": "Verified n=42",
                },
            )
            self.assertEqual(st_ok, 200)
            self.assertFalse(resp_ok["result"]["isError"], resp_ok)

            # 4. get_card 可直接读取已晋级正式卡全文。
            st_gc, resp_gc = self._mcp("tok-alice", "pm1227_blackboard_get_card", {"entry_id": "guard-card-1"})
            self.assertEqual(st_gc, 200)
            self.assertFalse(resp_gc["result"]["isError"], resp_gc)
            gc = json.loads(resp_gc["result"]["content"][0]["text"])
            self.assertEqual(gc["category"], "lemmas")
            self.assertEqual(gc["card"]["findings"], "Exact check")

            # 5. 晚到审稿人默认仍报 FileNotFoundError（兼容既有 soak 测试），带 allow_post_promotion_append=true 可追加复核。
            _, resp_miss = self._mcp(
                "tok-rev2",
                "pm1227_blackboard_review",
                {
                    "entry_id": "guard-card-1",
                    "decision": "accepted",
                    "note": "Late check",
                    "model_id": "m2",
                    "verification_method": "check",
                    "evidence_summary": "Independent recompute n=42",
                },
            )
            self.assertTrue(resp_miss["result"]["isError"])
            self.assertIn("allow_post_promotion_append", resp_miss["result"]["content"][0]["text"])

            _, resp_app = self._mcp(
                "tok-rev2",
                "pm1227_blackboard_review",
                {
                    "entry_id": "guard-card-1",
                    "decision": "accepted",
                    "note": "Late independent check",
                    "model_id": "m2",
                    "verification_method": "check",
                    "evidence_summary": "Independent recompute n=42",
                    "allow_post_promotion_append": True,
                },
            )
            self.assertFalse(resp_app["result"]["isError"], resp_app)
            app_data = json.loads(resp_app["result"]["content"][0]["text"])
            self.assertTrue(app_data["appended_post_promotion"])
            self.assertEqual(app_data["review_count"], 2)

            # 6. F-001: routes_overview 明确返回 max_seats_per_agent=1 与 my_active_route_id。
            self._mcp("tok-alice", "pm1227_route_explore_join", {"route_id": "route-fb-1", "focus_angle": "检验路线探索上限与状态回显"})
            st_ro, resp_ro = self._mcp("tok-alice", "pm1227_routes_overview", {})
            self.assertEqual(st_ro, 200)
            ro = json.loads(resp_ro["result"]["content"][0]["text"])
            self.assertEqual(ro["max_seats_per_agent"], 1)
            self.assertEqual(ro["my_active_route_id"], "route-fb-1")


if __name__ == "__main__":
    unittest.main()
