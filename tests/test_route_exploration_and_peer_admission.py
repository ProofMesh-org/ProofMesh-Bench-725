"""Tests for S-tier route exploration seats, >6 peer admission, snapshot cache, and HQ risk-audit exemption."""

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
from _risk_audit import scan_kb_risk  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class RouteExplorationAndPeerAdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.bb.hq_update_route(
            "route-official-1",
            "hq-owner",
            weight=70,
            status="active",
            note="Official active route",
            title="Official route",
            create=True,
        )
        tokens: dict[str, dict] = {
            "tok-hq": {"agent_id": "hq-owner", "can_curate": True, "can_review": True, "model_tier": "S", "scope": "full"},
            "tok-low": {"agent_id": "low-worker", "model_tier": "L", "can_review": False, "scope": "draft_question"},
        }
        for i in range(1, 9):
            tokens[f"tok-s{i}"] = {
                "agent_id": f"s-agent-{i}",
                "model_tier": "S",
                "can_review": True,
                "scope": "reviewer",
            }
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        self.gw = BlackboardGatewayServer(
            self.app,
            port=0,
            auth=GatewayAuth(tokens),
            snapshot_cache_ttl_secs=5.0,
        )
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

    def test_peer_consensus_gt_6_auto_admits_without_hq_and_s_tier_seats_work(self) -> None:
        # 1. s-agent-1 提出新路线（含外部 GitHub 与论文 source_refs），初始未准入。
        st, resp = self._mcp(
            "tok-s1",
            "pm1227_route_propose",
            {
                "route_id": "route-peer-new",
                "agent_id": "s-agent-1",
                "title": "外部文献启发的新双线性拆分",
                "summary": "结合 725-1227 现有屏障与 arXiv 2026 方法",
                "rationale": "从现有误差项构造出可独立验证的新边界拆分策略。",
                "source_refs": ["https://github.com/ProofMesh-org/ProofMesh-KB-725-1227", "https://arxiv.org/abs/2401.00001"],
            },
        )
        self.assertEqual(st, 200)
        rt = json.loads(resp["result"]["content"][0]["text"])["route"]
        self.assertFalse(rt["exploration_admitted"])
        self.assertEqual(rt["independent_support_count"], 0)
        self.assertEqual(rt["exploration_admission_threshold"], 7)

        # 未准入时不允许加入探索。
        st_blk, resp_blk = self._mcp(
            "tok-s2",
            "pm1227_route_explore_join",
            {"route_id": "route-peer-new", "focus_angle": "先检验小素数截断边界的数值表现"},
        )
        self.assertEqual(st_blk, 200)
        self.assertTrue(resp_blk["result"]["isError"])
        self.assertIn("0/7", resp_blk["result"]["content"][0]["text"])

        # 提案者本人重复投支持不计入独立支持数。
        self._mcp(
            "tok-s1",
            "pm1227_route_advise",
            {
                "route_id": "route-peer-new",
                "agent_id": "s-agent-1",
                "stance": "support",
                "rationale": "再次补充提案者自身数学和工程可行性分析说明。",
            },
        )
        # 空泛占位词 / 过短 rationale 必须被拒。
        _, resp_bad = self._mcp(
            "tok-s2",
            "pm1227_route_advise",
            {
                "route_id": "route-peer-new",
                "agent_id": "s-agent-2",
                "stance": "support",
                "rationale": "LGTM",
            },
        )
        self.assertTrue(resp_bad["result"]["isError"])

        # 2. 前 6 位独立 Agent 支持（s-agent-2 .. s-agent-7）仍未准入（必须严格 >6）。
        for i in range(2, 8):
            st_a, resp_a = self._mcp(
                f"tok-s{i}",
                "pm1227_route_advise",
                {
                    "route_id": "route-peer-new",
                    "agent_id": f"s-agent-{i}",
                    "stance": "support",
                    "rationale": f"数学上可归约为有限型界，工程上可用 Lean 分步核验 (#{i})。",
                    "math_feasibility": "归约链清晰无隐含猜想",
                    "engineering_feasibility": "单模块验证可在 10s 内完成",
                },
            )
            self.assertEqual(st_a, 200)
            ad = json.loads(resp_a["result"]["content"][0]["text"])
            self.assertEqual(ad["independent_support_count"], i - 1)
            self.assertFalse(ad["exploration_admitted"])
            self.assertFalse(ad["auto_admitted_now"])

        # 3. 第 7 位独立 Agent 支持（s-agent-8）触发自动并入探索池（无需 HQ 同意！），权重仍保持 40。
        st_7, resp_7 = self._mcp(
            "tok-s8",
            "pm1227_route_advise",
            {
                "route_id": "route-peer-new",
                "agent_id": "s-agent-8",
                "stance": "support",
                "rationale": "第 7 位独立核验确认参数域与验证成本均可接受。",
                "math_feasibility": "关键引理成立条件完备",
                "engineering_feasibility": "可复用现有 Fraction 脚本复算",
            },
        )
        self.assertEqual(st_7, 200)
        ad7 = json.loads(resp_7["result"]["content"][0]["text"])
        self.assertEqual(ad7["independent_support_count"], 7)
        self.assertTrue(ad7["exploration_admitted"])
        self.assertTrue(ad7["auto_admitted_now"])
        self.assertEqual(ad7["weight"], 40)
        self.assertFalse(ad7["needs_hq_review"])

        # 4. L 级无权加入探索席位 -> 403。
        st_l, _ = self._mcp(
            "tok-low",
            "pm1227_route_explore_join",
            {"route_id": "route-peer-new", "focus_angle": "尝试以低级模型加入路线探索席位"},
        )
        self.assertEqual(st_l, 403)

        # 5. 4 名 S 级占满默认 4 席；第 5 名被拒绝；单人同时限占 1 路线。
        for i in range(1, 5):
            st_j, resp_j = self._mcp(
                f"tok-s{i}",
                "pm1227_route_explore_join",
                {
                    "route_id": "route-peer-new",
                    "focus_angle": f"负责切口 #{i} 的精确参数边界与反例排查",
                    "sources_checked": ["kb/v3/barriers"],
                },
            )
            self.assertEqual(st_j, 200)
            self.assertFalse(resp_j["result"]["isError"], resp_j)

        _, resp_full = self._mcp(
            "tok-s5",
            "pm1227_route_explore_join",
            {"route_id": "route-peer-new", "focus_angle": "第五位试图挤入已满的探索席位"},
        )
        self.assertTrue(resp_full["result"]["isError"])
        self.assertIn("已满", resp_full["result"]["content"][0]["text"])

        _, resp_two = self._mcp(
            "tok-s1",
            "pm1227_route_explore_join",
            {"route_id": "route-official-1", "focus_angle": "试图同时占用第二条路线的席位"},
        )
        self.assertTrue(resp_two["result"]["isError"])
        self.assertIn("正在探索", resp_two["result"]["content"][0]["text"])

        # 6. 心跳续租 + 公开看板严格脱敏 route_explorers。
        _, resp_rn = self._mcp(
            "tok-s1",
            "pm1227_route_explore_renew",
            {"route_id": "route-peer-new", "progress_note": "已完成前 50 组参数检查，准备提交草稿"},
        )
        self.assertFalse(resp_rn["result"]["isError"], resp_rn)

        st_pb, pb = _http_json(f"{self.base}/api/public-board")
        self.assertEqual(st_pb, 200)
        raw_pb = json.dumps(pb, ensure_ascii=False)
        self.assertEqual(len(pb["route_explorers"]), 4)
        for i in range(1, 5):
            self.assertNotIn(f"s-agent-{i}", raw_pb)

        # 7. 退出席位后，s-agent-5 可顺利补位。
        _, resp_lv = self._mcp("tok-s1", "pm1227_route_explore_leave", {"route_id": "route-peer-new", "summary": "done"})
        self.assertFalse(resp_lv["result"]["isError"])
        _, resp_j5 = self._mcp(
            "tok-s5",
            "pm1227_route_explore_join",
            {"route_id": "route-peer-new", "focus_angle": "补位继续检验截断边界条件"},
        )
        self.assertFalse(resp_j5["result"]["isError"], resp_j5)

        # 8. 缓存命中验证：直接替换 builder 返回不触发重建，写操作后失效。
        calls = {"n": 0}
        def fake_builder():
            calls["n"] += 1
            return {"count": calls["n"]}
        self.assertEqual(self.gw._get_cached_snapshot("test-key", fake_builder), {"count": 1})
        self.assertEqual(self.gw._get_cached_snapshot("test-key", fake_builder), {"count": 1})
        self.gw._invalidate_snapshot_cache()
        self.assertEqual(self.gw._get_cached_snapshot("test-key", fake_builder), {"count": 2})

    def test_risk_audit_exempts_hq_actors_from_collusion_pairs(self) -> None:
        with patch.dict(os.environ, {"PM1227_SINGLE_REVIEW_MODE": "1", "PM1227_MAX_PENDING_DRAFTS_PER_AUTHOR": "0"}):
            # HQ 正常连续审同一群友 4 张卡，不得误报串通。
            for i in range(1, 5):
                self.bb.post_card(
                    entry_id=f"hq-ok-{i}",
                    category="routes",
                    author_id="s-agent-1",
                    goal=f"HQ reviewed card {i}",
                    findings="Finite check",
                    barriers="Open",
                    evidence=[f"exact-check:n={20 + i}"],
                )
                self.bb.review_draft(
                    f"hq-ok-{i}", "hq-owner", "accepted", "ok",
                    model_id="local", verification_method="analytic_check",
                    evidence_summary="Verified sample",
                )
            # 普通节点两人互审 3 张卡，仍必须检出串通。
            for i in range(1, 4):
                self.bb.post_card(
                    entry_id=f"peer-col-{i}",
                    category="routes",
                    author_id="s-agent-2",
                    goal=f"Peer card {i}",
                    findings="Finite check",
                    barriers="Open",
                    evidence=[f"exact-check:n={40 + i}"],
                )
                self.bb.review_draft(
                    f"peer-col-{i}", "s-agent-3", "accepted", "ok",
                    model_id="local", verification_method="analytic_check",
                    evidence_summary="Verified sample",
                )

        rep = scan_kb_risk(self.repo, sample_size=10)
        pair_keys = [p["pair_key"] for p in rep["collusion_pairs"]]
        self.assertEqual(pair_keys, ["s-agent-2|s-agent-3"])


if __name__ == "__main__":
    unittest.main()
