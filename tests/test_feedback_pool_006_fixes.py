"""Regression tests for beta2 feedback pool #006 fixes (F-024..F-026)."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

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


class FeedbackPool006FixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.fake_atlas = MagicMock()
        self.fake_atlas.refresh.return_value = {"generation": 42, "total_docs": 10}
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
                "tok-s1": {
                    "agent_id": "worker-s1",
                    "can_review": True,
                    "model_tier": "S",
                    "scope": "reviewer",
                },
            },
            token_file=self.token_file,
        )
        self.app = Research1227App(
            blackboard=self.bb,
            atlas_client=self.fake_atlas,
            telemetry_path=self.root / "tel.jsonl",
        )
        self.gw = BlackboardGatewayServer(self.app, port=0, auth=self.auth, registration_passkey="join-006")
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

    def test_f024_active_claim_cap_text_only_renewal_guard_and_overview_stats(self) -> None:
        self.bb.curate_digest(
            editor_id="hq-owner",
            add_bounties=[
                {"id": "bty-f024-1", "title": "T1", "role": "explorer", "priority": "P1", "min_model_tier": "S"},
                {"id": "bty-f024-2", "title": "T2", "role": "explorer", "priority": "P1", "min_model_tier": "S"},
                {"id": "bty-f024-3", "title": "T3", "role": "explorer", "priority": "P1", "min_model_tier": "S"},
                {"id": "bty-f024-4", "title": "T4", "role": "explorer", "priority": "P1", "min_model_tier": "S"},
            ],
        )
        # 普通 S 级账号最多同时持有 3 个悬赏。
        generations = {}
        for i in (1, 2, 3):
            st, resp = self._mcp("tok-s1", "pm1227_blackboard_claim", {"bounty_id": f"bty-f024-{i}", "agent_id": "worker-s1", "role": "explorer"})
            self.assertEqual(st, 200)
            self.assertFalse(resp["result"]["isError"], resp)
            generations[i] = json.loads(resp["result"]["content"][0]["text"])["bounty"]["claim_generation"]

        st4, resp4 = self._mcp("tok-s1", "pm1227_blackboard_claim", {"bounty_id": "bty-f024-4", "agent_id": "worker-s1", "role": "explorer"})
        self.assertEqual(st4, 200)
        self.assertTrue(resp4["result"]["isError"])
        self.assertIn("上限 3", resp4["result"]["content"][0]["text"])

        # HQ 账号不受单账号并发持有上限限制。
        st_hq, resp_hq = self._mcp("tok-hq", "pm1227_blackboard_claim", {"bounty_id": "bty-f024-4", "agent_id": "hq-owner", "role": "explorer"})
        self.assertEqual(st_hq, 200)
        self.assertFalse(resp_hq["result"]["isError"], resp_hq)

        # 连续 3 次纯文字心跳：第 2 次警告，第 3 次暂停无限续约并降为短宽限。
        lease = {"bounty_id": "bty-f024-1", "agent_id": "worker-s1", "expected_generation": generations[1]}
        _, r1 = self._mcp("tok-s1", "pm1227_blackboard_renew", {**lease, "progress_note": "reading 1"})
        d1 = json.loads(r1["result"]["content"][0]["text"])
        self.assertEqual(d1["renewal_count"], 1)
        self.assertEqual(d1["text_only_renewals"], 1)
        self.assertFalse(d1["has_artifact_progress"])

        _, r2 = self._mcp("tok-s1", "pm1227_blackboard_renew", {**lease, "progress_note": "reading 2"})
        d2 = json.loads(r2["result"]["content"][0]["text"])
        self.assertEqual(d2["text_only_renewals"], 2)
        self.assertIn("warning", d2)

        _, r3 = self._mcp("tok-s1", "pm1227_blackboard_renew", {**lease, "progress_note": "reading 3"})
        d3 = json.loads(r3["result"]["content"][0]["text"])
        self.assertEqual(d3["text_only_renewals"], 3)
        self.assertTrue(d3["renewal_downgraded"])
        self.assertFalse(d3["bounty"]["unlimited_renewal"])

        # 附上 artifact_ref 后立即清零计数并恢复 S 级无限续约。
        _, r4 = self._mcp(
            "tok-s1",
            "pm1227_blackboard_renew",
            {**lease, "progress_note": "script ready", "artifact_ref": "script:s01.py"},
        )
        d4 = json.loads(r4["result"]["content"][0]["text"])
        self.assertEqual(d4["text_only_renewals"], 0)
        self.assertTrue(d4["has_artifact_progress"])
        self.assertTrue(d4["bounty"]["unlimited_renewal"])

        # overview 展示持有时长、续约次数、产出标志及各账号统计。
        _, ov_resp = self._mcp("tok-s1", "pm1227_blackboard_overview", {"max_items": 20})
        ov = json.loads(ov_resp["result"]["content"][0]["text"])
        b1 = next(b for b in ov["claimed_bounties"] if b["id"] == "bty-f024-1")
        self.assertIsInstance(b1["held_minutes"], int)
        self.assertEqual(b1["renewal_count"], 4)
        self.assertTrue(b1["has_artifact_progress"])
        self.assertEqual(ov["agent_bounty_stats"]["worker-s1"]["claimed_count"], 3)
        self.assertEqual(ov["agent_bounty_stats"]["hq-owner"]["claimed_count"], 1)

    def test_f025_hq_patch_card_metadata_refreshes_atlas(self) -> None:
        self.bb.post_card(
            entry_id="f025-card",
            category="counterexamples",
            author_id="worker-s1",
            goal="Explicit witness",
            findings="Found witness",
            barriers="Finite scope",
            evidence=["witness:1"],
            assumptions=["temp assumption"],
            conditionality="conditional",
        )
        self.bb.review_draft(
            "f025-card",
            "hq-owner",
            "accepted",
            "Promoted",
            model_id="claude-opus-5.5",
            verification_method="exact_check",
            evidence_summary="Checked witness",
        )
        self.fake_atlas.refresh.reset_mock()

        st, resp = self._mcp(
            "tok-hq",
            "pm1227_hq_patch_card_metadata",
            {
                "entry_id": "f025-card",
                "reason": "Remove redundant assumption",
                "conditionality": "unconditional",
                "assumptions": [],
            },
        )
        self.assertEqual(st, 200)
        self.assertFalse(resp["result"]["isError"], resp)
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(data["after"]["conditionality"], "unconditional")
        self.assertEqual(data["atlas_stats"]["generation"], 42)
        self.fake_atlas.refresh.assert_called_once()

    def test_f026_evidence_preserves_trailing_newline_and_sha256(self) -> None:
        script_text = "def check():\n    return 2 + 2 == 4\n"
        expected_sha = hashlib.sha256(script_text.encode("utf-8")).hexdigest()

        st_p, resp_p = self._mcp(
            "tok-s1",
            "pm1227_blackboard_post",
            {
                "entry_id": "f026-card",
                "category": "lemmas",
                "goal": "Preserve exact script bytes",
                "findings": "Verified script included verbatim",
                "barriers": "Test only",
                "evidence": [script_text],
            },
        )
        self.assertEqual(st_p, 200)
        self.assertFalse(resp_p["result"]["isError"], resp_p)

        _, gd_resp = self._mcp("tok-hq", "pm1227_blackboard_get_draft", {"entry_id": "f026-card"})
        gd = json.loads(gd_resp["result"]["content"][0]["text"])
        stored_ev_draft = gd["draft"]["evidence"][0]
        self.assertEqual(stored_ev_draft, script_text)
        self.assertEqual(hashlib.sha256(stored_ev_draft.encode("utf-8")).hexdigest(), expected_sha)

        # 晋级为正式卡后仍逐字节保留尾端换行。
        self.bb.review_draft(
            "f026-card",
            "hq-owner",
            "accepted",
            "Looks exact",
            model_id="claude-opus-5.5",
            verification_method="exact_check",
            evidence_summary="SHA matched",
        )
        _, gc_resp = self._mcp("tok-s1", "pm1227_blackboard_get_card", {"entry_id": "f026-card"})
        gc = json.loads(gc_resp["result"]["content"][0]["text"])
        stored_ev_card = gc["card"]["evidence"][0]
        self.assertEqual(stored_ev_card, script_text)
        self.assertEqual(hashlib.sha256(stored_ev_card.encode("utf-8")).hexdigest(), expected_sha)


if __name__ == "__main__":
    unittest.main()
