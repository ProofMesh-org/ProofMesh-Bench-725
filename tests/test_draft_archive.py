"""Independent local HQ archive tests with a temporary blackboard and synthetic identities."""
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS), str(TESTS.parent / "contracts" / "bench-1227")]
from _blackboard_drafts import manage_archive
from _gateway_fixtures import _http_json, _make_kb_repo
from _gateway_sync import is_forbidden_sync_path
from blackboard import BlackboardStore
from gateway import BlackboardGatewayServer, GatewayAuth
from mcp_server import Research1227App


HQ = {"agent_id": "editor", "scope": "full", "can_curate": True}
NOTE = "The replacement correctly distinguishes equality from the open interval."
EVIDENCE = dict(model_id="fixture", verification_method="case split", evidence_summary="Check endpoints")


class DraftArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bb = BlackboardStore(_make_kb_repo(self.root))
        for eid, text in [("old-id", "Positive at equality"), ("new-id", "Replaces old-id, zero at equality")]:
            self.bb.post_card(entry_id=eid, category="lemmas", author_id="writer", goal="Endpoints",
                              findings=text, barriers="Other cases", evidence=["Endpoint formula"],
                              depends_on=["lem-base"])
            if eid == "old-id":
                self.bb.review_draft(eid, "first-reviewer", "needs_revision", "Check equality",
                                     lemma_gap="Endpoint is zero", **EVIDENCE)
            else:
                self.bb.review_draft(eid, "second-reviewer", "accepted", "Checked all cases", **EVIDENCE)
        self.old = self.bb._drafts_dir() / "old-id.json"
        self.new = self.bb._find_formal_path("new-id")
        self.record = self.old.with_suffix(".hq-archive")

    def act(self, action, **kwargs):
        return manage_archive(self.bb, HQ, dict(entry_id="old-id", action=action, **kwargs))

    def archive(self, sid="new-id"):
        preview = self.act("preview", successor_id=sid)
        return self.act("archive", successor_id=sid, binding=preview["binding"], note=NOTE)["event"]

    def test_return_preserves_hq_warning_until_explicit_supersession_and_reopens(self):
        before = {p: p.read_bytes() for p in (self.old, self.new, self.bb._bounties_path())}
        total = self.bb.overview()["total_formal_cards"]
        self.assertEqual(self.archive(None)["state"], "returned")
        self.assertEqual(self.bb.overview()["hq_alert_count"], 1)
        self.assertEqual(self.bb.list_drafts()["total"], 0)
        self.assertEqual(self.bb.list_drafts()["archived_total"], 1)
        self.assertEqual(self.bb._draft_count(), 0)
        event = self.archive()
        self.assertEqual(event["actor_id"], "editor")
        self.assertEqual(event["state"], "superseded")
        ov = self.bb.overview()
        self.assertEqual((ov["hq_alert_count"], ov["original_hq_alert_count"]), (0, 1))
        self.assertEqual(ov["archived_hq_alerts"][0]["successor_id"], "new-id")
        self.assertEqual(ov["total_formal_cards"], total)
        self.assertTrue(is_forbidden_sync_path(self.record.relative_to(self.root).as_posix()))
        result = self.bb.get_draft("old-id")
        self.assertEqual(result["draft"]["hq_reason"], "lemma_gap")
        self.assertEqual(result["draft"]["verification_status"], "needs_revision")
        self.assertNotIn("note", result["archive"])
        with self.assertRaises(RuntimeError):
            self.bb.review_draft("old-id", "third", "accepted", "Wrong version", **EVIDENCE)
        self.act("reopen", binding=event["receipt_id"], note="Reassess the exact endpoints")
        self.assertEqual(self.bb.overview()["hq_alert_count"], 1)
        self.assertEqual(self.bb._draft_count(), 1)
        self.assertEqual([r["state"] for r in self.act("history")["history"]],
                         ["returned", "superseded", "reopened"])
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))

    def test_stale_preview_and_changing_evidence(self):
        binding = self.act("preview", successor_id="new-id")["binding"]
        self.new.write_bytes(self.new.read_bytes() + b" ")
        with self.assertRaises(RuntimeError):
            self.act("archive", successor_id="new-id", binding=binding, note=NOTE)
        self.archive()
        for file in (self.old, self.new, self.record):
            before = file.read_bytes()
            file.write_bytes(before + (b" " if file != self.record else b"broken"))
            self.assertEqual(self.bb.overview()["hq_alert_count"], 1)
            self.assertEqual(self.bb.list_drafts()["total"], 1)
            file.write_bytes(before)

    def test_reject_dangling_links_prefixes_unreviewed_or_stale_successors(self):
        good = json.loads(self.new.read_bytes())
        for change in ({"author_id": "other"}, {"category": "tools"}, {"bounty_id": "bty-other"},
                       {"review_history": []}, {"verification_status": "draft"}, {"trust_state": "refuted"},
                       {"findings": "Replaces old-id-v2"}, {"findings": "This cites old-id as a source"},
                       {"needs_recheck": True}, {"hq_reason": "lemma_gap"},
                       {"submitted_at": "2000-01-01T00:00:00Z"}, {"depends_on": ["missing"]},
                       {"supersedes": ["old-id"]}):
            with self.subTest(change=change):
                self.new.write_text(json.dumps({**good, **change}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.archive()
        self.assertFalse(self.record.exists())

    def test_return_rejects_disputes_unsupported_decisions_and_missing_evidence(self):
        good = json.loads(self.old.read_bytes())
        for update in ({"hq_reason": "cross_family_dispute"}, {"hq_reason": "counterexample_ref"},
                       {"review_history": []}, {"verification_status": "needs_second_review"},
                       {"verification_status": "disputed"}, {"trust_state": "reviewed"}):
            with self.subTest(update=update):
                self.old.write_text(json.dumps({**good, **update}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.archive(None)
        self.assertFalse(self.record.exists())

    def test_old_preview_cannot_be_reused_after_reopening(self):
        args = {"successor_id": "new-id"}
        binding = self.act("preview", **args)["binding"]
        with self.assertRaises(ValueError):
            self.act("archive", **args, binding=binding, note="LGTM")
        with self.assertRaises(RuntimeError):
            manage_archive(self.bb, dict(HQ, agent_id="another-editor"),
                           dict(action="archive", entry_id="old-id", **args, binding=binding, note=NOTE))
        event = self.archive()
        self.act("reopen", binding=event["receipt_id"], note="Reassess the exact endpoints")
        with self.assertRaises(RuntimeError):
            self.act("archive", **args, binding=binding, note=NOTE)

    def test_concurrent_confirmation_is_serialized(self):
        binding = self.act("preview", successor_id="new-id")["binding"]

        def confirm(_):
            try:
                return self.act("archive", successor_id="new-id", binding=binding, note=NOTE)["ok"]
            except RuntimeError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(confirm, range(2))), 1)
        self.assertEqual(len(self.act("history")["history"]), 1)

    def test_archive_during_unlocked_lean_check_blocks_late_promotion(self):
        doc = json.loads(self.old.read_bytes())
        doc["target_statement"] = "True"
        self.old.write_text(json.dumps(doc), encoding="utf-8")
        started, resume = Event(), Event()

        def verify(*args, **kwargs):
            started.set()
            self.assertTrue(resume.wait(8))
            return dict(status="kernel_checked", target_matched=True, axioms=[], exit_code=0)

        with patch.dict(os.environ, PM1227_SINGLE_REVIEW_MODE="1", PM1227_DISABLE_LEAN_VERIFIED="0"), \
                patch.object(self.bb, "_run_lean_verify", side_effect=verify), ThreadPoolExecutor(1) as pool:
            late = pool.submit(self.bb.review_draft, "old-id", "third", "accepted", "Check old body",
                               lean_source="theorem exampleA : True := trivial", lean_declaration="exampleA",
                               **EVIDENCE)
            try:
                self.assertTrue(started.wait(5))
                self.archive()
            finally:
                resume.set()
            with self.assertRaisesRegex(RuntimeError, "归档"):
                late.result(timeout=5)
        self.assertIsNone(self.bb._find_formal_path("old-id"))
        self.assertTrue(self.old.is_file())

    def test_authenticated_admin_only_and_recusal(self):
        tokens = {who: dict(HQ, agent_id=who)
                  for who in ("writer", "first-reviewer", "second-reviewer", "editor")}
        tokens.update(reviewer={"agent_id": "reader", "can_review": True},
                      limited=dict(HQ, scope="draft_question"))
        app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        gw = BlackboardGatewayServer(app, port=0, auth=GatewayAuth(tokens), snapshot_cache_ttl_secs=60)
        gw.start_background()
        self.addCleanup(gw.shutdown)
        endpoint = "http://%s:%s/admin/draft-archive" % gw.server_address

        def request(who, **args):
            body = dict(entry_id="old-id", successor_id="new-id", action="preview")
            # An unauthorised request is rejected before reading the body.
            content = None if who in ("missing", "reviewer", "limited") else {**body, **args}
            return _http_json(endpoint, method="POST", body=content,
                              headers={"Authorization": f"Bearer {who}"})

        monitor = endpoint.replace("/admin/draft-archive", "/api/blackboard")
        self.assertEqual(_http_json(monitor)[1]["overview"]["hq_alert_count"], 1)
        self.assertEqual(request("missing")[0], 401)
        for who in ("writer", "first-reviewer", "second-reviewer", "reviewer", "limited"):
            self.assertEqual(request(who)[0], 403)
        self.assertEqual(request("editor", actor_id="other")[0], 400)
        status, result = request("editor")
        self.assertEqual(status, 200)
        self.assertFalse(self.record.exists())
        status, result = request("editor", action="archive", binding=result["binding"], note=NOTE)
        self.assertEqual(status, 200)
        self.assertEqual(result["event"]["actor_id"], "editor")
        code, public = _http_json(monitor)
        self.assertEqual(code, 200)
        self.assertEqual(public["overview"]["archived_hq_alert_count"], 1)
        self.assertEqual(public["overview"]["hq_alert_count"], 0)
        self.assertNotIn(NOTE, json.dumps(public))
        self.assertNotIn("actor_id", json.dumps(public["drafts"]))
        status, _ = request("editor", action="reopen", binding=result["event"]["receipt_id"],
                            note="Reassess the referenced correction before archiving")
        self.assertEqual(status, 200)
        self.assertEqual(_http_json(monitor)[1]["overview"]["hq_alert_count"], 1)


if __name__ == "__main__":
    unittest.main()
