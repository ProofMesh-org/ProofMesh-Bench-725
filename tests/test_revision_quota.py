"""Returned drafts do not consume the author's active submission slots."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "contracts" / "bench-1227"))
from blackboard import BlackboardStore


class RevisionQuotaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = BlackboardStore(tmp.name)

    def post(self, name, cap=3):
        self.store.post_card(entry_id=name, category="lemmas", author_id="writer",
                             goal="Test the boundary", findings="Endpoint case",
                             barriers="Open interval", evidence=["Endpoint calculation"],
                             max_pending_drafts=cap)

    def send_back(self, name):
        self.store.review_draft(
            name, "reviewer", "needs_revision", "Fix the endpoint",
            model_id="fixture", verification_method="exact arithmetic",
            evidence_summary="The equality case has zero area",
            lemma_gap="Equality was incorrectly included",
        )

    def test_three_returns_allow_three_new_submissions_without_losing_alerts(self):
        for i in range(3):
            self.post(f"old-{i}")
        with self.assertRaises(RuntimeError):
            self.post("blocked")
        for i in range(3):
            self.send_back(f"old-{i}")
        before = {p: p.read_bytes() for p in self.store._drafts_dir().glob("*.json")}
        for i in range(3):
            self.post(f"new-{i}")
        with self.assertRaises(RuntimeError):
            self.post("fourth")
        with self.assertRaises(FileExistsError):
            self.post("old-0")
        self.assertEqual(len(before), 3)
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))
        self.assertEqual(self.store.list_drafts()["total"], 6)
        self.assertEqual(self.store.overview()["hq_alert_count"], 3)
        self.assertEqual(self.store.overview()["total_formal_cards"], 0)

    def test_unsubstantiated_or_still_pending_status_uses_a_slot(self):
        self.post("original")
        self.send_back("original")
        path = self.store._drafts_dir() / "original.json"
        original = json.loads(path.read_bytes())
        self_review = dict(original["review"], reviewer_id="writer")
        empty_review = dict(original["review"], evidence_summary="LGTM")
        for update in ({"review_history": []}, {"verification_status": "disputed"},
                       {"review_history": [self_review], "review": self_review},
                       {"review_history": [empty_review], "review": empty_review},
                       {"verification_status": "needs_second_review"}, {"review": {}}):
            with self.subTest(update=update):
                path.write_text(json.dumps({**original, **update}), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    self.post("second", cap=1)


if __name__ == "__main__":
    unittest.main()
