"""Regression tests for beta2 feedback pool #004 fixes (F-013..F-019)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
TESTS_DIR = REPO_ROOT / "tests"
for _p in (str(BENCH_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import calibration  # noqa: E402
from _gateway_fixtures import _http_json, _make_kb_repo  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from extensions import CHANNEL_LIST, CHANNEL_POST, CHANNEL_RETRACT, ExtensionContext, ExtensionRegistry  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class FeedbackPool004FixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.ext_registry = ExtensionRegistry(enabled=True)
        self.ext_ctx = ExtensionContext(
            repo_root=REPO_ROOT,
            kb_v3_root=self.repo / "kb" / "v3",
            blackboard=self.bb,
        )
        self.ext_registry.load_dir(REPO_ROOT / "extensions", self.ext_ctx)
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
                "tok-rev2": {"agent_id": "rev-2", "can_review": True, "model_tier": "S", "scope": "reviewer"},
            },
            token_file=self.token_file,
        )
        self.app = Research1227App(
            blackboard=self.bb,
            telemetry_path=self.root / "tel.jsonl",
            extension_registry=self.ext_registry,
        )
        self.gw = BlackboardGatewayServer(self.app, port=0, auth=self.auth, registration_passkey="join-004")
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

    def test_f013_and_f014_release_review_lock_and_needs_revision_flags(self) -> None:
        self.bb.post_card(
            entry_id="f013-card",
            category="lemmas",
            author_id="author-s",
            goal="Draft goal",
            findings="Initial",
            barriers="None",
            evidence=["exact:1"],
        )
        # 第一次退修
        rev = self.bb.review_draft(
            "f013-card",
            "hq-owner",
            "needs_revision",
            "Please fix step 2",
            model_id="claude-opus-5.5",
            verification_method="analytic_check",
            evidence_summary="Step 2 missing bound",
        )
        self.assertEqual(rev["trust_state"], "draft")

        # F-014: list_drafts 应标出 last_reviewed_at / revised_since_last_review=False / awaiting_author_revision=True
        ld = self.bb.list_drafts()
        item = next(d for d in ld["drafts"] if d["entry_id"] == "f013-card")
        self.assertIsNotNone(item["last_reviewed_at"])
        self.assertFalse(item["revised_since_last_review"])
        self.assertTrue(item["awaiting_author_revision"])

        # claim_review 返回警告提示，且可由本人通过 ttl_minutes=0 释放，他人无权释放
        st_c, resp_c = self._mcp("tok-rev1", "pm1227_blackboard_claim_review", {"entry_id": "f013-card", "ttl_minutes": 30})
        self.assertEqual(st_c, 200)
        cdata = json.loads(resp_c["result"]["content"][0]["text"])
        self.assertTrue(cdata["awaiting_author_revision"])
        self.assertIn("warning", cdata)
        self.assertIn("Please fix step 2", cdata["last_review_note"])

        st_bad, resp_bad = self._mcp("tok-rev2", "pm1227_blackboard_claim_review", {"entry_id": "f013-card", "ttl_minutes": 0})
        self.assertEqual(st_bad, 200)
        self.assertTrue(resp_bad["result"]["isError"])

        st_rel, resp_rel = self._mcp(
            "tok-rev1",
            "pm1227_blackboard_claim_review",
            {"entry_id": "f013-card", "ttl_minutes": 0, "note": "waiting for author v2"},
        )
        self.assertEqual(st_rel, 200)
        rdata = json.loads(resp_rel["result"]["content"][0]["text"])
        self.assertTrue(rdata["released"])
        self.assertTrue(rdata["was_locked"])
        self.assertIsNone(rdata["under_review_by"])

        # 确认 list_drafts 中已无锁
        ld2 = self.bb.list_drafts()
        item2 = next(d for d in ld2["drafts"] if d["entry_id"] == "f013-card")
        self.assertIsNone(item2["under_review_by"])

    def test_f015_retract_channel_post_and_announcements_at_tail(self) -> None:
        # 发布一条需展示的全体公告，验证主结果字段排在 JSON 前面而非公告字段后面。
        self._mcp(
            "tok-hq",
            "pm1227_hq_announce",
            {
                "action": "publish",
                "announcement_id": "ann-tail-check",
                "title": "Long announcement",
                "body": "Body " * 40,
                "severity": "info",
                "require_ack": False,
            },
        )
        st_p, resp_p = self._mcp(
            "tok-author",
            CHANNEL_POST,
            {
                "channel": "handoff",
                "author_id": "author-s",
                "fields": {
                    "current_state": "posted once",
                    "blocker": "waiting check",
                    "next_step": "verify result",
                },
            },
        )
        self.assertEqual(st_p, 200)
        raw_txt = resp_p["result"]["content"][0]["text"]
        self.assertLess(raw_txt.index('"ok"'), raw_txt.index('"_global_announcements"'))
        post_id = json.loads(raw_txt)["post"]["post_id"]

        # 非作者无权撤回
        st_other, resp_other = self._mcp(
            "tok-rev1",
            CHANNEL_RETRACT,
            {"post_id": post_id, "author_id": "rev-1", "reason": "not mine"},
        )
        self.assertEqual(st_other, 200)
        self.assertTrue(resp_other["result"]["isError"])

        # 作者本人撤回成功，默认列表不再出现；include_retracted=True 可见墓碑标记
        st_ret, resp_ret = self._mcp(
            "tok-author",
            CHANNEL_RETRACT,
            {"post_id": post_id, "author_id": "author-s", "reason": "duplicate"},
        )
        self.assertEqual(st_ret, 200)
        ret_data = json.loads(resp_ret["result"]["content"][0]["text"])
        self.assertTrue(ret_data["ok"])
        self.assertEqual(ret_data["retracted"]["post_id"], post_id)

        listed = self.bb.list_channel_posts(channel="handoff", limit=10)["posts"]
        self.assertNotIn(post_id, [p["post_id"] for p in listed])
        listed_all = self.bb.list_channel_posts(channel="handoff", limit=10, include_retracted=True)["posts"]
        hit = next(p for p in listed_all if p["post_id"] == post_id)
        self.assertTrue(hit["retracted"])

    def test_f016_f018_f019_title_truncation_ttl_clamp_and_revises_history_chain(self) -> None:
        # F-016: 250 字草稿标题 -> 截到 240 且显式回显 title_truncated=True / original_title_length=250
        long_title = "甲" * 250
        res_long = self.bb.post_card(
            entry_id="f016-long",
            category="lemmas",
            author_id="author-s",
            title=long_title,
            goal="g",
            findings="f",
            barriers="b",
            evidence=["exact:2"],
        )
        self.assertTrue(res_long["title_truncated"])
        self.assertEqual(res_long["original_title_length"], 250)
        self.assertEqual(res_long["title_limit"], 240)
        got = self.bb.get_draft("f016-long")["draft"]
        self.assertEqual(len(got["title"]), 240)

        # F-018: 非 HQ 请求 60 分钟租约被悬赏上限钳制时显式回显 ttl_clamped=True
        self.bb.curate_digest(
            editor_id="hq-owner",
            add_bounties=[{"id": "bty-f018", "title": "Short TTL test", "role": "explorer", "task_type": "short"}],
        )
        st_cl, resp_cl = self._mcp(
            "tok-author",
            "pm1227_blackboard_claim",
            {"bounty_id": "bty-f018", "agent_id": "author-s", "role": "explorer", "ttl_minutes": 120},
        )
        self.assertEqual(st_cl, 200)
        cl_data = json.loads(resp_cl["result"]["content"][0]["text"])
        self.assertTrue(cl_data["ttl_clamped"])
        self.assertEqual(cl_data["requested_ttl_minutes"], 120)
        self.assertLess(cl_data["lease_ttl_minutes"], 120)

        # F-019: revises 继承上一轮 review_history + 悬赏代次 + 旧 ID get_draft 返回 status=replaced
        gen = cl_data["bounty"]["claim_generation"]
        self.bb.post_card(
            entry_id="f019-v1",
            category="lemmas",
            author_id="author-s",
            bounty_id="bty-f018",
            expected_generation=gen,
            goal="v1",
            findings="f1",
            barriers="b1",
            evidence=["exact:3"],
        )
        self.bb.review_draft(
            "f019-v1",
            "hq-owner",
            "needs_revision",
            "Fix lemma assumption",
            model_id="claude-opus-5.5",
            verification_method="analytic_check",
            evidence_summary="Assumption gap",
        )
        # 模拟悬赏处于 in_review 且 delivered_by == author-s
        bp = self.repo / "blackboard" / "bounties.json"
        bdoc = json.loads(bp.read_text(encoding="utf-8"))
        for b in bdoc["bounties"]:
            if b["id"] == "bty-f018":
                b["status"] = "in_review"
                b["delivered_by"] = "author-s"
        bp.write_text(json.dumps(bdoc, ensure_ascii=False), encoding="utf-8")

        self.bb.post_card(
            entry_id="f019-v2",
            category="lemmas",
            author_id="author-s",
            revises="f019-v1",
            goal="v2",
            findings="f2",
            barriers="b2",
            evidence=["exact:4"],
        )
        v2 = self.bb.get_draft("f019-v2")["draft"]
        self.assertEqual(v2["bounty_id"], "bty-f018")
        self.assertEqual(v2["claim_generation"], gen)
        self.assertEqual(v2["claim_status"], "claimed")
        self.assertEqual(len(v2["previous_review_history"]), 1)
        self.assertEqual(v2["previous_review_history"][0]["note"], "Fix lemma assumption")

        # 旧 ID get_draft 返回 status=replaced 与 replaced_by=f019-v2
        old = self.bb.get_draft("f019-v1")
        self.assertTrue(old["ok"])
        self.assertEqual(old["status"], "replaced")
        self.assertEqual(old["replaced_by"], "f019-v2")
        self.assertEqual(old["read_via"], "pm1227_blackboard_get_draft")

        # 确认 replaced_drafts.json 不在 _drafts/ 目录下
        self.assertFalse((self.repo / "kb" / "v3" / "_drafts" / "replaced_drafts.json").exists())

    def test_f017_calibration_formula_wording_and_failure_reason(self) -> None:
        # 找一个 cancellation 题目的 seed
        seed = None
        for i in range(64):
            cand = f"{i:064x}"
            if calibration._assigned(cand).tag == "cancellation":
                seed = cand
                break
        self.assertIsNotNone(seed)
        case = calibration._assigned(seed)
        state = {"seed": seed, "challenge_id": "chal-test", "issued_at": "2026-12-31T00:00:00Z", "attempts": 0}

        # 公式写法 "pair -(2k-1)+2k = +1" 过去被误杀，现在应通过
        good_review = {
            "challenge_id": "chal-test",
            "verdict": "rejected",
            "model_id": "claude-opus-5.5",
            "verification_method": "exact_pairing",
            "evidence_summary": f"Pairing consecutive terms gives -(2k-1)+2k = +1 across {case.check} pairs; check={case.check}",
            "defect_tags": ["cancellation"],
        }
        passed, reason = calibration.diagnose(state, good_review)
        self.assertTrue(passed, reason)
        self.assertIsNone(reason)

        # 错误 tag / check / 缺机制 应返回不泄答案的明确诊断码
        bad_tag = dict(good_review, defect_tags=["cutoff"])
        self.assertEqual(calibration.diagnose(state, bad_tag), (False, "defect_tag_mismatch"))

        bad_check = dict(good_review, evidence_summary=f"Pairing terms gives +1; check={case.check + 1}")
        self.assertEqual(calibration.diagnose(state, bad_check), (False, "check_mismatch"))

        no_mech = dict(good_review, evidence_summary=f"obvious mistake here; check={case.check}")
        self.assertEqual(calibration.diagnose(state, no_mech), (False, "explanation_missing_mechanism"))


if __name__ == "__main__":
    unittest.main()
