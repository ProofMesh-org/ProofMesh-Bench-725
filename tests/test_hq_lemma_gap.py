"""Per-observation HQ triage does not change a card's scientific state."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "contracts/bench-1227"), str(ROOT / "tests")]

from _gateway_fixtures import _make_kb_repo
from _gateway_sync import is_forbidden_sync_path
from _hq_lemma_gap import ReceiptError, _journal, manage_lemma_gap
from _risk_audit import scan_kb_risk
from blackboard import BlackboardStore
from gateway import BlackboardGatewayServer, GatewayAuth
from mcp_server import Research1227App


class HQLemmaGapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.bb = BlackboardStore(_make_kb_repo(root / "kb"))
        self.hq = {"agent_id": "hq-reader", "scope": "full", "can_curate": True}
        self.tel = root / "events.jsonl"
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.tel)
        env = patch.dict(os.environ, PM1227_SINGLE_REVIEW_MODE="1")
        env.start()
        self.addCleanup(env.stop)

    def post(self, eid="draft-01", **kwargs):
        self.bb.post_card(entry_id=eid, author_id="writer", category="lemmas", goal="fixture",
                          findings="Two cases", barriers="Finite only", evidence=["finite data"], **kwargs)

    def review(self, eid="draft-01", reader="reviewer", decision="needs_revision",
               gap="The proof omits the lower endpoint.", **kwargs):
        return self.bb.review_draft(eid, reader, decision, "Checked both endpoints", lemma_gap=gap,
                                    model_id="local", verification_method="exact_check",
                                    evidence_summary="Left boundary included", **kwargs)

    def call(self, action, eid="draft-01", **kwargs):
        return manage_lemma_gap(self.bb, self.hq, {"action": action, "entry_id": eid, **kwargs})

    def request(self, eid="draft-01", index=0, reopen=False, disposition="awaiting_author_revision"):
        gap = self.call("inspect", eid)["gaps"][index]
        return {"entry_id": eid, "action": "reopen" if reopen else "acknowledge",
                "event_id": gap["event_id"], "binding": gap["binding"],
                "note": "Verified which boundary the author must still revise.",
                **({} if reopen else {"disposition": disposition})}

    def test_draft_is_still_returned_and_bounty_unchanged(self):
        bid = "bty-race-1"
        self.bb.claim_bounty(bid, "writer", "explorer", model_tier="S")
        self.post(bounty_id=bid)
        self.bb.release_bounty(bid, "writer")
        self.review()
        self.bb.claim_draft_review("draft-01", "peer")
        files = [self.bb._drafts_dir() / "draft-01.json", self.bb._bounties_path()]
        original = [f.read_bytes() for f in files]
        self.assertEqual(self.bb.overview()["hq_alert_count"], 1)
        result = manage_lemma_gap(self.bb, self.hq, self.request())
        self.assertEqual(result["verification_status"], "needs_revision")
        self.assertEqual([f.read_bytes() for f in files], original)
        draft = self.bb.list_drafts()["drafts"][0]
        self.assertTrue(draft["awaiting_author_revision"])
        self.assertEqual(draft["under_review_by"], "peer")
        self.assertFalse(draft["needs_hq_review"])
        self.assertEqual(self.bb.overview()["draft_backlog"]["awaiting_author_count"], 1)
        self.assertEqual(self.bb.overview()["hq_alert_count"], 0)
        self.assertEqual(self.bb.overview()["acknowledged_lemma_gap_count"], 1)
        self.assertTrue(self.bb.get_draft("draft-01")["draft"]["needs_hq_review"])
        self.assertFalse(self.bb.get_draft("draft-01")["hq_alert_status"]["needs_hq_review"])
        self.assertTrue(is_forbidden_sync_path(_journal(self.bb, "draft-01").relative_to(self.bb.root).as_posix()))
        self.bb.claim_draft_review("draft-01", "peer", ttl_minutes=0)
        self.assertEqual(self.bb.overview()["hq_alert_count"], 0)

    def test_accepted_metadata_only_is_independent_of_risk_and_eligibility(self):
        self.post()
        self.review(decision="accepted", gap="Only the citations need a correction.")
        path = self.bb._find_formal_path("draft-01")
        before = path.read_bytes()
        risk = scan_kb_risk(self.bb.root, sample_size=20, seed=7)
        with self.assertRaises(ValueError):
            manage_lemma_gap(self.bb, self.hq, self.request())
        manage_lemma_gap(self.bb, self.hq, self.request(disposition="metadata_only"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.bb.get_card("draft-01")["card"]["trust_state"], "reviewed")
        self.assertFalse(self.bb.get_card("draft-01")["hq_alert_status"]["needs_hq_review"])
        self.assertEqual(self.bb.overview()["hq_alert_count"], 0)
        self.assertEqual(risk["resolution_summary"], scan_kb_risk(self.bb.root)["resolution_summary"])
        self.assertFalse((self.bb.root / "blackboard/risk_resolutions.json").exists())
        self.review(reader="reader-new", decision="accepted", allow_post_promotion_append=True)
        self.assertEqual(self.bb.overview()["hq_alert_count"], 1)
        self.assertEqual(self.bb.overview()["acknowledged_lemma_gap_count"], 1)

    def test_identical_second_review_has_own_id_reopen_and_append_only_history(self):
        with patch.object(self.bb, "_now_iso", return_value="2027-01-01T01:02:03Z"):
            self.post()
            self.review()
            old = self.request()
            self.review()
        with self.assertRaises(RuntimeError):
            manage_lemma_gap(self.bb, self.hq, old)
        ids = [g["event_id"] for g in self.bb.overview()["hq_alerts"]]
        self.assertEqual(len(set(ids)), 2)
        first = self.request()
        one = manage_lemma_gap(self.bb, self.hq, first)
        self.assertEqual([r["event_id"] for r in self.bb.overview()["hq_alerts"]], ids[1:])
        with self.assertRaises(RuntimeError):
            manage_lemma_gap(self.bb, self.hq, first)
        manage_lemma_gap(self.bb, self.hq, self.request(index=1))
        self.assertEqual(self.bb.overview()["hq_alert_count"], 0)
        manage_lemma_gap(self.bb, self.hq, self.request(reopen=True))
        self.assertEqual([r["event_id"] for r in self.bb.overview()["hq_alerts"]], ids[:1])
        history = self.call("history")["history"]
        self.assertEqual([r["action"] for r in history], ["acknowledge", "acknowledge", "reopen"])
        self.assertEqual(history[0], one["receipt"])
        self.assertEqual(history[-1]["previous"], history[1]["receipt_id"])

    def test_other_objections_never_disappear(self):
        self.post()
        self.review(counterexample_ref="finite witness #1")
        self.assertCountEqual([r["reason"] for r in self.bb.overview()["hq_alerts"]],
                              ["lemma_gap", "counterexample_ref"])
        manage_lemma_gap(self.bb, self.hq, self.request())
        self.assertEqual([r["reason"] for r in self.bb.overview()["hq_alerts"]], ["counterexample_ref"])

    def test_replaced_draft_retains_old_hq_history_but_never_applies_it_to_new_version(self):
        self.post()
        self.review()
        manage_lemma_gap(self.bb, self.hq, self.request())
        old = self.request(reopen=True)
        self.post("draft-02", revises="draft-01")
        self.assertEqual(len(self.call("history")["history"]), 1)
        with self.assertRaises(FileNotFoundError):
            manage_lemma_gap(self.bb, self.hq, old)
        self.assertEqual(self.call("inspect", "draft-02")["gaps"], [])
        self.assertEqual(len(self.bb.get_draft("draft-02")["draft"]["previous_review_history"]), 1)
        self.review("draft-02")
        self.assertEqual(self.bb.overview()["hq_alerts"][0]["entry_id"], "draft-02")

    def test_mutation_and_corrupt_receipts_are_visible(self):
        self.post()
        self.review()
        manage_lemma_gap(self.bb, self.hq, self.request())
        p = self.bb._drafts_dir() / "draft-01.json"
        original = p.read_bytes()
        data = json.loads(original)
        data["findings"] = "Version with a new claim"
        p.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.bb.overview()["hq_alert_count"], 1)
        p.write_bytes(original)
        path = _journal(self.bb, "draft-01")
        content = json.loads(path.read_bytes())
        content[0]["note"] = "edited after the fact"
        path.write_text(json.dumps(content), encoding="utf-8")
        self.assertEqual(self.bb.overview()["hq_alert_count"], 1)
        self.assertIsNone(self.bb.overview()["hq_alerts"][0]["event_id"])

    def test_racing_hq_requests_commit_once(self):
        self.post()
        self.review()
        args = self.request()
        def submit(_):
            try:
                return manage_lemma_gap(self.bb, self.hq, args)["ok"]
            except RuntimeError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(submit, [0, 1])), [True, False])
        self.assertEqual(len(self.call("history")["history"]), 1)

    def test_confirmation_tracks_author_and_bounty_generation(self):
        self.bb.claim_bounty("bty-race-1", "writer", "explorer", model_tier="S")
        self.post(bounty_id="bty-race-1")
        self.review()
        initial = self.call("inspect")
        stale = self.request()
        path = self.bb._drafts_dir() / "draft-01.json"
        altered = json.loads(path.read_bytes())
        altered["claim_generation"] += 1
        path.write_text(json.dumps(altered), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            manage_lemma_gap(self.bb, self.hq, stale)
        self.assertEqual(self.call("history")["history"], [])
        current = self.call("inspect")
        self.assertNotEqual(initial["revision_sha256"], current["revision_sha256"])
        self.assertEqual(current["source"]["author_id"], "writer")
        self.assertEqual(current["source"]["claim_generation"], altered["claim_generation"])
        result = manage_lemma_gap(self.bb, self.hq, self.request())
        receipt = result["receipt"]
        self.assertEqual(receipt["source"], current["source"])
        self.assertEqual(receipt["revision_sha256"], current["revision_sha256"])
        self.assertEqual(receipt, self.call("history")["history"][-1])

    def test_changed_submission_time_stops_awaiting_author_confirmation(self):
        with patch.object(self.bb, "_now_iso", return_value="2027-01-01T01:02:03Z"):
            self.post()
            self.review()
        path = self.bb._drafts_dir() / "draft-01.json"
        doc = json.loads(path.read_bytes())
        doc["updated_at"] = "2027-01-01T01:02:04Z"
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertFalse(self.bb.list_drafts()["drafts"][0]["awaiting_author_revision"])
        with self.assertRaises(RuntimeError):
            manage_lemma_gap(self.bb, self.hq, self.request())
        self.assertTrue(self.call("inspect")["gaps"][0]["pending"])
        self.assertEqual(self.call("history")["history"], [])

    def test_mismatched_author_and_review_remain_visible(self):
        self.post()
        self.review()
        path = self.bb._drafts_dir() / "draft-01.json"
        doc = json.loads(path.read_bytes())
        doc["review_history"][0]["author_id"] = "other-author"
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.bb.overview()["hq_alert_count"], 1)
        self.assertIsNone(self.bb.overview()["hq_alerts"][0]["event_id"])
        with self.assertRaises(ReceiptError):
            self.call("inspect")
        self.assertEqual(self.call("history")["history"], [])

    def test_invalid_original_decision_identity_or_evidence_cannot_be_acknowledged(self):
        self.post()
        self.review(decision="accepted")
        path = self.bb._find_formal_path("draft-01")
        old = path.read_bytes()
        for key, value in (
            ("reviewer_id", "    "), ("reviewer_id", "trailing "), ("author_id", ""),
            ("decision", None), ("decision", "unclassified"), ("verification_method", "unknown"),
            ("model_id", ""), ("evidence_summary", "LGTM"),
        ):
            with self.subTest(key=key, value=value):
                doc = json.loads(old)
                doc["review_history"][0][key] = value
                path.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(ReceiptError):
                    self.call("inspect")
                self.assertEqual(self.bb.overview()["hq_alert_count"], 1)
                self.assertEqual(self.call("history")["history"], [])
        doc = json.loads(old)
        doc["verification_status"] = "verified"
        path.write_text(json.dumps(doc), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            manage_lemma_gap(self.bb, self.hq, self.request(disposition="addressed"))
        self.assertEqual(self.call("history")["history"], [])

    def test_http_scope_actor_binding_freshness_and_monitor(self):
        self.post()
        self.review()
        auth = GatewayAuth({
            "fixture-hq": self.hq,
            "fixture-alt": dict(self.hq, agent_id="other-hq"),
            "fixture-author": dict(self.hq, agent_id="writer"),
            "fixture-narrow": dict(self.hq, agent_id="limited", scope="reviewer"),
            "fixture-peer": {"agent_id": "peer", "scope": "full", "can_review": True},
        })
        # Exercise the real request dispatch and parser with in-memory streams, no listener.
        class InMemoryServer:
            request_queue_size = 5

            def __init__(self, address, handler):
                self.RequestHandlerClass = handler

        with patch("gateway.ThreadingHTTPServer", InMemoryServer), \
                patch.object(BlackboardGatewayServer, "_raise_nofile_soft_limit"), \
                patch.dict(os.environ, PM1227_SNAPSHOT_MIN_REFRESH_SECS="90"):
            gateway = BlackboardGatewayServer(self.app, auth=auth, snapshot_cache_ttl_secs=90)

        def _http_json(path, method="GET", headers=None, body=None):
            raw = json.dumps(body).encode() if body is not None else b""
            payload = (f"{method} {path} HTTP/1.1\r\nHost: local\r\nConnection: close\r\n"
                       f"Content-Length: {len(raw)}\r\n")
            payload += "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
            reader = io.BytesIO((payload + "\r\n").encode() + raw)
            writer = io.BytesIO()
            handler = gateway._httpd.RequestHandlerClass
            h = handler.__new__(handler)
            h.client_address = ("127.0.0.1", 1)
            h.rfile, h.wfile, h.server = reader, writer, gateway._httpd
            h.handle()
            status, content = writer.getvalue().split(b"\r\n\r\n", 1)
            return int(status.split()[1]), json.loads(content)

        base = ""

        def invoke(body, name="fixture-hq"):
            headers = {"Authorization": "Bearer " + name} if name else {}
            return _http_json(base + "/admin/lemma-gap", method="POST", headers=headers, body=body)

        inspect = {"action": "inspect", "entry_id": "draft-01"}
        self.assertEqual(invoke(inspect, None)[0], 401)
        for name in ("fixture-peer", "fixture-narrow"):
            self.assertEqual(invoke(inspect, name)[0], 403)
        self.assertEqual(invoke(dict(inspect, entry_id="missing-id"))[0], 404)
        self.assertEqual(invoke(dict(inspect, actor_id="spoofed"))[0], 400)
        self.assertEqual(invoke(dict(inspect, items=[]))[0], 400)
        self.assertEqual(invoke(inspect)[1]["gaps"], self.call("inspect")["gaps"])
        request = self.request()
        for invalid in ({"note": ""}, {"note": "TODO, TODO, TODO"}, {"disposition": "metadata_only"},
                        {"actor_id": "spoofed"}):
            self.assertEqual(invoke(dict(request, **invalid))[0], 400)
        self.assertEqual(invoke(request, "fixture-author")[0], 403)
        self.assertEqual(invoke(request, "fixture-alt")[0], 409)
        self.assertEqual(_http_json(base + "/api/probe")[1]["math_progress"]["hq_alert_count"], 1)
        self.assertEqual(_http_json(base + "/api/blackboard")[1]["overview"]["hq_alert_count"], 1)
        self.assertEqual(invoke(request)[0], 200)
        self.assertEqual(invoke(request)[0], 409)
        self.assertEqual(_http_json(base + "/api/probe")[1]["math_progress"]["hq_alert_count"], 0)
        public = _http_json(base + "/api/blackboard")[1]
        self.assertEqual(public["overview"]["hq_alert_count"], 0)
        self.assertNotIn(request["note"], json.dumps(public))
        self.assertNotIn(request["note"], self.tel.read_text(encoding="utf-8"))
        self.assertEqual(invoke(self.request(reopen=True))[0], 200)
        self.assertEqual(_http_json(base + "/api/blackboard")[1]["overview"]["hq_alert_count"], 1)
        _journal(self.bb, "draft-01").write_text("bad journal", encoding="utf-8")
        self.assertEqual(invoke(inspect)[0], 503)


if __name__ == "__main__":
    unittest.main()
