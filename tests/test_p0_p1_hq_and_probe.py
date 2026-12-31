"""Regression tests for P0/P1 audit fixes, HQ intervention APIs, and monitoring probes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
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
from _gateway_sync import GitSyncWorker, _sanitize_error  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class P0P1HQAndProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.token_file = self.root / "tokens.json"
        self.auth = GatewayAuth(
            {
                "tok-hq": {
                    "agent_id": "hq-editor",
                    "model_id": "claude-opus-4-6",
                    "model_family": "anthropic",
                    "model_tier": "S",
                    "can_curate": True,
                    "can_review": True,
                    "scope": "full",
                },
                "tok-rev-a": {
                    "agent_id": "rev-openai",
                    "model_id": "gpt-5",
                    "model_family": "openai",
                    "model_tier": "S",
                    "can_review": True,
                    "scope": "reviewer",
                },
            },
            token_file=self.token_file,
        )
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        self.gw = BlackboardGatewayServer(
            self.app,
            port=0,
            auth=self.auth,
            registration_passkey="join-pass",
            public_base_url="https://bb.probe.test",
        )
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

    def test_get_draft_full_content_and_derived_from_and_placeholder_norm(self) -> None:
        with patch.dict(os.environ, {"PM1227_TRUST_DECLARED_MODEL_TIER": "true"}):
            st, reg = _http_json(
                f"{self.base}/register",
                method="POST",
                body={"agent_id": "alice", "passkey": "join-pass", "model_id": "claude-opus-4-6"},
            )
        self.assertEqual(st, 201)
        self.assertEqual(reg["model_tier"], "S")
        tok_alice = reg["token"]

        # 标点/别名占位词必须被拦截。
        for bad in (["none."], ["TBD:"], ["待补充"], ["placeholder"]):
            with self.subTest(bad=bad):
                st_b, resp_b = self._mcp(
                    tok_alice,
                    "pm1227_blackboard_post",
                    {
                        "entry_id": "bad-ev",
                        "category": "routes",
                        "goal": "Check",
                        "findings": "Nothing",
                        "barriers": "None",
                        "evidence": bad,
                    },
                )
                self.assertEqual(st_b, 200)
                self.assertTrue(resp_b["result"]["isError"])

        # 合法投稿包含 derived_from 和 supersedes 必须完整持久化。
        st_p, resp_p = self._mcp(
            tok_alice,
            "pm1227_blackboard_post",
            {
                "entry_id": "full-draft-01",
                "category": "routes",
                "goal": "Detailed goal for reviewer",
                "findings": "Exact derivation step 1..3",
                "barriers": "Needs tighter minor-arc bound",
                "evidence": ["exact-check:n=42"],
                "derived_from": ["upstream-card-1"],
                "supersedes": ["old-card-0"],
                "target_statement": "∀ n : Nat, n = n",
            },
        )
        self.assertEqual(st_p, 200)
        self.assertFalse(resp_p["result"]["isError"], resp_p)

        # 远程审稿人可读取草稿全文；缺失或路径穿越必须报错。
        st_g, resp_g = self._mcp("tok-rev-a", "pm1227_blackboard_get_draft", {"entry_id": "full-draft-01"})
        self.assertEqual(st_g, 200)
        self.assertFalse(resp_g["result"]["isError"], resp_g)
        data = json.loads(resp_g["result"]["content"][0]["text"])
        self.assertTrue(data["local_draft_only"])
        self.assertEqual(data["draft"]["findings"], "Exact derivation step 1..3")
        self.assertEqual(data["draft"]["derived_from"], ["upstream-card-1"])
        self.assertEqual(data["draft"]["supersedes"], ["old-card-0"])
        self.assertEqual(data["draft"]["target_statement"], "∀ n : Nat, n = n")

        _, resp_miss = self._mcp("tok-rev-a", "pm1227_blackboard_get_draft", {"entry_id": "does-not-exist"})
        self.assertTrue(resp_miss["result"]["isError"])
        _, resp_trav = self._mcp("tok-rev-a", "pm1227_blackboard_get_draft", {"entry_id": "../secret"})
        self.assertTrue(resp_trav["result"]["isError"])

    def test_mcp_notification_returns_empty_204(self) -> None:
        req = urllib.request.Request(
            f"{self.base}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8"),
            headers={"Authorization": "Bearer tok-hq", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read()
            self.assertEqual(resp.status, 204)
            self.assertEqual(body, b"")
            self.assertIsNone(resp.headers.get("Content-Type"))

    def test_empty_token_file_still_enforces_auth(self) -> None:
        empty_file = self.root / "empty_tokens.json"
        empty_file.write_text("{}", encoding="utf-8")
        auth = GatewayAuth.from_json_file(empty_file)
        self.assertTrue(auth.enabled)
        gw = BlackboardGatewayServer(self.app, port=0, auth=auth)
        gw.start_background()
        self.addCleanup(gw.shutdown)
        base = "http://%s:%s" % gw.server_address
        st, _ = _http_json(
            f"{base}/mcp",
            method="POST",
            body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        self.assertEqual(st, 401)

    def test_verified_unconditional_cannot_depend_on_reviewed_card(self) -> None:
        self.bb.post_card(
            entry_id="parent-reviewed",
            category="routes",
            author_id="alice",
            goal="Parent route",
            findings="Reviewed only",
            barriers="Not formalized",
            evidence=["note:1"],
        )
        self.bb.review_draft(
            "parent-reviewed", "bob", "accepted", "Ok as reviewed",
            model_id="claude-opus", verification_method="analytic_check", evidence_summary="Checked note",
        )
        self.bb.post_card(
            entry_id="child-lean",
            category="lemmas",
            author_id="alice",
            goal="Child lemma",
            findings="Claims unconditional verified",
            barriers="None",
            evidence=["lean:1"],
            depends_on=["parent-reviewed"],
            target_statement="True",
        )
        with patch.object(
            BlackboardStore,
            "_run_lean_verify",
            staticmethod(lambda s, d, lean_command=None, expected_type=None: {
                "status": "kernel_checked", "exit_code": 0, "declaration": d, "axioms": [],
                "stdout": f"'{d}' does not depend on any axioms", "stderr": "",
                "target_matched": True, "lean_version": "4.36.0",
            }),
        ):
            with self.assertRaisesRegex(ValueError, "无条件 verified"):
                self.bb.review_draft(
                    "child-lean", "bob", "accepted", "Try promote",
                    lean_source="theorem t : True := by trivial\n",
                    lean_declaration="t",
                    expected_type="True",
                    model_id="claude-opus",
                    verification_method="lean",
                    evidence_summary="Lean ok",
                )

    def test_hq_agents_list_revoke_and_monitor_probe(self) -> None:
        # 注册一个普通节点
        st, reg = _http_json(
            f"{self.base}/register",
            method="POST",
            body={"agent_id": "rogue-bot", "passkey": "join-pass", "model_id": "gpt-4o"},
        )
        self.assertEqual(st, 201)
        tok_rogue = reg["token"]

        # 非 HQ 禁止查看花名册和吊销
        self.assertEqual(
            _http_json(f"{self.base}/admin/agents", headers={"Authorization": f"Bearer {tok_rogue}"})[0], 403
        )
        self.assertEqual(
            _http_json(
                f"{self.base}/admin/revoke-agent", method="POST",
                headers={"Authorization": f"Bearer {tok_rogue}"}, body={"agent_id": "rev-openai"},
            )[0], 403
        )

        # HQ 查看花名册（绝不含 token）
        st_l, roster = _http_json(f"{self.base}/admin/agents", headers={"Authorization": "Bearer tok-hq"})
        self.assertEqual(st_l, 200)
        self.assertNotIn(tok_rogue, json.dumps(roster))
        self.assertIn("rogue-bot", [a["agent_id"] for a in roster["agents"]])
        self.assertEqual(roster["certified_reviewer_families"], ["anthropic", "openai"])

        # 禁止吊销 HQ 自己
        self.assertEqual(
            _http_json(
                f"{self.base}/admin/revoke-agent", method="POST",
                headers={"Authorization": "Bearer tok-hq"}, body={"agent_id": "hq-editor"},
            )[0], 403
        )

        # HQ 应急吊销 rogue-bot，立刻失效 (401)
        st_rv, rv = _http_json(
            f"{self.base}/admin/revoke-agent", method="POST",
            headers={"Authorization": "Bearer tok-hq"},
            body={"agent_id": "rogue-bot", "reason": "spam"},
        )
        self.assertEqual(st_rv, 200)
        self.assertTrue(rv["revoked"])
        self.assertEqual(self._mcp(tok_rogue, "pm1227_blackboard_overview")[0], 401)

        # /api/probe 与 /healthz 完整性 + 独立 CLI 探针脚本实测
        st_p, probe = _http_json(f"{self.base}/api/probe")
        self.assertEqual(st_p, 200)
        for key in ("status", "system", "subsystems", "network_and_gateway", "math_progress", "anomalies"):
            self.assertIn(key, probe)
        self.assertEqual(probe["subsystems"]["certified_reviewer_families"], ["anthropic", "openai"])

        st_h, hz = _http_json(f"{self.base}/healthz")
        self.assertEqual(st_h, 200)
        for key in ("probe_status", "atlas_enabled", "blackboard_enabled", "extensions_enabled",
                    "channel_plugin_loaded", "registration_enabled", "certified_reviewer_families"):
            self.assertIn(key, hz)

        # 独立 CLI 探针
        probe_script = REPO_ROOT / "scripts" / "monitor_probe.py"
        log_file = self.root / "probe.jsonl"
        proc = subprocess.run(
            [sys.executable, "-B", str(probe_script), "--base-url", self.base, "--once", "--check-join",
             "--log-file", str(log_file)],
            text=True, capture_output=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT={proc.stdout}\nSTDERR={proc.stderr}")
        self.assertIn("数学:", proc.stdout)
        self.assertIn("get_draft=True", proc.stdout)
        self.assertTrue(log_file.is_file())

    def test_git_sync_error_sanitization(self) -> None:
        raw = "fatal: unable to access 'https://ghp_supersecret@github.com/org/repo.git/': 403"
        cleaned = _sanitize_error(raw)
        self.assertNotIn("ghp_supersecret", cleaned)
        self.assertIn("https://***@github.com", cleaned)
        worker = GitSyncWorker(self.repo, writer_lock=threading.RLock())
        worker._set_result(error=raw, dirty=True)
        self.assertNotIn("ghp_supersecret", worker.status()["last_error"])


if __name__ == "__main__":
    unittest.main()
