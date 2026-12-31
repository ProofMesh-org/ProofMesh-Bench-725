"""Tests for single non-author review mode and security-risk sampling audit."""

from __future__ import annotations

import json
import os
import subprocess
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


class SingleReviewAndRiskAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.tokens = {
            "tok-hq": {"agent_id": "hq-editor", "can_curate": True, "can_review": True, "scope": "full"},
            "tok-alice": {"agent_id": "alice", "can_curate": False, "can_review": False, "scope": "draft_question"},
            "tok-bob": {"agent_id": "bob", "can_curate": False, "can_review": True, "scope": "reviewer"},
        }
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        self.gw = BlackboardGatewayServer(self.app, port=0, auth=GatewayAuth(self.tokens))
        self.gw.start_background()
        self.addCleanup(self.gw.shutdown)
        self.base = "http://%s:%s" % self.gw.server_address

    def _mcp(self, token: str, name: str, args: dict | None = None) -> tuple[int, dict]:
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

    def test_single_review_promotes_core_card_without_family_and_probe_clean(self) -> None:
        with patch.dict(os.environ, {"PM1227_SINGLE_REVIEW_MODE": "1"}):
            st_p, resp_p = self._mcp(
                "tok-alice",
                "pm1227_blackboard_post",
                {
                    "entry_id": "core-single-1",
                    "category": "routes",
                    "goal": "Core route check",
                    "findings": "Finite bound verified",
                    "barriers": "Asymptotics open",
                    "evidence": ["exact-check:n=30"],
                    "core_route": True,
                    "tags": ["core", "analytic"],
                },
            )
            self.assertEqual(st_p, 200)
            self.assertFalse(resp_p["result"]["isError"], resp_p)

            # 自审仍被严禁。
            _, resp_self = self._mcp(
                "tok-hq",
                "pm1227_blackboard_review",
                {
                    "entry_id": "core-single-1",
                    "decision": "accepted",
                    "note": "Check",
                    "model_id": "m",
                    "verification_method": "analytic_check",
                    "evidence_summary": "Checked n=30 witness",
                },
            )
            self.assertFalse(resp_self["result"]["isError"])

            # 使用另一张草稿测试作者自审拦截与 bob（无认证家族）单审直通晋级。
            self._mcp(
                "tok-bob",
                "pm1227_blackboard_post",
                {
                    "entry_id": "bob-self-card",
                    "category": "routes",
                    "goal": "Bob self test",
                    "findings": "Check self review block",
                    "barriers": "Open",
                    "evidence": ["exact-check:n=32"],
                },
            )
            _, r_self = self._mcp(
                "tok-bob",
                "pm1227_blackboard_review",
                {
                    "entry_id": "bob-self-card",
                    "decision": "accepted",
                    "note": "Self approve",
                    "model_id": "m",
                    "verification_method": "analytic_check",
                    "evidence_summary": "Should be blocked",
                },
            )
            self.assertTrue(r_self["result"]["isError"])

            st_pr, probe = _http_json(f"{self.base}/api/probe")
            self.assertEqual(st_pr, 200)
            self.assertEqual(probe["subsystems"]["review_mode"], "single")
            codes = [a["code"] for a in probe["anomalies"]]
            self.assertNotIn("insufficient_certified_families", codes)

    def test_single_review_uncertified_reviewer_promotes_directly(self) -> None:
        with patch.dict(os.environ, {"PM1227_SINGLE_REVIEW_MODE": "1"}):
            self.bb.post_card(
                entry_id="core-single-bob",
                category="routes",
                author_id="alice",
                goal="Core analytic card",
                findings="Exact check for n=40",
                barriers="General case open",
                evidence=["exact-check:n=40"],
                core_route=True,
                tags=["core", "analytic"],
            )
            st_r, resp_r = self._mcp(
                "tok-bob",
                "pm1227_blackboard_review",
                {
                    "entry_id": "core-single-bob",
                    "decision": "accepted",
                    "note": "Verified n=40",
                    "model_id": "unknown-local",
                    "verification_method": "analytic_check",
                    "evidence_summary": "Recomputed witness n=40 cleanly",
                },
            )
            self.assertEqual(st_r, 200)
            self.assertFalse(resp_r["result"]["isError"], resp_r)
            data = json.loads(resp_r["result"]["content"][0]["text"])
            self.assertEqual(data["trust_state"], "reviewed")
            self.assertEqual(data["verification_status"], "reviewed")

    def test_risk_audit_scoring_collusion_repro_endpoint_and_cli(self) -> None:
        # 构造 3 张同对 (alice, bob) 互审卡片，其中 1 张无 Lean unconditional 且被下游引用。
        with patch.dict(os.environ, {"PM1227_SINGLE_REVIEW_MODE": "1", "PM1227_MAX_PENDING_DRAFTS_PER_AUTHOR": "0"}):
            for i in range(1, 4):
                deps = ["risk-card-1"] if i >= 2 else []
                self.bb.post_card(
                    entry_id=f"risk-card-{i}",
                    category="lemmas",
                    author_id="alice",
                    goal=f"Claim {i}",
                    findings="No lean attached",
                    barriers="Needs audit",
                    evidence=["note"] if i == 1 else ["exact-check:n=100"],
                    depends_on=deps,
                )
                self.bb.review_draft(
                    f"risk-card-{i}", "bob", "accepted", "Ok",
                    model_id="local", verification_method="analytic_check",
                    evidence_summary="Recomputed finite sample",
                )

        r1 = scan_kb_risk(self.repo, sample_size=3, seed=42)
        r2 = scan_kb_risk(self.repo, sample_size=3, seed=42)
        self.assertEqual([x["entry_id"] for x in r1["sample"]], [x["entry_id"] for x in r2["sample"]])
        self.assertEqual(len(r1["collusion_pairs"]), 1)
        self.assertEqual(r1["collusion_pairs"][0]["author_id"], "alice")
        self.assertEqual(r1["collusion_pairs"][0]["reviewer_id"], "bob")
        self.assertEqual(r1["collusion_pairs"][0]["count"], 3)
        c1 = next(x for x in r1["sample"] if x["entry_id"] == "risk-card-1")
        self.assertEqual(c1["risk_tier"], "high")
        for flag in ("unconditional_without_lean", "collusion_pair_repeated", "high_fanout_unverified", "thin_evidence"):
            self.assertIn(flag, c1["risk_flags"])

        # 非 HQ 禁止访问 /admin/risk-audit，HQ 可访问。
        self.assertEqual(
            _http_json(f"{self.base}/admin/risk-audit", headers={"Authorization": "Bearer tok-bob"})[0], 403
        )
        st_a, remote_rep = _http_json(
            f"{self.base}/admin/risk-audit?sample_size=3&seed=42",
            headers={"Authorization": "Bearer tok-hq"},
        )
        self.assertEqual(st_a, 200)
        self.assertEqual(remote_rep["collusion_pairs"][0]["count"], 3)

        # CLI 离线模式 + 在线模式实测。
        script = REPO_ROOT / "scripts" / "risk_audit_sampler.py"
        md_off = self.root / "audit_off.md"
        proc_off = subprocess.run(
            [sys.executable, "-B", str(script), "--kb-repo", str(self.repo), "--once",
             "--sample-size", "3", "--seed", "42", "--out-md", str(md_off), "--fail-on-high"],
            text=True, capture_output=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc_off.returncode, 2)
        self.assertIn("疑似串通互审对", md_off.read_text(encoding="utf-8"))

        jsonl_on = self.root / "audit_on.jsonl"
        proc_on = subprocess.run(
            [sys.executable, "-B", str(script), "--base-url", self.base, "--hq-token", "tok-hq",
             "--once", "--sample-size", "3", "--seed", "42", "--out-json", str(jsonl_on)],
            text=True, capture_output=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc_on.returncode, 0, f"STDOUT={proc_on.stdout}\nSTDERR={proc_on.stderr}")
        self.assertTrue(jsonl_on.is_file())

    def test_undirected_alternating_collusion_null_args_schema_and_real_kb_zero_false_positive(self) -> None:
        # 1. 双向交替互审（alice->bob 2次 + bob->alice 1次 = 无向3次）必须被无向串通检测捕获。
        with patch.dict(os.environ, {"PM1227_SINGLE_REVIEW_MODE": "1", "PM1227_MAX_PENDING_DRAFTS_PER_AUTHOR": "0"}):
            for idx, (author, reviewer) in enumerate((("alice", "bob"), ("alice", "bob"), ("bob", "alice")), 1):
                self.bb.post_card(
                    entry_id=f"alt-coll-{idx}",
                    category="routes",
                    author_id=author,
                    goal=f"Alternating {idx}",
                    findings="Finite note",
                    barriers="Open",
                    evidence=[f"exact-check:n={50 + idx}"],
                )
                self.bb.review_draft(
                    f"alt-coll-{idx}", reviewer, "accepted", "Ok",
                    model_id="local", verification_method="analytic_check",
                    evidence_summary="Recomputed finite sample",
                )
        rep_alt = scan_kb_risk(self.repo, sample_size=5, seed=7)
        self.assertEqual(len(rep_alt["collusion_pairs"]), 1)
        self.assertEqual(rep_alt["collusion_pairs"][0]["agents"], ["alice", "bob"])
        self.assertEqual(rep_alt["collusion_pairs"][0]["count"], 3)

        # 2. POST /mcp 传 "arguments": null 必须正常返回 200（不再 400）。
        st_null, resp_null = _http_json(
            f"{self.base}/mcp",
            method="POST",
            headers={"Authorization": "Bearer tok-bob"},
            body={
                "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                "params": {"name": "pm1227_blackboard_overview", "arguments": None},
            },
        )
        self.assertEqual(st_null, 200)
        self.assertFalse(resp_null["result"]["isError"])

        # 3. pm1227_blackboard_post Schema 必须含完整 10 个 category 枚举。
        from _mcp_specs import TOOL_SPECS
        post_spec = next(t for t in TOOL_SPECS if t["name"] == "pm1227_blackboard_post")
        enum_vals = post_spec["inputSchema"]["properties"]["category"]["enum"]
        self.assertEqual(len(enum_vals), 10)
        self.assertIn("lemmas", enum_vals)
        self.assertIn("counterexamples", enum_vals)

        # 4. 对真实独立知识仓（若配置）运行 scan_kb_risk：基线零误报！
        real_kb = os.environ.get("PM1227_KB_REPO_DIR", "").strip()
        if real_kb and (Path(real_kb) / "kb" / "v3").is_dir():
            rep_real = scan_kb_risk(Path(real_kb), sample_size=10, seed=42)
            self.assertEqual(rep_real["tier_counts"]["high"], 0, rep_real)
            self.assertEqual(rep_real["collusion_pairs"], [], rep_real)


if __name__ == "__main__":
    unittest.main()
