"""Tests for owner-only forced global announcements and risk-audit resolution."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
TESTS_DIR = REPO_ROOT / "tests"
for _p in (str(BENCH_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _gateway_fixtures import _http_json, _make_kb_repo  # noqa: E402
from _risk_audit import scan_kb_risk  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


def _http_with_headers(url: str, *, method: str = "GET", headers: dict | None = None, body: dict | None = None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}, dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw) if raw else {}, dict(exc.headers.items())


class AnnouncementsAndRiskResolveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.token_file = self.root / "tokens.json"
        self.auth = GatewayAuth(
            {
                "tok-owner": {
                    "agent_id": "hq-owner",
                    "can_curate": True,
                    "can_review": True,
                    "can_revoke": True,
                    "can_announce": True,
                    "scope": "full",
                },
                "tok-colead": {
                    "agent_id": "hq-colead-a",
                    "can_curate": True,
                    "can_review": True,
                    "can_revoke": True,
                    "scope": "full",
                },
                "tok-astra": {
                    "agent_id": "hq-astra-orchestrator",
                    "can_curate": True,
                    "can_review": True,
                    "can_revoke": False,
                    "scope": "full",
                },
                "tok-rev": {
                    "agent_id": "rev-bob",
                    "can_curate": False,
                    "can_review": True,
                    "scope": "reviewer",
                },
                "tok-alice": {
                    "agent_id": "alice-node",
                    "can_curate": False,
                    "can_review": False,
                    "scope": "draft_question",
                },
            },
            token_file=self.token_file,
        )
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        self.gw = BlackboardGatewayServer(
            self.app,
            port=0,
            auth=self.auth,
            registration_passkey="join-secret",
        )
        self.gw.start_background()
        self.addCleanup(self.gw.shutdown)
        self.base = "http://%s:%s" % self.gw.server_address

    def _mcp(self, token: str, name: str, args: dict | None = None):
        return _http_with_headers(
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

    def test_owner_only_announce_piggyback_ack_gate_and_public_isolation(self) -> None:
        # 1. 非 hq-owner（哪怕是 can_curate=True + can_revoke=True 的联席 HQ 或 Astra）均不得发公告。
        for tok in ("tok-alice", "tok-rev", "tok-astra", "tok-colead"):
            st, _ = _http_json(
                f"{self.base}/admin/announcements",
                method="POST",
                headers={"Authorization": f"Bearer {tok}"},
                body={"title": "越权公告", "body": "should fail"},
            )
            self.assertEqual(st, 403, f"token={tok} 不应允许发公告")
            st_m, resp_m, _ = self._mcp(tok, "pm1227_hq_announce", {"title": "越权", "body": "nope"})
            self.assertEqual(st_m, 403, f"token={tok} MCP 不应允许发公告")
            if tok in ("tok-astra", "tok-colead"):
                self.assertIn("can_announce", resp_m["error"]["message"])

        # 2. hq-owner 发布两条公告：一条内部紧急强签收、一条公开通告（包含敏感词测试脱敏）。
        st_priv, priv = _http_json(
            f"{self.base}/admin/announcements",
            method="POST",
            headers={"Authorization": "Bearer tok-owner"},
            body={
                "announcement_id": "ann-priv-01",
                "title": "内部紧急指令",
                "body": "SECRET_INTERNAL_ORDER 暂停路线 X 并检查 alice-node",
                "severity": "critical",
                "require_ack": True,
                "public": False,
            },
        )
        self.assertEqual(st_priv, 201)
        self.assertTrue(priv["ok"])

        st_pub, pub, _ = self._mcp(
            "tok-owner",
            "pm1227_hq_announce",
            {
                "action": "publish",
                "announcement_id": "ann-pub-01",
                "title": "公开进度通告",
                "body": "感谢 alice-node 参与测试，IP 34.92.33.24 已隐去",
                "severity": "info",
                "require_ack": False,
                "public": True,
            },
        )
        self.assertEqual(st_pub, 200)
        self.assertFalse(pub["result"]["isError"])

        # 3. 公开看板只展示 public=True 的脱敏通告，绝不泄露内部公告与真实 agent_id。
        st_pb, pub_board = _http_json(f"{self.base}/api/public-board")
        self.assertEqual(st_pb, 200)
        raw_pb = json.dumps(pub_board, ensure_ascii=False)
        self.assertEqual(len(pub_board["announcements"]), 1)
        self.assertEqual(pub_board["announcements"][0]["id"], "ann-pub-01")
        self.assertNotIn("SECRET_INTERNAL_ORDER", raw_pb)
        self.assertNotIn("alice-node", raw_pb)
        self.assertNotIn("34.92.33.24", raw_pb)

        # 4. 新注册节点立即在 201 回执里收到全部生效公告。
        st_reg, reg = _http_json(
            f"{self.base}/register",
            method="POST",
            body={"agent_id": "newcomer-1", "passkey": "join-secret", "model_id": "gpt-4o"},
        )
        self.assertEqual(st_reg, 201)
        self.assertEqual({a["id"] for a in reg["_global_announcements"]}, {"ann-priv-01", "ann-pub-01"})

        # 5. 普通节点调任意只读 MCP 工具都会被软强插公告，且 content[0].text 仍是合法 JSON。
        st_ro, ro_resp, ro_hdrs = self._mcp("tok-alice", "pm1227_blackboard_overview", {"max_items": 5})
        self.assertEqual(st_ro, 200)
        self.assertFalse(ro_resp["result"]["isError"])
        lower_hdrs = {k.lower(): v for k, v in ro_hdrs.items()}
        self.assertEqual(lower_hdrs.get("x-pm1227-unread-announcements"), "2")
        self.assertEqual(lower_hdrs.get("x-pm1227-pending-ack"), "1")
        parsed_ro = json.loads(ro_resp["result"]["content"][0]["text"])
        self.assertEqual({a["id"] for a in parsed_ro["_global_announcements"]}, {"ann-priv-01", "ann-pub-01"})
        self.assertTrue(len(ro_resp["result"]["content"]) >= 2)
        self.assertIn("GLOBAL ANNOUNCEMENT", ro_resp["result"]["content"][1]["text"])

        # 6. 未签收紧急公告时，写操作（post / review）被硬门禁拦截并返回完整公告。
        st_w, w_resp, _ = self._mcp(
            "tok-alice",
            "pm1227_blackboard_post",
            {
                "entry_id": "blocked-by-ann",
                "category": "routes",
                "goal": "Test",
                "findings": "Test findings",
                "barriers": "None",
                "evidence": ["exact:1"],
            },
        )
        self.assertEqual(st_w, 200)
        self.assertTrue(w_resp["result"]["isError"])
        w_data = json.loads(w_resp["result"]["content"][0]["text"])
        self.assertEqual(w_data["error"], "announcement_ack_required")
        self.assertEqual(w_data["_global_announcements"][0]["id"], "ann-priv-01")
        self.assertFalse((self.repo / "kb/v3/_drafts/blocked-by-ann.json").exists())

        # 7. 调用 pm1227_ack_announcement("all") 签收后，写操作立刻恢复正常。
        st_ack, ack_resp, _ = self._mcp("tok-alice", "pm1227_ack_announcement", {"announcement_id": "all", "note": "收到"})
        self.assertEqual(st_ack, 200)
        self.assertFalse(ack_resp["result"]["isError"])
        ack_data = json.loads(ack_resp["result"]["content"][0]["text"])
        self.assertEqual(set(ack_data["acked_ids"]), {"ann-priv-01", "ann-pub-01"})
        self.assertEqual(ack_data["remaining_pending_ack_ids"], [])

        st_w2, w2_resp, _ = self._mcp(
            "tok-alice",
            "pm1227_blackboard_post",
            {
                "entry_id": "allowed-after-ack",
                "category": "routes",
                "goal": "Test ok",
                "findings": "Test findings ok",
                "barriers": "None",
                "evidence": ["exact:1"],
            },
        )
        self.assertEqual(st_w2, 200)
        self.assertFalse(w2_resp["result"]["isError"], w2_resp)
        self.assertTrue((self.repo / "kb/v3/_drafts/allowed-after-ack.json").exists())

        # 8. HQ 查 GET /admin/announcements 可见覆盖率与待签收名单；停用公告后不再提示。
        st_list, list_data = _http_json(
            f"{self.base}/admin/announcements",
            headers={"Authorization": "Bearer tok-astra"},
        )
        self.assertEqual(st_list, 200)
        priv_row = next(a for a in list_data["announcements"] if a["id"] == "ann-priv-01")
        self.assertIn("alice-node", priv_row["acked_by"])
        self.assertIn("rev-bob", priv_row["pending_ack_agents"])

        st_off, off_data = _http_json(
            f"{self.base}/admin/announcements",
            method="POST",
            headers={"Authorization": "Bearer tok-owner"},
            body={"action": "deactivate", "announcement_id": "ann-priv-01"},
        )
        self.assertEqual(st_off, 200)
        self.assertFalse(off_data["announcement"]["active"])

        # 停用后 rev-bob 即使未签收也不会被拦截。
        st_list2, list_data2 = _http_json(
            f"{self.base}/admin/announcements",
            headers={"Authorization": "Bearer tok-owner"},
        )
        self.assertEqual(st_list2, 200)
        self.assertEqual([a["id"] for a in list_data2["announcements"]], ["ann-pub-01"])

    def test_risk_resolve_batch_probe_clear_and_auto_reopen(self) -> None:
        # 构造 3 张 (alice-node, rev-bob) 互审高危卡 + 1 组疑似串通对。
        with patch.dict(os.environ, {"PM1227_SINGLE_REVIEW_MODE": "1", "PM1227_MAX_PENDING_DRAFTS_PER_AUTHOR": "0"}):
            for i in range(1, 4):
                self.bb.post_card(
                    entry_id=f"rr-card-{i}",
                    category="lemmas",
                    author_id="alice-node",
                    goal=f"Risk card {i}",
                    findings="No lean yet",
                    barriers="Open",
                    evidence=["note"] if i == 1 else [f"exact-check:n={10 + i}"],
                    depends_on=["rr-card-1"] if i >= 2 else [],
                )
                self.bb.review_draft(
                    f"rr-card-{i}", "rev-bob", "accepted", "ok",
                    model_id="local", verification_method="analytic_check",
                    evidence_summary="Checked finite witness",
                )

        rep0 = scan_kb_risk(self.repo, sample_size=10)
        self.assertGreaterEqual(rep0["resolution_summary"]["high_risk_pending"], 1)
        self.assertEqual(rep0["resolution_summary"]["collusion_pending"], 1)
        high_ids = [x["entry_id"] for x in rep0["high_risk_items"]]
        pair_key = rep0["collusion_pairs"][0]["pair_key"]

        # 非 HQ 禁止结案。
        st_deny, _ = _http_json(
            f"{self.base}/admin/risk-resolve",
            method="POST",
            headers={"Authorization": "Bearer tok-rev"},
            body={"target_type": "collusion_pair", "target_id": pair_key, "status": "reviewed_ok", "note": "nope"},
        )
        self.assertEqual(st_deny, 403)

        # HQ 批量结案全部高风险卡与互审对。
        batch = [
            {"target_type": "card", "target_id": eid, "status": "reviewed_ok", "note": "人工复核无误"}
            for eid in high_ids
        ] + [
            {"target_type": "collusion_pair", "target_id": pair_key, "status": "false_positive", "note": "小规模正常交叉复核"}
        ]
        st_res, res, _ = self._mcp("tok-astra", "pm1227_hq_risk_resolve", {"items": batch})
        self.assertEqual(st_res, 200)
        self.assertFalse(res["result"]["isError"], res)
        rdata = json.loads(res["result"]["content"][0]["text"])
        self.assertEqual(rdata["resolution_summary"]["total_pending"], 0)
        self.assertEqual(rdata["resolution_summary"]["total_resolved"], len(batch))

        # 探针不再报风险告警。
        st_pr, probe = _http_json(f"{self.base}/api/probe")
        self.assertEqual(st_pr, 200)
        self.assertEqual(probe["risk_audit"]["pending_total"], 0)
        self.assertEqual(probe["risk_audit"]["resolved_total"], len(batch))
        codes = [a["code"] for a in probe["anomalies"]]
        self.assertNotIn("high_risk_cards_detected", codes)
        self.assertNotIn("collusion_pairs_detected", codes)

        # 同一对再新增第 4 次互审后，该互审对必须自动重开回到 pending！
        with patch.dict(os.environ, {"PM1227_SINGLE_REVIEW_MODE": "1", "PM1227_MAX_PENDING_DRAFTS_PER_AUTHOR": "0"}):
            self.bb.post_card(
                entry_id="rr-card-4",
                category="routes",
                author_id="alice-node",
                goal="Fourth pair check",
                findings="New pair review",
                barriers="Open",
                evidence=["exact-check:n=99"],
            )
            self.bb.review_draft(
                "rr-card-4", "rev-bob", "accepted", "ok",
                model_id="local", verification_method="analytic_check",
                evidence_summary="Checked fourth sample",
            )
        rep_after = scan_kb_risk(self.repo, sample_size=10)
        self.assertEqual(rep_after["resolution_summary"]["collusion_pending"], 1)
        self.assertEqual(
            rep_after["collusion_pairs"][0]["resolution"]["auto_reopened_reason"],
            "collusion_count_increased",
        )

        # 监工台 HTML 展示新文案且保留全部旧断言文案。
        with urllib.request.urlopen(f"{self.base}/monitor", timeout=10) as resp:
            html = resp.read().decode("utf-8")
        for expected in (
            "大黑板实时监工台",
            "风险 待处理",
            "已复核",
            "ann-banner",
            "reference_only",
            "token_header_missing_rate",
            "avg_duration_ms",
            "total_calls",
        ):
            self.assertIn(expected, html)


if __name__ == "__main__":
    unittest.main()
