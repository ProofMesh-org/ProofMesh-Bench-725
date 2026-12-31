"""Tests for 60-minute heartbeat, model-tiered lease caps and S-tier continuous renewal."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
TESTS_DIR = REPO_ROOT / "tests"
for _p in (str(BENCH_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _gateway_fixtures import _http_json, _make_kb_repo  # noqa: E402
from blackboard import BlackboardStore, _resolve_model_tier  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class ModelTieredLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        clock = patch("blackboard._now_utc", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def test_model_tier_resolution(self) -> None:
        self.assertEqual(_resolve_model_tier("claude-opus-4-6"), "S")
        self.assertEqual(_resolve_model_tier("gpt-5"), "S")
        self.assertEqual(_resolve_model_tier("o3-mini"), "S")
        self.assertEqual(_resolve_model_tier("gemini-2.5-pro"), "S")
        self.assertEqual(_resolve_model_tier("deepseek-r1"), "S")
        self.assertEqual(_resolve_model_tier("claude-sonnet-4"), "A")
        self.assertEqual(_resolve_model_tier("gpt-4o"), "A")
        self.assertEqual(_resolve_model_tier("codex-mini"), "A")
        self.assertEqual(_resolve_model_tier("small-local-7b"), "B")
        self.assertEqual(_resolve_model_tier(None), "B")
        self.assertEqual(_resolve_model_tier("small-local", "S"), "S")
        with self.assertRaises(ValueError):
            _resolve_model_tier(None, "Z")

    def test_hourly_heartbeat_and_s_a_b_ceilings(self) -> None:
        self.bb.curate_digest(editor_id="hq", add_bounties=[
            {"id": "b-task", "title": "B", "role": "explorer"},
            {"id": "a-task", "title": "A", "role": "explorer"},
            {"id": "s-task", "title": "S", "role": "explorer"},
        ])
        b_lease = self.bb.claim_bounty("b-task", "b-agent", "explorer", model_tier="B")["bounty"]
        a_lease = self.bb.claim_bounty("a-task", "a-agent", "explorer", model_tier="A")["bounty"]
        s_lease = self.bb.claim_bounty("s-task", "s-agent", "explorer", model_tier="S")["bounty"]

        self.assertEqual(b_lease["lease_ttl_minutes"], 60)
        self.assertEqual(a_lease["lease_ttl_minutes"], 60)
        self.assertEqual(s_lease["lease_ttl_minutes"], 60)
        self.assertFalse(b_lease["unlimited_renewal"])
        self.assertFalse(a_lease["unlimited_renewal"])
        self.assertTrue(s_lease["unlimited_renewal"])
        self.assertIsNone(s_lease["lease_max_until"])

        b_gen, a_gen, s_gen = (lease["claim_generation"] for lease in (b_lease, a_lease, s_lease))
        # B 级最多 120 分钟（2 小时），A 级最多 240 分钟（4 小时），S 级连续心跳超过 10 小时仍可续约。
        for minute in (45, 90, 119):
            self.clock.return_value = self.now + timedelta(minutes=minute)
            self.bb.renew_bounty("b-task", "b-agent", expected_generation=b_gen, progress_note=f"m={minute}")
            self.bb.renew_bounty("a-task", "a-agent", expected_generation=a_gen, progress_note=f"m={minute}")
            self.bb.renew_bounty("s-task", "s-agent", expected_generation=s_gen, progress_note=f"m={minute}")

        self.clock.return_value = self.now + timedelta(minutes=120)
        with self.assertRaises(RuntimeError):
            self.bb.renew_bounty("b-task", "b-agent", expected_generation=b_gen, progress_note="over B cap")

        for minute in (165, 210, 239):
            self.clock.return_value = self.now + timedelta(minutes=minute)
            self.bb.renew_bounty("a-task", "a-agent", expected_generation=a_gen, progress_note=f"m={minute}")
            self.bb.renew_bounty("s-task", "s-agent", expected_generation=s_gen, progress_note=f"m={minute}")

        self.clock.return_value = self.now + timedelta(minutes=240)
        with self.assertRaises(RuntimeError):
            self.bb.renew_bounty("a-task", "a-agent", expected_generation=a_gen, progress_note="over A cap")

        # S 级持续按 50 分钟心跳跑满 10+ 小时无阻断。
        for minute in range(290, 660, 50):
            self.clock.return_value = self.now + timedelta(minutes=minute)
            s_cur = self.bb.renew_bounty("s-task", "s-agent", expected_generation=s_gen, progress_note=f"m={minute}")["bounty"]
            self.assertTrue(s_cur["unlimited_renewal"])

        # S 级一旦停发心跳超过 60 分钟，仍必须立即自动回收。
        self.clock.return_value = self.now + timedelta(minutes=705)
        reaped = self.bb.curate_digest(editor_id="hq")["reaped_expired_ids"]
        self.assertIn("s-task", reaped)

    def test_register_trust_declared_flag_and_hq_tier_override(self) -> None:
        token_file = self.root / "tokens.json"
        auth = GatewayAuth({"hq": {"agent_id": "hq-editor", "can_curate": True}}, token_file=token_file)
        app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        gw = BlackboardGatewayServer(app, port=0, auth=auth, registration_passkey="open-pass")
        gw.start_background()
        self.addCleanup(gw.shutdown)
        base = "http://%s:%s" % gw.server_address

        # 默认不信任自报 S 级（防止冒充无限占坑）。
        with patch.dict(os.environ, {"PM1227_TRUST_DECLARED_MODEL_TIER": "0"}):
            st, r1 = _http_json(
                f"{base}/register", method="POST",
                body={"agent_id": "alice", "passkey": "open-pass", "model_id": "claude-opus-4-6"},
            )
        self.assertEqual(st, 201)
        self.assertEqual(r1["model_tier"], "B")

        # 开启信任声明开关后，注册 S 级模型可直接获得 S 档位。
        with patch.dict(os.environ, {"PM1227_TRUST_DECLARED_MODEL_TIER": "1"}):
            st2, r2 = _http_json(
                f"{base}/register", method="POST",
                body={"agent_id": "bob", "passkey": "open-pass", "model_id": "gpt-5"},
            )
        self.assertEqual(st2, 201)
        self.assertEqual(r2["model_tier"], "S")

        # HQ 可随时认证并升级 alice 到 S 级。
        st3, r3 = _http_json(
            f"{base}/admin/promote-reviewer", method="POST",
            headers={"Authorization": "Bearer hq"},
            body={"agent_id": "alice", "model_id": "claude-opus-4-6", "model_tier": "S"},
        )
        self.assertEqual(st3, 200)
        self.assertEqual(r3["model_tier"], "S")

    def test_self_registered_s_tier_bounty_claim_and_public_join_url(self) -> None:
        self.bb.curate_digest(editor_id="hq", add_bounties=[
            {"id": "s-self-reg", "title": "S self reg", "role": "explorer"},
        ])
        token_file = self.root / "tokens_public.json"
        auth = GatewayAuth({"hq": {"agent_id": "hq-editor", "can_curate": True}}, token_file=token_file)
        app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel_public.jsonl")
        with self.assertRaises(ValueError):
            BlackboardGatewayServer(app, port=0, auth=auth, public_base_url="javascript:alert(1)")
        with patch.dict(os.environ, {"PM1227_PUBLIC_BASE_URL": "https://bb.example.org/"}):
            gw = BlackboardGatewayServer(app, port=0, auth=auth, registration_passkey="secret-pass")
        gw.start_background()
        self.addCleanup(gw.shutdown)
        base = "http://%s:%s" % gw.server_address

        with urllib.request.urlopen(f"{base}/join.md", timeout=10) as resp:
            self.assertEqual(resp.headers.get("Content-Type"), "text/markdown; charset=utf-8")
            join_text = resp.read().decode("utf-8")
        self.assertIn("https://bb.example.org", join_text)
        self.assertIn("pm1227_blackboard_claim", join_text)
        self.assertIn("pm1227_route_advise", join_text)
        self.assertNotIn("127.0.0.1", join_text)
        self.assertNotIn("secret-pass", join_text)

        with patch.dict(os.environ, {"PM1227_TRUST_DECLARED_MODEL_TIER": "1"}):
            st, reg = _http_json(
                f"{base}/register", method="POST",
                body={"agent_id": "s-worker", "passkey": "secret-pass", "model_id": "claude-opus-4-6"},
            )
        self.assertEqual(st, 201)
        st_c, resp_c = _http_json(
            f"{base}/mcp", method="POST",
            headers={"Authorization": "Bearer " + reg["token"]},
            body={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": "pm1227_blackboard_claim",
                    "arguments": {"bounty_id": "s-self-reg", "agent_id": "s-worker", "role": "explorer"},
                },
            },
        )
        self.assertEqual(st_c, 200)
        self.assertFalse(resp_c["result"]["isError"])
        bounty = json.loads(resp_c["result"]["content"][0]["text"])["bounty"]
        self.assertEqual(bounty["model_tier"], "S")
        self.assertTrue(bounty["unlimited_renewal"])
        self.assertEqual(bounty["lease_ttl_minutes"], 60)


if __name__ == "__main__":
    unittest.main()
