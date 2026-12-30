"""Reviewer identity, model families and independent review decisions."""

from __future__ import annotations

import json
from unittest.mock import patch

from blackboard import _model_family
from gateway import GatewayAuth


class ReviewPolicyCases:
    def test_gateway_cannot_invent_an_independent_family_or_hq_dispute(self):
        self.gateway({
            "one": {"agent_id": "first", "model_id": "gpt-5", "can_review": True},
            "two": {"agent_id": "second", "model_family": "openai", "can_review": True},
            "three": {"agent_id": "third", "model_family": "anthropic", "can_review": True},
            "unbound": {"agent_id": "fourth", "can_review": True},
        })
        self.post(core_route=True)
        args = dict(entry_id="route-01", decision="accepted", note="Checked endpoints",
                    verification_method="replay", evidence_summary="All endpoints positive",
                    model_id="claude-spoof", model_family="anthropic", model_family_verified=True,
                    identity={"model_family": "anthropic"})
        for token in ("one", "two", "unbound"):
            status, response = self.call("review", token, {"X-Model-Id": "gemini-spoof"}, **args)
            self.assertEqual(status, 200)
            result = json.loads(response["result"]["content"][0]["text"])
            self.assertEqual(result["verification_status"], "needs_second_review")
            self.assertFalse(result["needs_hq_review"])
        history = json.loads((self.root / result["path"]).read_text())["review_history"]
        self.assertEqual([r["model_family"] for r in history], ["openai", "openai", None])
        self.assertEqual(history[0]["model_id"], "gpt-5")
        self.assertFalse(history[-1]["model_family_verified"])
        self.assertEqual(json.loads(self.log.read_text().splitlines()[0])["model_id"], "gemini-spoof")
        args["decision"] = "refuted"
        args.pop("model_id")
        self.assertEqual(self.call("review", "unbound", {"X-Model-Id": "claude-4"}, **args)[0], 403)
        args["model_id"] = "claude-4"
        self.call("review", "unbound", **args)
        self.assertEqual(self.bb.overview()["hq_alerts"], [])
        args["decision"] = "accepted"
        result = self.call("review", "three", **args)[1]["result"]
        self.assertEqual(json.loads(result["content"][0]["text"])["trust_state"], "reviewed")

    def test_historical_and_stdio_model_claims_do_not_vote(self):
        self.post(core_route=True)
        path = self.root / "kb/v3/_drafts/route-01.json"
        draft = json.loads(path.read_text())
        old = dict(reviewer_id="legacy", decision="accepted", model_id="claude-4", model_family="anthropic",
                   verification_method="replay", evidence_summary="Replayed every case")
        draft["review_history"] = [old, dict(old, reviewer_id="bad", model_family="unknown", model_family_verified=True)]
        path.write_text(json.dumps(draft))
        args = dict(old, reviewer_id="stdio", note="Checked boundary", entry_id="route-01",
                    reviewer_identity={"agent_id": "stdio", "model_family": "anthropic"})
        result = self.app.call_tool("pm1227_blackboard_review", args, meta={"model_id": "claude-4"})
        self.assertFalse(result["isError"])
        self.assertFalse(json.loads(path.read_text())["review"]["model_family_verified"])
        self.assertEqual(self.review()["verification_status"], "needs_second_review")
        self.assertEqual(self.review("second", "gemini-3")["trust_state"], "reviewed")

    def test_hq_provisions_and_persists_canonical_family(self):
        path = self.root / "tokens.json"
        auth = GatewayAuth(token_file=path)
        created = auth.register_agent("review-agent")
        self.assertIsNone(created["model_family"])
        with self.assertRaises(ValueError):
            auth.promote_reviewer("review-agent", model_family="unknown")
        auth.promote_reviewer("review-agent", model_family="Claude")
        identity = GatewayAuth.from_json_file(path).authenticate("Bearer " + created["token"])
        self.assertEqual(identity["model_family"], "anthropic")

    def test_analytic_and_explicit_double_review_bounties_override_card_flags(self):
        self.bb.curate_digest(editor_id="editor", add_bounties=[
            dict(id="analysis", title="Open", role="explorer", task_type="analytic"),
            dict(id="special", title="Special", role="refuter", requires_double_review=True),
        ])
        for bid in ("analysis", "special"):
            self.bb.post_card(entry_id=bid, author_id="author", category="routes", goal="Bound",
                              findings="Positive", barriers="Endpoints", bounty_id=bid)
            path = self.root / f"kb/v3/_drafts/{bid}.json"
            card = json.loads(path.read_text())
            self.assertTrue(card["core_route"])
            card.pop("core_route")  # simulate a pre-upgrade draft
            path.write_text(json.dumps(card))
            result = self.bb.review_draft(
                bid, "first", "accepted", "Replayed", model_id="gpt-5",
                reviewer_identity={"agent_id": "first", "model_family": "openai"},
                verification_method="replay", evidence_summary="All endpoints positive", core_route=False)
            self.assertEqual(result["verification_status"], "needs_second_review")
            self.assertTrue(json.loads(path.read_text())["core_route"])

    def test_model_family_normalization(self):
        for model, expected in (("vendor/Claude-4", "anthropic"), ("GPT-5", "openai"), ("o3", "openai"),
                                ("codex-mini", "openai"), ("Gemini-3", "google"), ("deepseek-v3", "deepseek"),
                                ("Qwen3", "qwen"), ("Kimi-K2", "moonshot"), ("MiniMax-M2", "minimax"),
                                ("Local_7B", "local")):
            with self.subTest(model=model):
                self.assertEqual(_model_family(model), expected)
        self.assertEqual(_model_family("internal", "  Custom  "), "custom")
        with self.assertRaises(ValueError):
            _model_family("gpt-5", "anthropic")

    def test_core_requires_independent_agreement_before_any_side_effects(self):
        self.post(core_route=True, bounty_id="bty-race-1")
        with patch("blackboard._run_lean_verify") as verify:
            first = self.review(bounty_action="complete", lean_source="source", lean_declaration="foo")
            verify.assert_not_called()
        self.assertEqual(first["verification_status"], "needs_second_review")
        self.assertIsNone(first["bounty_updated"])
        self.assertEqual(self.bb.list_drafts()["drafts"][0]["verification_status"], "needs_second_review")
        with self.assertRaises(PermissionError):
            self.review("author", "claude-4")
        with self.assertRaises(PermissionError):
            self.review("first", "claude-4")
        with self.assertRaises(ValueError):
            self.review("second", "claude-4", evidence_summary="LGTM")
        same = self.review("second", "codex-mini")
        self.assertEqual(same["verification_status"], "needs_second_review")
        self.assertEqual(same["trust_state"], "draft")
        self.assertFalse((self.root / "kb/v3/routes/route-01.json").exists())
        accepted = self.review("third", "claude-4", bounty_action="complete")
        self.assertEqual(accepted["trust_state"], "reviewed")
        self.assertEqual(accepted["bounty_updated"]["status"], "completed")
        records = json.loads((self.root / accepted["path"]).read_text())["review_history"]
        self.assertEqual([r["model_family"] for r in records], ["openai", "openai", "anthropic"])
        self.assertEqual(self.bb.overview()["hq_alerts"], [])

    def test_analytic_disagreement_stays_disputed_without_refutation_or_promotion(self):
        self.post(tags=[" Analytic "], refutes=["lem-base"])
        self.review()
        same = self.review("second", "o4-mini", "refuted")
        self.assertEqual(same["verification_status"], "disputed")
        self.assertFalse(same["needs_hq_review"])
        cross = self.review("third", "gemini-pro", "refuted")
        self.assertEqual(cross["verification_status"], "disputed")
        self.assertEqual(cross["marked_stale_entries"], [])
        self.assertTrue(cross["needs_hq_review"])
        self.assertEqual(self.bb.overview()["hq_alerts"][0]["reason"], "cross_family_dispute")
        self.assertFalse(self.bb.overview()["pillars_lemmas"][0]["needs_recheck"])
        with self.assertRaises(RuntimeError):
            self.review("fourth", "kimi-k2")
        self.assertEqual(self.bb.overview()["hq_alert_count"], 1)

    def test_reviewer_can_require_double_review_before_refutation(self):
        self.post(refutes=["lem-base"])
        first = self.review(decision="refuted", core_route=True)
        self.assertEqual(first["verification_status"], "needs_second_review")
        self.assertEqual(first["marked_stale_entries"], [])
        second = self.review("second", "claude-4", "refuted")
        self.assertEqual(second["trust_state"], "reviewed")
        self.assertCountEqual(second["marked_stale_entries"], ["lem-base", "route-dep"])
        self.assertEqual(self.bb.overview()["hq_alerts"], [])

    def test_routine_revision_conflict_requires_a_second_family(self):
        self.post()
        self.assertEqual(self.review(decision="needs_revision")["verification_status"], "needs_revision")
        self.assertEqual(self.review("second", "codex")["verification_status"], "disputed")
        self.assertFalse(self.bb.overview()["hq_alerts"])
        self.assertTrue(self.review("third", "qwen3")["needs_hq_review"])

    def test_explicit_evidence_alerts_and_routine_promotion(self):
        self.post()
        with self.assertRaises(ValueError):
            self.review(lemma_gap="TBD")
        self.assertEqual(self.review()["trust_state"], "reviewed")
        self.assertEqual(self.bb.overview()["hq_alerts"], [])
        for key, detail, decision in (("counterexample_ref", "replays/failure-42.json", "refuted"),
                                      ("lemma_gap", "Lemma 2 needs positivity at n=0", "needs_revision")):
            self.bb.post_card(entry_id=key, category="routes", author_id="author",
                              goal="Check domain", findings="Endpoint fails", barriers="Missing premise")
            result = self.bb.review_draft(key, "reviewer", decision, "Check n=0", model_id="local",
                                          verification_method="replay", evidence_summary="n=0 gives 0 > 0",
                                          **{key: detail})
            self.assertTrue(result["needs_hq_review"])
        self.assertCountEqual([a["reason"] for a in self.bb.overview()["hq_alerts"]],
                              ["counterexample_ref", "lemma_gap"])

    def test_mcp_tags_and_model_family_are_persisted(self):
        post = self.app.call_tool("pm1227_blackboard_post", dict(
            entry_id="route-01", author_id="author", category="routes", tags=["core"],
            goal="Check endpoint", findings="n=0 is excluded", barriers="Missing justification"))
        self.assertFalse(post["isError"])
        args = dict(entry_id="route-01", decision="accepted", note="Checked the endpoint",
                    verification_method="boundary-check", evidence_summary="n=0 is excluded by lemma 2.")
        for reviewer, model, family, expected in (("first", "internal", "google", "needs_second_review"),
                                                  ("second", "gemini-3", None, "needs_second_review"),
                                                  ("third", "kimi-k2", None, "reviewed")):
            result = self.app.call_tool("pm1227_blackboard_review",
                                        dict(args, reviewer_id=reviewer, model_id=model),
                                        meta={"identity": {"agent_id": reviewer, "model_id": model,
                                                           "model_family": family}})
            self.assertFalse(result["isError"], result)
            self.assertEqual(json.loads(result["content"][0]["text"])["verification_status"], expected)
