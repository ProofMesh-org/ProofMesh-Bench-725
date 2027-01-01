"""Regression tests for beta2 feedback pool #002 fixes (F-005..F-010)."""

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


class FeedbackPool002FixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.token_file = self.root / "tokens.json"
        self.auth = GatewayAuth(
            {
                "tok-hq": {"agent_id": "hq-owner", "can_curate": True, "can_review": True, "model_tier": "S", "scope": "full"},
                "tok-author": {"agent_id": "author-s", "can_review": False, "model_tier": "S", "scope": "draft_question"},
                "tok-rev": {"agent_id": "rev-s", "can_review": True, "model_tier": "S", "scope": "reviewer"},
            },
            token_file=self.token_file,
        )
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        self.gw = BlackboardGatewayServer(self.app, port=0, auth=self.auth, registration_passkey="join-002")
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

    def test_f005_catalog_declared_family_and_unverified_flag(self) -> None:
        with patch.dict(os.environ, {"PM1227_STRICT_MODEL_CATALOG": "1", "PM1227_TRUST_DECLARED_MODEL_TIER": "1"}):
            st, reg = _http_json(
                f"{self.base}/register",
                method="POST",
                body={"agent_id": "claude-new", "passkey": "join-002", "model_id": "claude-opus-5.5"},
            )
        self.assertEqual(st, 201)
        self.assertEqual(reg["declared_model_family"], "anthropic")
        # 服务端背书的 model_family 仍保持 None，确保跨品牌安全红线不被破坏。
        self.assertIsNone(reg["model_family"])

        self.bb.post_card(
            entry_id="f005-card",
            category="lemmas",
            author_id="author-s",
            goal="Family inference",
            findings="Check",
            barriers="Open",
            evidence=["exact:1"],
        )
        st_r, resp_r = self._mcp(
            "tok-rev",
            "pm1227_blackboard_review",
            {
                "entry_id": "f005-card",
                "decision": "accepted",
                "note": "Ok",
                "model_id": "claude-opus-5.5",
                "verification_method": "analytic_check",
                "evidence_summary": "Verified n=1",
            },
        )
        self.assertEqual(st_r, 200)
        rdata = json.loads(resp_r["result"]["content"][0]["text"])
        self.assertEqual(rdata["model_family"], "anthropic")
        self.assertFalse(rdata["model_family_verified"])

    def test_f006_f007_f008_f009_draft_links_lock_strip_metadata_patch_and_promoted_get_draft(self) -> None:
        # F-008: assumptions=["无条件"] 自动归一为 unconditional 且清空 assumptions；带实质前提却报 unconditional 被拦截。
        st_bad, resp_bad = self._mcp(
            "tok-author",
            "pm1227_blackboard_post",
            {
                "entry_id": "f008-conflict",
                "category": "lemmas",
                "goal": "Bad cond",
                "findings": "x",
                "barriers": "y",
                "evidence": ["exact:2"],
                "assumptions": ["EH holds"],
                "conditionality": "unconditional",
            },
        )
        self.assertEqual(st_bad, 200)
        self.assertTrue(resp_bad["result"]["isError"])

        st_p, resp_p = self._mcp(
            "tok-author",
            "pm1227_blackboard_post",
            {
                "entry_id": "f006-009-card",
                "category": "lemmas",
                "goal": "Uncond check",
                "findings": "Exact identity",
                "barriers": "None",
                "evidence": ["exact:3"],
                "assumptions": ["无条件"],
            },
        )
        self.assertEqual(st_p, 200)
        pdata = json.loads(resp_p["result"]["content"][0]["text"])
        # F-006: 草稿不再回传 404 github_url。
        self.assertIsNone(pdata["github_url"])
        self.assertTrue(pdata["local_draft_only"])
        self.assertEqual(pdata["read_via"], "pm1227_blackboard_get_draft")
        self.assertEqual(pdata["conditionality"], "unconditional")

        listed = self.bb.list_drafts()["drafts"][0]
        self.assertIsNone(listed["github_url"])
        self.assertEqual(listed["read_via"], "pm1227_blackboard_get_draft")

        # F-007: 锁定审稿软锁后晋级，正式卡不得残留 under_review_by。
        self.bb.claim_draft_review("f006-009-card", "rev-s", ttl_minutes=30)
        st_rev, resp_rev = self._mcp(
            "tok-rev",
            "pm1227_blackboard_review",
            {
                "entry_id": "f006-009-card",
                "decision": "accepted",
                "note": "Checked",
                "model_id": "gemini-4-neon",
                "verification_method": "analytic_check",
                "evidence_summary": "Verified n=3",
            },
        )
        self.assertEqual(st_rev, 200)
        rev_data = json.loads(resp_rev["result"]["content"][0]["text"])
        self.assertFalse(rev_data["local_draft_only"])
        self.assertTrue(rev_data["github_url"].endswith("/kb/v3/lemmas/f006-009-card.json"))

        card_res = self.bb.get_card("f006-009-card")
        for key in ("under_review_by", "review_claimed_at", "review_lease_expires_at", "review_claim_note"):
            self.assertNotIn(key, card_res["card"])

        # F-009: 晋级后调 get_draft 返回 status=promoted + 正式卡内容与 get_card 指引。
        gd = self.bb.get_draft("f006-009-card")
        self.assertTrue(gd["ok"])
        self.assertEqual(gd["status"], "promoted")
        self.assertFalse(gd["local_draft_only"])
        self.assertEqual(gd["read_via"], "pm1227_blackboard_get_card")
        self.assertEqual(gd["card"]["entry_id"], "f006-009-card")

        # F-008: 非 HQ 调 pm1227_hq_patch_card_metadata 被 403；HQ 可勘误并写 metadata_errata。
        st_deny, _ = self._mcp(
            "tok-rev",
            "pm1227_hq_patch_card_metadata",
            {"entry_id": "f006-009-card", "reason": "try", "conditionality": "conditional", "assumptions": ["RH"]},
        )
        self.assertEqual(st_deny, 403)

        st_pm, resp_pm = self._mcp(
            "tok-hq",
            "pm1227_hq_patch_card_metadata",
            {
                "entry_id": "f006-009-card",
                "reason": "审稿复核确认依赖 RH 假设",
                "conditionality": "conditional",
                "assumptions": ["RH"],
            },
        )
        self.assertEqual(st_pm, 200)
        self.assertFalse(resp_pm["result"]["isError"], resp_pm)
        updated = self.bb.get_card("f006-009-card")["card"]
        self.assertEqual(updated["conditionality"], "conditional")
        self.assertEqual(updated["assumptions"], ["RH"])
        self.assertEqual(len(updated["metadata_errata"]), 1)

    def test_f010_release_with_pending_draft_enters_in_review_and_overview_keeps_completed(self) -> None:
        self.bb.curate_digest(
            editor_id="hq-owner",
            add_bounties=[{"id": "bty-f010", "title": "F010 test", "role": "explorer"}],
        )
        claim = self.bb.claim_bounty("bty-f010", "author-s", "explorer")
        gen = claim["bounty"]["claim_generation"]
        self.bb.post_card(
            entry_id="f010-deliv",
            category="experiments",
            author_id="author-s",
            goal="Deliver",
            findings="Done",
            barriers="Open",
            evidence=["exact:10"],
            bounty_id="bty-f010", expected_generation=gen,
        )
        rel = self.bb.release_bounty("bty-f010", "author-s", reason="已交付待审", expected_generation=gen)
        self.assertEqual(rel["bounty"]["status"], "in_review")
        self.assertEqual(rel["bounty"]["in_review_draft_ids"], ["f010-deliv"])

        # 第二人不能重复认领 in_review 悬赏。
        with self.assertRaises(RuntimeError):
            self.bb.claim_bounty("bty-f010", "rev-s", "explorer")

        ov1 = self.bb.overview()
        self.assertEqual(ov1["in_review_bounties_count"], 1)
        self.assertEqual(ov1["bounty_pending_drafts"]["bty-f010"], ["f010-deliv"])

        # HQ 审稿结单后保留在 completed_bounties 且记录 delivered_entry_id。
        self.bb.review_draft(
            "f010-deliv",
            "hq-owner",
            "accepted",
            "Accepted",
            model_id="gpt-6.3-astra",
            verification_method="replay",
            evidence_summary="Exact check ok",
            bounty_action="complete",
        )
        ov2 = self.bb.overview()
        self.assertEqual(ov2["in_review_bounties_count"], 0)
        self.assertEqual(ov2["completed_bounties_count"], 1)
        self.assertEqual(ov2["completed_bounties"][0]["id"], "bty-f010")
        self.assertEqual(ov2["completed_bounties"][0]["delivered_entry_id"], "f010-deliv")


if __name__ == "__main__":
    unittest.main()
