"""Unit tests for contracts/pm-bridge/client.py using a local mock HTTP server."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "contracts" / "pm-bridge"))
import client as pm_bridge  # noqa: E402


class _MockPMState:
    def __init__(self) -> None:
        self.deliveries: dict[tuple[str, str, str], dict] = {}
        self.reviewed: list[dict] = []
        self.drop_next_delivery_response = False
        self.redirect_target_hit = False


def _make_handler(state: _MockPMState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/api/v4/projects":
                self._send_json(200, {"items": [{"project_id": "alpha", "visibility": "private"}], "next_after": None})
            elif parsed.path == "/api/v4/projects/alpha/work":
                self._send_json(200, {"items": [{"work_id": "w1", "status": "OPEN", "work_version": 1, "lease_epoch": 0}], "next_after": None})
            elif parsed.path == "/api/v4/projects/redirect-test":
                self.send_response(302)
                self.send_header("Location", "/stolen")
                self.end_headers()
            elif parsed.path == "/stolen":
                state.redirect_target_hit = True
                self._send_json(200, {"stolen": True})
            elif parsed.path == "/api/v4/projects/oversized-test":
                blob = b"x" * (pm_bridge.MAX_RESPONSE_BYTES + 128)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
            elif parsed.path == "/api/v4/projects/error-secret-test":
                self._send_json(500, {"error": "boom", "leak": "pmt_live123 pm_web_abc tok-secret-999 pmt_abc/def=123"})
            else:
                self._send_json(404, {"error": "project_resource_not_found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            path = urlparse(self.path).path

            if path == "/api/v4/projects/alpha/work/w1/claim":
                self._send_json(200, {
                    "project_id": "alpha",
                    "work_id": "w1",
                    "work_version": body["work_version"],
                    "lease_epoch": body["expected_epoch"] + 1,
                    "holder_id": "author-1",
                })
                return

            if path == "/api/v4/projects/alpha/work/w1/deliveries" or path == "/api/v4/projects/proj%3Aads/work/w%3A1/deliveries":
                proj_key = "proj:ads" if "proj%3Aads" in path else "alpha"
                work_key = "w:1" if "w%3A1" in path else "w1"
                key = (proj_key, work_key, body["request_id"])
                if key in state.deliveries:
                    prev_body, prev_receipt = state.deliveries[key]
                    if prev_body != body:
                        self._send_json(409, {"error": "request_id_conflict"})
                        return
                    self._send_json(200, prev_receipt)
                    return
                content_sha = hashlib.sha256(body["content"].encode("utf-8")).hexdigest()
                receipt = {
                    "project_id": proj_key,
                    "work_id": work_key,
                    "delivery_id": "del-1",
                    "version": body["work_version"],
                    "request_id": body["request_id"],
                    "content_sha256": content_sha,
                }
                state.deliveries[key] = (body, receipt)
                if state.drop_next_delivery_response:
                    state.drop_next_delivery_response = False
                    self.connection.close()
                    return
                self._send_json(200, receipt)
                return

            if path == "/api/v4/projects/alpha/work/w-nosha/deliveries":
                self._send_json(200, {
                    "project_id": "alpha",
                    "work_id": "w-nosha",
                    "delivery_id": "del-nosha",
                    "version": body["work_version"],
                    "request_id": body["request_id"],
                })
                return

            if path == "/api/v4/projects/alpha/deliveries/del-1/review":
                state.reviewed.append(body)
                self._send_json(200, {
                    "delivery_id": "del-1",
                    "version": body["version"],
                    "review_status": body["decision"],
                    "reviewer_id": "plan-2",
                })
                return

            self._send_json(404, {"error": "project_route_not_found"})

    return Handler


class PMBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _MockPMState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_dry_run_makes_no_network_call(self) -> None:
        c = pm_bridge.PMBridgeClient(base_url="http://127.0.0.1:1", dry_run=True)
        res = c.list_work("alpha", claimable=True)
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["method"], "GET")
        self.assertIn("claimable=true", res["url"])

    def test_full_claim_outbox_replay_and_review_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            c = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-1", outbox_dir=Path(td))
            works = c.list_work("alpha", claimable=True)
            self.assertEqual(works["items"][0]["work_id"], "w1")
            lease = c.claim_work("alpha", "w1", work_version=1, expected_epoch=0)
            self.assertEqual(lease["lease_epoch"], 1)

            cfg_sha = "a" * 64
            rec = c.prepare_delivery(
                project_id="alpha",
                work_id="w1",
                work_version=1,
                lease_epoch=1,
                request_id="req-100",
                kind="probe_report",
                config_sha256=cfg_sha,
                evidence_level="numerical",
                content_text='{"ok":true}',
            )
            # Simulate dropped response on first send; replay must reuse same request_id.
            self.state.drop_next_delivery_response = True
            with self.assertRaises(pm_bridge.BridgeError):
                c.submit_delivery(rec)

            receipt = c.submit_delivery(rec)
            self.assertEqual(receipt["delivery_id"], "del-1")
            self.assertEqual(receipt["content_sha256"], rec["expected_content_sha256"])

            # Mutating payload under the same request_id fails closed locally.
            with self.assertRaises(pm_bridge.BridgeError) as ctx:
                c.prepare_delivery(
                    project_id="alpha",
                    work_id="w1",
                    work_version=1,
                    lease_epoch=1,
                    request_id="req-100",
                    kind="probe_report",
                    config_sha256=cfg_sha,
                    evidence_level="numerical",
                    content_text='{"ok":false}',
                )
            self.assertEqual(ctx.exception.error_code, "request_id_conflict")

            # Self-review rejected before hitting server.
            with self.assertRaises(pm_bridge.BridgeError) as ctx2:
                c.review_delivery(
                    project_id="alpha",
                    delivery_id="del-1",
                    version=1,
                    decision="accepted",
                    note="self",
                    reviewer_id="author-1",
                    author_id="author-1",
                )
            self.assertEqual(ctx2.exception.error_code, "self_review_forbidden")

            rev = c.review_delivery(
                project_id="alpha",
                delivery_id="del-1",
                version=1,
                decision="accepted",
                note="verified numerical record",
                reviewer_id="plan-2",
                author_id="author-1",
            )
            self.assertEqual(rev["review_status"], "accepted")

    def test_rejects_oversized_delivery_content(self) -> None:
        c = pm_bridge.PMBridgeClient(base_url=self.base_url, dry_run=True)
        with self.assertRaises(pm_bridge.BridgeError):
            c.prepare_delivery(
                project_id="alpha",
                work_id="w1",
                work_version=1,
                lease_epoch=1,
                request_id="req-big",
                kind="probe_report",
                config_sha256="b" * 64,
                evidence_level="numerical",
                content_text="x" * (pm_bridge.MAX_DELIVERY_CONTENT_BYTES + 1),
            )

    def test_base_url_ssrf_scheme_cleartext_and_userinfo_rejected(self) -> None:
        for bad_url in (
            "file:///etc/passwd",
            "ftp://example.com",
            "data:text/plain,hello",
            "http://example.com",
            "http://169.254.169.254",
            "https://user:pass@example.com",
            "https://example.com?x=1",
            "https://example.com?",
            "https://example.com#",
            "https://example.com\r\nX-Injected: 1",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(pm_bridge.BridgeError) as ctx:
                    pm_bridge.PMBridgeClient(base_url=bad_url, token="pmt_abc")
                self.assertEqual(ctx.exception.error_code, "invalid_base_url")

        # Valid https and loopback http are accepted.
        for ok_url in ("https://proofmesh.example.org", "http://127.0.0.1:8080", "http://localhost:8080", "http://[::1]:8080"):
            c = pm_bridge.PMBridgeClient(base_url=ok_url, dry_run=True)
            self.assertEqual(c.base_url, ok_url)

    def test_token_repr_hidden_and_crlf_rejected(self) -> None:
        c = pm_bridge.PMBridgeClient(base_url=self.base_url, token="pmt_super_secret_token")
        self.assertNotIn("pmt_super_secret_token", repr(c))
        for bad_tok in ("", "tok\r\nX-Evil: 1", "tok\nnext", "tok with space"):
            with self.assertRaises(pm_bridge.BridgeError) as ctx:
                pm_bridge.PMBridgeClient(base_url=self.base_url, token=bad_tok)
            self.assertEqual(ctx.exception.error_code, "invalid_token")

    def test_redirect_blocked_ambient_proxy_ignored_oom_capped_and_errors_redacted(self) -> None:
        import os

        old_proxy = os.environ.get("HTTP_PROXY")
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        try:
            c = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-secret-999")
            # Ambient HTTP_PROXY must be ignored so normal loopback GET still succeeds.
            projects = c.list_projects()
            self.assertIn("items", projects)

            # 302 redirect must be rejected without following to /stolen.
            with self.assertRaises(pm_bridge.BridgeError) as rctx:
                c.get_project("redirect-test")
            self.assertEqual(rctx.exception.error_code, "redirect_forbidden")
            self.assertEqual(rctx.exception.status_code, 302)
            self.assertFalse(self.state.redirect_target_hit)

            # Oversized response must fail closed before OOM.
            with self.assertRaises(pm_bridge.BridgeError) as octx:
                c.get_project("oversized-test")
            self.assertEqual(octx.exception.error_code, "response_too_large")

            # Error bodies must redact tokens (including base64-like +/= suffixes).
            with self.assertRaises(pm_bridge.BridgeError) as ectx:
                c.get_project("error-secret-test")
            msg = str(ectx.exception)
            self.assertNotIn("pmt_live123", msg)
            self.assertNotIn("pm_web_abc", msg)
            self.assertNotIn("tok-secret-999", msg)
            self.assertNotIn("pmt_abc/def=123", msg)
            self.assertNotIn("def=123", msg)
            self.assertIn("[REDACTED]", msg)

            # Exact token redaction runs before regex so non-regex token with +/= never leaks suffixes.
            self.assertEqual(
                pm_bridge._redact_secrets("err pmt_abc/def=123+xyz tail", token="pmt_abc/def=123+xyz"),
                "err [REDACTED] tail",
            )
        finally:
            if old_proxy is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = old_proxy

    def test_submit_delivery_validates_record_ids_and_requires_receipt_sha256(self) -> None:
        c = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-1")
        # Shared canonical protocol ID vector (C-038): allow Host ':', reject '..' & trailing '\n'.
        for valid_id in ("alpha", "lab725:holdout-check", "lean4:l1-glue", "v0.1.0", "proj:2026", "proj:ads"):
            self.assertTrue(pm_bridge.is_valid_protocol_identifier(valid_id), valid_id)
        for bad_id in ("", ".", "..", "a..b", ".dot", "-dash", "_under", "../escape", "a/b", "alpha\n", "a" * 129):
            self.assertFalse(pm_bridge.is_valid_protocol_identifier(bad_id), repr(bad_id))
            bad_rec = {
                "project_id": bad_id,
                "work_id": "w1",
                "request_id": "req-1",
                "expected_content_sha256": "a" * 64,
                "payload": {},
            }
            with self.assertRaises(pm_bridge.BridgeError):
                c.submit_delivery(bad_rec)
        self.assertIsNone(pm_bridge.SHA256_RE.match(("a" * 64) + "\n"))
        self.assertIsNone(pm_bridge.ID_RE.match("alpha\n"))

        # Colon-containing IDs ('proj:ads', 'w:1') percent-encode URLs & use hashed outbox filenames.
        with tempfile.TemporaryDirectory() as td:
            c_colon = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-1", outbox_dir=Path(td))
            rec_colon = c_colon.prepare_delivery(
                project_id="proj:ads",
                work_id="w:1",
                work_version=1,
                lease_epoch=1,
                request_id="req:colon-1",
                kind="probe_report",
                config_sha256="d" * 64,
                evidence_level="numerical",
                content_text='{"ok":true}',
            )
            outbox_files = list(Path(td).iterdir())
            self.assertEqual(len(outbox_files), 1)
            self.assertNotIn(":", outbox_files[0].name)
            self.assertRegex(outbox_files[0].name, r"\A[0-9a-f]{64}\.json\Z")
            receipt_colon = c_colon.submit_delivery(rec_colon)
            self.assertEqual(receipt_colon["project_id"], "proj:ads")
            self.assertEqual(receipt_colon["work_id"], "w:1")

            # Legacy outbox filename fallback still loads & enforces conflict protection.
            legacy_rec = {
                "schema_version": 1,
                "state": "prepared",
                "project_id": "alpha",
                "work_id": "w1",
                "request_id": "req-legacy",
                "expected_content_sha256": hashlib.sha256(b'{"legacy":true}\n').hexdigest(),
                "payload": {
                    "work_version": 1,
                    "lease_epoch": 1,
                    "request_id": "req-legacy",
                    "kind": "probe_report",
                    "input_fingerprint": "sha256:" + ("e" * 64),
                    "config_sha256": "e" * 64,
                    "evidence_level": "numerical",
                    "content": '{"legacy":true}\n',
                },
                "receipt": None,
            }
            (Path(td) / "alpha__w1__req-legacy.json").write_text(json.dumps(legacy_rec), encoding="utf-8")
            reloaded = c_colon.prepare_delivery(
                project_id="alpha",
                work_id="w1",
                work_version=1,
                lease_epoch=1,
                request_id="req-legacy",
                kind="probe_report",
                config_sha256="e" * 64,
                evidence_level="numerical",
                content_text='{"legacy":true}',
            )
            self.assertEqual(reloaded["payload"], legacy_rec["payload"])

        # Receipt omitting content_sha256 must be rejected.
        rec = c.prepare_delivery(
            project_id="alpha",
            work_id="w-nosha",
            work_version=1,
            lease_epoch=1,
            request_id="req-nosha",
            kind="probe_report",
            config_sha256="c" * 64,
            evidence_level="numerical",
            content_text='{"ok":true}',
        )
        with self.assertRaises(pm_bridge.BridgeError) as ctx:
            c.submit_delivery(rec)
        self.assertEqual(ctx.exception.error_code, "receipt_mismatch")


if __name__ == "__main__":
    unittest.main()
