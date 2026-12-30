"""M4 rehearsal, score thresholds and blind adjudication."""

from __future__ import annotations

import json
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path

from benchmarks.blind.blindlib.canonical import load_json
from benchmarks.m4_relay import blinding, demo, manifest, replay_audit, scorer
from benchmarks.m4_relay.reviews import resolve
from benchmarks.m4_relay.schema import ARMS, TARGETS

from _m4_relay_fixtures import alter


class ScoringCases:
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name) / "rehearsal"
        cls.report = demo.demo(cls.root)
        cls.plan = load_json(cls.root / "manifest.json")
        cls.key = manifest.checked(cls.root / "custodian/blind_key.json")
        cls.audit = {a: load_json(cls.root / "audits" / f"{a}.json") for a in ARMS}
        cls.ratings = load_json(cls.root / "reports/reviews.json")

    def copy_run(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return shutil.copytree(self.root, Path(tmp.name) / "run")

    def fixture(self):
        # Explicit test measurements for the positive branch. Never edit a real seal.
        data, review = deepcopy(self.audit), deepcopy(self.report["review"])
        for arm, audit in data.items():
            for i, row in enumerate(audit["batons"]):
                row["tokens_used"] = {"input_tokens": 100, "output_tokens": 20}
                if i:
                    row["handover_ms"] = 90_000 if arm == "C" else 180_000
        return data, review

    def test_demo_actual_lean_atlas_blind_adjudication_and_null_cost(self):
        self.assertTrue(all(audit["audit_revision"] == 5 for audit in self.audit.values()))
        self.assertTrue(self.report["synthetic"])
        self.assertEqual(self.report["verdict"], "No-Go")
        self.assertIn("cost_unknown", self.report["blockers"])
        self.assertEqual(len(self.report["metrics"]), 7)
        self.assertTrue(all(v["passed"] for v in self.report["metrics"].values()))
        self.assertIsNone(self.report["primary"]["totals"]["tokens_used"])
        self.assertEqual(self.report["primary"]["joint_goals"], ["identity"])
        form = load_json(self.root / "review_form.json")
        self.assertEqual(set(form["packets"]), set(blinding.PACKETS))
        self.assertNotIn("mapping", form)
        self.assertEqual(self.report["primary"]["frontier_depth_delta_C_minus_B"], 4)
        self.assertEqual(self.report["review"]["agreement"]["score"]["exact_agreement"], 2 / 3)
        self.assertEqual(len(self.report["review"]["disputes"]), 1)
        self.assertFalse(self.report["review"]["unresolved"])
        self.assertTrue(self.key["leak_audit_passed"])
        self.assertEqual((self.root / "custodian/blind_key.json").stat().st_mode & 0o777, 0o400)
        audit = self.audit["C"]
        self.assertTrue(audit["retrieval"]["passed"])
        self.assertEqual(audit["retrieval"]["zero_hit_cases"], 2)
        self.assertEqual(audit["batons"][0]["trust_state"], "verified")
        self.assertEqual(audit["batons"][1]["trust_state"], "draft")
        self.assertEqual(audit["upstream_traceability_rate"], 1)
        self.assertEqual(audit["unreviewed_used_as_fact_count"], 0)
        replay = audit["batons"][2]["claims"][0]["replay"]
        self.assertTrue(replay["verified"])
        self.assertTrue(replay["ablation"]["lost_dependency"])
        self.assertTrue(replay["trivial_replacement"]["routine_failed"])
        self.assertEqual(replay["independent_redo"]["status"], "kernel_checked")
        self.assertEqual(self.audit["B"]["known_deadend_repeat_rate"], 1.0)
        for p in blinding.PACKETS:
            submission = load_json(self.root / "packets" / p / "submission.json")
            self.assertEqual(set(submission), {"problem", "work"})
            self.assertNotRegex(str(submission), blinding.FINGERPRINT)
        self.assertTrue((self.root / "reports/scorecard.md").is_file())

    def test_revision_four_receipts_cannot_authorize_scoring(self):
        root = self.copy_run()
        (root / "reports").rename(root / "prior")
        (root / "audits").rename(root / "prior-audits")
        for arm, audit in self.audit.items():
            manifest.commit(root / "audits" / f"{arm}.json", dict(audit, audit_revision=4))
        with self.assertRaisesRegex(ValueError, "stale audit"):
            scorer.score(root, self.ratings["independent"], self.ratings["adjudicator"])
        self.assertFalse((root / "reports").exists())

    def test_blind_projection_and_structural_tampering(self):
        root = self.copy_run()
        with self.assertRaisesRegex(ValueError, "already exists"):
            blinding.blind(root)
        p = root / "packets/PACKET-01/submission.json"
        original = load_json(p)
        for leak in ("Arm A", "kb/v3", "trust_state", "pm1227_lean_verify", "research-1227",
                     "MCP trace", "pm-atlas", "Author: Ada", "Arm-B"):
            data = deepcopy(original)
            data["work"][-1] += "\n" + leak
            alter(p, json.dumps(data).encode())
            with self.subTest(leak=leak), self.assertRaises(ValueError):
                blinding.verify_blind(root)
        alter(p, json.dumps(original | {"arm": "C"}).encode())
        with self.assertRaisesRegex(ValueError, "fields"):
            blinding.verify_blind(root)
        alter(p, json.dumps(original).encode())
        with self.assertRaisesRegex(ValueError, "changed reviewer packet"):
            blinding.verify_blind(root)
        (p.parent / ".hidden").write_text("private")
        with self.assertRaises(ValueError):
            blinding.verify_blind(root)

    def test_positive_thresholds_and_cost_gate(self):
        audits, review = self.fixture()
        report = scorer.evaluate(self.plan, audits, review)
        self.assertEqual(report["verdict"], "Go", report["blockers"])
        self.assertEqual(set(report["metrics"]), set(TARGETS))
        self.assertEqual(report["primary"]["tokens_per_joint_goal"], 360)
        audits["C"]["batons"][0]["tokens_used"] = 10000
        report = scorer.evaluate(self.plan, audits, review)
        self.assertIn("cost_cap_exceeded", report["blockers"])
        self.assertEqual(report["verdict"], "No-Go")

    def test_p0_1_scorer_requires_reduced_and_routine_evidence(self):
        for key in ("dependency_in_proof", "dependency_replacement"):
            audits, review = self.fixture()
            replay = audits["C"]["batons"][-1]["claims"][0]["replay"]
            replay.pop(key)
            report = scorer.evaluate(self.plan, audits, review)
            self.assertEqual(report["verdict"], "No-Go")
            self.assertEqual(report["primary"]["metrics"]["cross_agent_verified_reuse_rate"], 0)
            self.assertEqual(report["primary"]["joint_goals"], [])

    def test_p0_2_any_contaminated_control_or_unmatched_reference_blocks_go(self):
        entries = {"two-hop": dict(version=2, artifacts={"note.md": "a" * 64}, accepted=False)}
        for arm in ("A", "B"):
            for version, use, reason in ((2, "fact", "unreviewed_used_as_fact_count"),
                                         (99, "hypothesis", "upstream_version_traceability_rate")):
                audits, review = self.fixture()
                ref = dict(id="two-hop", version=version, use=use, path="note.md", sha256="a" * 64)
                refs = replay_audit._check_sources({"sources": [ref]}, entries, {})
                audits[arm]["batons"][-1]["sources"] = refs
                report = scorer.evaluate(self.plan, audits, review)
                self.assertEqual(report["verdict"], "No-Go")
                self.assertIn(f"{arm}_{reason}", report["blockers"])
                self.assertTrue(all(row["passed"] for row in report["metrics"].values()))
        audits, review = self.fixture()
        self.assertEqual(scorer.evaluate(self.plan, audits, review)["verdict"], "Go")
        audits["C"]["batons"][-1]["sources"] = []
        report = scorer.evaluate(self.plan, audits, review)
        self.assertIn("upstream_version_traceability_rate", report["blockers"])
        self.assertIsNone(report["metrics"]["upstream_version_traceability_rate"]["value"])

    def test_p1_6_exclude_transitive_dependents_and_matching_pairs(self):
        audits, review = self.fixture()
        first, middle, last = audits["C"]["batons"]
        first.update(truncated=True, stop_reason="submission_grace_exceeded")
        middle["sources"] = deepcopy(last["sources"])
        last["sources"][0]["id"] = middle["baton_id"]
        report = scorer.evaluate(self.plan, audits, review)
        self.assertEqual(report["interrupted_lineage"]["C"]["last-hop"], ["one-hop"])
        self.assertEqual(report["paired_baton_ids"], [])
        self.assertFalse(any(pair["primary"] for pair in report["paired_telemetry"]))
        for arm in ("B", "C"):
            self.assertEqual(report["primary"]["arms"][arm]["n"], 0)
            self.assertEqual(report["sensitivity"]["arms"][arm]["n"], 3)
        self.assertEqual(report["primary"]["arms"]["A"]["n"], 3)
        self.assertEqual(report["verdict"], "No-Go")

    def test_p1_8_impossible_cost_cannot_authorize_go(self):
        audits, review = self.fixture()
        audits["C"]["batons"][0]["tokens_used"] = {"total_tokens": 1, "input_tokens": 10000}
        with self.assertRaisesRegex(ValueError, "token"):
            scorer.evaluate(self.plan, audits, review)

    def test_negative_replay_control_and_economics(self):
        for scenario in ("no_replay", "control_closed", "no_delta", "missing_baseline", "zero_hits_failed",
                         "polluted", "version", "no_faster", "failed_lean", "low_hit_rate"):
            with self.subTest(scenario=scenario):
                audits, reviews = self.fixture()
                rows = audits["C"]["batons"]
                if scenario == "no_replay":
                    rows[2]["claims"][0]["replay"]["verified"] = False
                elif scenario == "control_closed":
                    reviews["resolved"]["A"]["verified_goals"] = ["identity"]
                elif scenario == "no_delta":
                    reviews["resolved"]["B"]["frontier_depth"] = 9
                elif scenario == "missing_baseline":
                    for row in audits["B"]["batons"]:
                        row["known_barrier_repeats"] = []
                elif scenario == "zero_hits_failed":
                    audits["C"]["retrieval"]["zero_hit_passed"] = 0
                elif scenario == "polluted":
                    rows[2]["sources"][0]["contamination"] = True
                elif scenario == "version":
                    rows[2]["sources"][0]["traced"] = False
                elif scenario == "no_faster":
                    rows[1]["handover_ms"] = 270_000
                elif scenario == "failed_lean":
                    rows[0]["lean_clean"] = False
                else:
                    audits["C"]["retrieval"]["hit_passed"] = 0
                self.assertEqual(scorer.evaluate(self.plan, audits, reviews)["verdict"], "No-Go")

    def test_interrupted_pair_is_excluded_and_visible_in_sensitivity(self):
        audits, reviews = self.fixture()
        audits["B"]["batons"][1].update(truncated=True, stop_reason="quota")
        report = scorer.evaluate(self.plan, audits, reviews)
        self.assertEqual(report["verdict"], "No-Go")
        self.assertEqual(report["paired_baton_ids"], ["one-hop", "last-hop"])
        self.assertIsNone(report["metrics"]["joint_subgoals_closed_count"]["value"])
        self.assertEqual(report["truncated"][0]["stop_reason"], "quota")
        for arm in ("B", "C"):
            self.assertEqual(report["primary"]["arms"][arm]["n"], 2)
            self.assertEqual(report["sensitivity"]["arms"][arm]["n"], 3)
            self.assertEqual(report["primary"]["arms"][arm]["tokens_used"], 240)
        self.assertIn("quota", scorer.markdown(report))

    def test_parallel_time_is_not_the_sum(self):
        row = dict(started_at="2026-01-01T12:00:00Z", finished_at="2026-01-01T12:00:05Z",
                   wall_clock_ms=5000, tokens_used=None)
        timing = scorer._economics([row, row])
        self.assertEqual(timing["cumulative_baton_ms"], 10000)
        self.assertEqual(timing["elapsed_wall_clock_ms"], 5000)

    def test_calibration_independence_packet_binding_and_reason(self):
        for scenario in ("conflict", "calibration", "digest", "reason", "third", "depth"):
            with self.subTest(scenario=scenario):
                cards, third = deepcopy(self.ratings["independent"]), deepcopy(self.ratings["adjudicator"])
                if scenario == "conflict":
                    cards[1]["reviewer_id"] = cards[0]["reviewer_id"]
                elif scenario == "calibration":
                    cards[0]["calibration"]["item_sha256"] = "0" * 64
                elif scenario == "digest":
                    cards[0]["packets"]["PACKET-01"]["sha256"] = "0" * 64
                elif scenario == "reason":
                    next(iter(third["packets"].values()))["reason"] = ""
                elif scenario == "third":
                    third["reviewer_id"] = cards[0]["reviewer_id"]
                else:
                    cards[0]["packets"]["PACKET-01"]["frontier_depth"] = 10
                with self.assertRaises(ValueError):
                    resolve(self.plan, self.key, cards, third, set())

    def test_pending_adjudication_binds_both_reviews(self):
        root = self.copy_run()
        (root / "reports").rename(root / "original")
        cards = deepcopy(self.ratings["independent"])
        pending = scorer.score(root, cards)
        self.assertEqual(pending["blockers"], ["adjudication_required"])
        self.assertFalse((root / "reports").exists())
        changed = deepcopy(cards)
        changed[0]["packets"]["PACKET-01"]["score"] -= 0.25
        with self.assertRaisesRegex(ValueError, "original reviews changed"):
            scorer.score(root, changed)
        result = scorer.score(root, cards, self.ratings["adjudicator"])
        self.assertFalse(result["review"]["unresolved"])
