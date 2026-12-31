"""Regression tests for beta2 feedback pool #005 fixes (F-020..F-023)."""

from __future__ import annotations

import json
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


class FeedbackPool005FixesTests(unittest.TestCase):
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
                    "agent_id": "hq-owner",
                    "can_curate": True,
                    "can_review": True,
                    "can_announce": True,
                    "model_tier": "S",
                    "scope": "full",
                },
                "tok-author": {"agent_id": "author-s", "can_review": False, "model_tier": "S", "scope": "draft_question"},
                "tok-rev1": {"agent_id": "rev-1", "can_review": True, "model_tier": "S", "scope": "reviewer"},
            },
            token_file=self.token_file,
        )
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        self.gw = BlackboardGatewayServer(self.app, port=0, auth=self.auth, registration_passkey="join-005")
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

    def test_f020_release_tool_description_matches_in_review_behavior(self) -> None:
        st, resp = _http_json(
            f"{self.base}/mcp",
            method="POST",
            headers={"Authorization": "Bearer tok-author"},
            body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        self.assertEqual(st, 200)
        tools = {t["name"]: t for t in resp["result"]["tools"]}
        desc = tools["pm1227_blackboard_release"]["description"]
        self.assertIn("open", desc)
        self.assertIn("in_review", desc)

    def test_f021_never_reviewed_and_revised_draft_inherit_last_reviewed_at(self) -> None:
        self.bb.post_card(
            entry_id="f021-fresh",
            category="lemmas",
            author_id="author-s",
            goal="Fresh draft",
            findings="Brand new",
            barriers="None",
            evidence=["exact:1"],
        )
        items = {d["entry_id"]: d for d in self.bb.list_drafts()["drafts"]}
        fresh = items["f021-fresh"]
        self.assertTrue(fresh["never_reviewed"])
        self.assertIsNone(fresh["last_reviewed_at"])
        self.assertIsNone(fresh["revised_since_last_review"])
        self.assertFalse(fresh["awaiting_author_revision"])

        self.bb.review_draft(
            "f021-fresh",
            "hq-owner",
            "needs_revision",
            "Fix bound",
            model_id="claude-opus-5.5",
            verification_method="analytic_check",
            evidence_summary="Missing constant",
        )
        items = {d["entry_id"]: d for d in self.bb.list_drafts()["drafts"]}
        bounced = items["f021-fresh"]
        self.assertFalse(bounced["never_reviewed"])
        self.assertFalse(bounced["revised_since_last_review"])
        self.assertTrue(bounced["awaiting_author_revision"])
        old_reviewed_at = bounced["last_reviewed_at"]
        self.assertIsNotNone(old_reviewed_at)

        self.bb.post_card(
            entry_id="f021-fresh-v2",
            category="lemmas",
            author_id="author-s",
            goal="Revised draft",
            findings="Added explicit constant",
            barriers="None",
            evidence=["exact:2"],
            revises="f021-fresh",
        )
        items = {d["entry_id"]: d for d in self.bb.list_drafts()["drafts"]}
        v2 = items["f021-fresh-v2"]
        self.assertFalse(v2["never_reviewed"])
        self.assertEqual(v2["last_reviewed_at"], old_reviewed_at)
        self.assertTrue(v2["revised_since_last_review"])
        self.assertFalse(v2["awaiting_author_revision"])
        self.assertEqual(v2["previous_review_count"], 1)
        self.assertEqual(v2["revises"], "f021-fresh")

    def test_f022_lean_verify_sanitizes_command_paths(self) -> None:
        fake_single = {
            "status": "kernel_checked",
            "exit_code": 0,
            "declaration": "t",
            "axioms": [],
            "lean_version": "Lean (version 4.36.0)",
            "sandboxed": True,
            "command": ["/home/secretuser/.elan/bin/lean", "--stdin"],
        }
        with patch("mcp_server.verify_lean_source", return_value=fake_single):
            st, resp = self._mcp(
                "tok-rev1",
                "pm1227_lean_verify",
                {"source": "theorem t : True := by trivial", "declaration": "t"},
            )
        self.assertEqual(st, 200)
        raw = resp["result"]["content"][0]["text"]
        data = json.loads(raw)
        self.assertNotIn("secretuser", raw)
        self.assertNotIn("/home/", raw)
        self.assertNotIn(".elan", raw)
        self.assertEqual(data["command"], ["lean", "--stdin"])

        fake_replay = {
            "verdict": "verified_irreplaceable",
            "declaration": "t",
            "original": {"status": "kernel_checked", "command": ["/home/secretuser/bin/lake", "--dir", "/home/secretuser/proj", "env", "lean", "--stdin"]},
            "removed": {"status": "failed", "command": ["C:\\Users\\secretuser\\lean.exe", "--stdin"]},
            "replacement": None,
        }
        with patch("mcp_server.three_way_replay", return_value=fake_replay):
            st2, resp2 = self._mcp(
                "tok-rev1",
                "pm1227_lean_verify",
                {"source": "theorem t : True := by trivial", "removed_source": "", "declaration": "t"},
            )
        self.assertEqual(st2, 200)
        raw2 = resp2["result"]["content"][0]["text"]
        data2 = json.loads(raw2)
        self.assertNotIn("secretuser", raw2)
        self.assertEqual(data2["original"]["command"], ["lake", "--dir", "<redacted>", "env", "lean", "--stdin"])
        self.assertEqual(data2["removed"]["command"], ["lean.exe", "--stdin"])

    def test_f023_revises_syncs_bounty_in_review_draft_ids(self) -> None:
        self.bb.curate_digest(
            editor_id="hq-owner",
            add_bounties=[{"id": "bty-f023", "title": "F023 test", "role": "explorer", "priority": "P1", "min_model_tier": "S"}],
        )
        claim = self.bb.claim_bounty("bty-f023", "author-s", "explorer", model_tier="S")
        generation = claim["bounty"]["claim_generation"]
        self.bb.post_card(
            entry_id="f023-v1",
            expected_generation=generation,
            category="lemmas",
            author_id="author-s",
            goal="Initial",
            findings="v1",
            barriers="None",
            evidence=["exact:1"],
            bounty_id="bty-f023",
        )
        rel = self.bb.release_bounty("bty-f023", "author-s", reason="delivered", expected_generation=generation)
        self.assertEqual(rel["bounty"]["status"], "in_review")
        self.assertEqual(rel["bounty"]["in_review_draft_ids"], ["f023-v1"])

        self.bb.post_card(
            entry_id="f023-v2",
            category="lemmas",
            author_id="author-s",
            goal="Revised",
            findings="v2",
            barriers="None",
            evidence=["exact:2"],
            bounty_id="bty-f023",
            revises="f023-v1",
        )
        ov = self.bb.overview(max_items=20)
        bty = next(b for b in ov["in_review_bounties"] if b["id"] == "bty-f023")
        self.assertEqual(bty["in_review_draft_ids"], ["f023-v2"])
        self.assertEqual(ov["bounty_pending_drafts"]["bty-f023"], ["f023-v2"])


if __name__ == "__main__":
    unittest.main()
