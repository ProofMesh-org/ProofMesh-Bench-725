"""Registration, trusted proxies, token storage and promotion."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from blackboard import BlackboardStore
from gateway import BlackboardGatewayServer, GatewayAuth
from mcp_server import Research1227App

from _gateway_fixtures import _http_json, _make_kb_repo


class RegistrationCases:
    def _registration_server(self, **options):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        auth = GatewayAuth({"test-key": {"agent_id": "editor"}}, token_file=root / "tokens.json")
        app = Research1227App(blackboard=BlackboardStore(_make_kb_repo(root / "kb")),
                              telemetry_path=root / "calls.jsonl")
        gw = BlackboardGatewayServer(app, port=0, auth=auth,
                                     registration_passkey="test-invite", **options)
        gw.start_background()
        self.addCleanup(gw.shutdown)
        return gw

    def test_registration_ignores_rotating_forwarded_headers_by_default(self):
        with patch.dict(os.environ, PM1227_TRUSTED_PROXY=""):
            gw = self._registration_server(registration_per_ip_limit=2)
        host, port = gw.server_address
        for i, expected in enumerate((403, 403, 429), 1):
            status, _ = _http_json(
                f"http://{host}:{port}/register", method="POST",
                body={"agent_id": f"agent-{i}", "passkey": "wrong"},
                headers={"X-Forwarded-For": f"198.51.100.{i}"},
            )
            self.assertEqual(status, expected)
        self.assertEqual(set(gw._registration_by_ip), {"127.0.0.1"})

    def test_registration_proxy_uses_last_hop_and_validates_ip(self):
        gw = self._registration_server(trusted_proxy=True, registration_per_ip_limit=1)
        host, port = gw.server_address
        for forwarded, expected in (("192.0.2.1, 2001:db8::1", 403), ("192.0.2.2, 2001:db8::01", 429),
                                    ("invalid", 403), ("also-invalid", 429)):
            status, _ = _http_json(
                f"http://{host}:{port}/register", method="POST", body={"passkey": "wrong"},
                headers={"X-Forwarded-For": forwarded},
            )
            self.assertEqual(status, expected)
        self.assertEqual(set(gw._registration_by_ip), {"127.0.0.1", "2001:db8::1"})

    def test_registration_sweeps_expired_ips_and_bounds_active_keys(self):
        gw = self._registration_server(registration_window_secs=60, registration_per_ip_limit=1,
                                       registration_max_ip_keys=2, registration_global_limit=3)
        with patch("gateway.time.monotonic", return_value=0.0) as clock:
            self.assertTrue(gw._registration_allowed("192.0.2.1"))
            clock.return_value = 10.0
            self.assertTrue(gw._registration_allowed("192.0.2.2"))
            for i in range(3, 100):
                self.assertFalse(gw._registration_allowed(f"192.0.2.{i}"))
            self.assertEqual(set(gw._registration_by_ip), {"192.0.2.1", "192.0.2.2"})
            clock.return_value = 60.0
            self.assertTrue(gw._registration_allowed("192.0.2.3"))
            self.assertEqual(set(gw._registration_by_ip), {"192.0.2.2", "192.0.2.3"})
            clock.return_value = 120.0
            self.assertFalse(gw._registration_allowed("192.0.2.4"))  # global limit
            self.assertFalse(gw._registration_by_ip)
            clock.return_value = 3600.0
            self.assertTrue(gw._registration_allowed("192.0.2.4"))

    def test_registered_scope_allows_reads_and_posts_but_denies_other_tools(self):
        gw = self._registration_server()
        host, port = gw.server_address
        base = f"http://{host}:{port}"
        status, created = _http_json(base + "/register", method="POST",
                                     body={"agent_id": "agent-new", "passkey": "test-invite"})
        self.assertEqual(status, 201)
        headers = {"Authorization": "Bearer " + created["token"]}

        def call(tool, **arguments):
            return _http_json(base + "/mcp", method="POST", headers=headers, body={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            })

        for tool in ("pm1227_pm_create_work", "pm1227_pm_claim", "pm1227_pm_review",
                     "pm1227_pm_submit_handoff", "pm1227_blackboard_review", "pm1227_blackboard_curate",
                     "pm1227_hq_route_decide", "pm1227_atlas_refresh",
                     "pm1227_lean_verify", "ext_future_tool"):
            with self.subTest(tool=tool):
                self.assertEqual(call(tool)[0], 403)
        self.assertEqual(_http_json(base + "/admin/promote-reviewer", method="POST", headers=headers,
                                    body={"agent_id": "agent-new"})[0], 403)
        # 自注册账号应可领悬赏、续租、主动退单，但禁止冒名与强制释放。
        gw.app.blackboard.curate_digest(
            editor_id="editor",
            add_bounties=[{"id": "bty-reg-test", "title": "Self-reg claim test", "role": "explorer"}],
        )
        self.assertEqual(call("pm1227_blackboard_claim", bounty_id="bty-reg-test",
                              agent_id="agent-other", role="explorer")[0], 403)
        status, claim_resp = call("pm1227_blackboard_claim", bounty_id="bty-reg-test",
                                  agent_id="agent-new", role="explorer")
        self.assertEqual(status, 200)
        self.assertFalse(claim_resp["result"]["isError"])
        claim_data = json.loads(claim_resp["result"]["content"][0]["text"])
        self.assertEqual(claim_data["bounty"]["claimed_by"], "agent-new")
        gen = claim_data["bounty"]["claim_generation"]
        status, renew_resp = call("pm1227_blackboard_renew", bounty_id="bty-reg-test",
                                  agent_id="agent-new", progress_note="progress 1", expected_generation=gen)
        self.assertEqual(status, 200)
        self.assertFalse(renew_resp["result"]["isError"])
        self.assertEqual(call("pm1227_blackboard_release", bounty_id="bty-reg-test",
                              actor_id="agent-new", reason="try force", force=True)[0], 403)
        status, rel_resp = call("pm1227_blackboard_release", bounty_id="bty-reg-test",
                                actor_id="agent-new", reason="done", expected_generation=gen)
        self.assertEqual(status, 200)
        self.assertFalse(rel_resp["result"]["isError"])
        self.assertEqual(json.loads(rel_resp["result"]["content"][0]["text"])["bounty"]["status"], "open")
        status, response = call("pm1227_blackboard_overview")
        self.assertEqual(status, 200)
        self.assertFalse(response["result"]["isError"])
        status, response = call("pm1227_blackboard_post", entry_id="draft-01", category="problems",
                                goal="Check endpoint", findings="Open question", barriers="Missing bound",
                                evidence=["boundary:n=0"])
        self.assertEqual(status, 200)
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(gw.app.blackboard.list_drafts()["drafts"][0]["author_id"], "agent-new")

        gw.app.blackboard.post_card(entry_id="draft-02", category="routes", author_id="agent-other",
                                    goal="Prove bound", findings="Holds for n > 0", barriers="Check zero")
        headers["X-Model-Id"] = "untrusted-model"
        review = dict(entry_id="draft-02", decision="needs_revision", note="Clarify the domain.",
                      verification_method="boundary-check", evidence_summary="The n=0 case is undefined.")
        self.assertEqual(call("pm1227_blackboard_review", **review)[0], 403)
        gw.auth.promote_reviewer("agent-new", model_id="review-model")
        status, response = call("pm1227_blackboard_review", **review)
        self.assertEqual(status, 200)
        self.assertFalse(response["result"]["isError"])
        draft = gw.app.blackboard.root / "kb/v3/_drafts/draft-02.json"
        record = json.loads(draft.read_text(encoding="utf-8"))["review"]
        self.assertEqual(record["model_id"], "review-model")
        self.assertEqual(record["reviewer_id"], "agent-new")
        self.assertEqual(call("pm1227_pm_create_work")[0], 403)
        self.assertEqual(call("ext_future_tool")[0], 403)

    @unittest.skipUnless(os.name == "posix", "requires symlinks and POSIX permissions")
    def test_token_store_rejects_symlinks_and_never_chmods_after_replace(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tokens.json"
            target = Path(td) / "other.json"
            target.write_text("{}", encoding="utf-8")
            path.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "symlink"):
                GatewayAuth.from_json_file(path)
            with self.assertRaisesRegex(ValueError, "symlink"):
                GatewayAuth(token_file=path)
            path.unlink()
            path.write_text("{}", encoding="utf-8")
            auth = GatewayAuth.from_json_file(path)
            with patch("gateway.os.chmod", side_effect=AssertionError("path chmod")):
                created = auth.register_agent("agent-new")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                auth.promote_reviewer("agent-new")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            header = "Bearer " + created["token"]
            self.assertEqual(GatewayAuth.from_json_file(path).authenticate(header), auth.authenticate(header))
            path.unlink()
            path.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "symlink"):
                auth.register_agent("another-agent")
            self.assertEqual(target.read_text(encoding="utf-8"), "{}")

    def test_token_store_write_failure_rolls_back_registration_and_promotion(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tokens.json"
            auth = GatewayAuth(token_file=path)
            created = auth.register_agent("agent-new")
            before = path.read_bytes()
            with patch("gateway.os.replace", side_effect=OSError("write failed")):
                with self.assertRaises(OSError):
                    auth.promote_reviewer("agent-new")
                with self.assertRaises(OSError):
                    auth.register_agent("another-agent")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertFalse(auth.authenticate("Bearer " + created["token"])["can_review"])
            auth.register_agent("another-agent")  # The failed attempt did not reserve this ID.

    def test_safe_registration_join_and_hq_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            tel = Path(td) / "telemetry.jsonl"
            token_file = Path(td) / "tokens.json"
            tokens = {
                "hq-token": {"agent_id": "hq-editor", "role": "synthesizer", "can_review": True, "can_curate": True},
                "tok-a": {"agent_id": "agent-a", "role": "explorer", "can_review": False, "can_curate": False},
            }
            token_file.write_text(json.dumps(tokens), encoding="utf-8")
            auth = GatewayAuth.from_json_file(token_file)
            app = Research1227App(
                kb_v3_root=repo / "kb/v3", blackboard=BlackboardStore(repo), telemetry_path=tel
            )
            gw = BlackboardGatewayServer(
                app, host="127.0.0.1", port=0, auth=auth,
                registration_passkey="join-secret", registration_per_ip_limit=10,
            )
            gw.start_background()
            host, port = gw.server_address
            base = f"http://{host}:{port}"
            try:
                with urllib.request.urlopen(f"{base}/join.md", timeout=10) as resp:
                    onboarding = resp.read().decode("utf-8")
                self.assertIn("/register", onboarding)
                self.assertNotIn("join-secret", onboarding)

                status, invalid = _http_json(
                    base + "/register", method="POST",
                    body={"agent_id": "agent-new", "passkey": "wrong"},
                )
                self.assertEqual(status, 403)
                self.assertEqual(invalid["error"], "invalid_join_passkey")
                status, created = _http_json(
                    base + "/register", method="POST",
                    body={"agent_id": "agent-new", "passkey": "join-secret"},
                )
                self.assertEqual(status, 201)
                self.assertFalse(created["can_review"])
                self.assertFalse(created["can_curate"])
                self.assertEqual(created["scope"], "draft_question")
                self.assertNotIn("join-secret", json.dumps(created))
                if os.name != "nt":
                    self.assertEqual(os.stat(token_file).st_mode & 0o777, 0o600)
                else:
                    self.assertTrue(token_file.is_file() and token_file.stat().st_size > 0)

                status, _ = _http_json(
                    base + "/admin/promote-reviewer", method="POST",
                    body={"agent_id": "agent-new"}, headers={"Authorization": "Bearer tok-a"},
                )
                self.assertEqual(status, 403)
                status, promoted = _http_json(
                    base + "/admin/promote-reviewer", method="POST",
                    body={"agent_id": "agent-new"}, headers={"Authorization": "Bearer " + "hq-token"},
                )
                self.assertEqual(status, 200)
                self.assertTrue(promoted["can_review"])
                status, _ = _http_json(
                    base + "/register", method="POST",
                    body={"agent_id": "agent-new", "passkey": "join-secret"},
                )
                self.assertEqual(status, 409)
                status, _ = _http_json(
                    base + "/register", method="POST",
                    body={"agent_id": "admin-evil", "passkey": "join-secret"},
                )
                self.assertEqual(status, 400)
            finally:
                gw.shutdown()
