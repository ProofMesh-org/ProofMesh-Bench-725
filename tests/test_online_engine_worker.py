"""单元测试：ProofMesh v4 联网引擎求解 Worker（#92，纯标准库双身份 Mock，0 skip）。"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.swarm.online_engine_worker import OnlineEngineWorker, redact_secrets


class _MockProofMeshState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tokens = {
            "pmt_prover_secret_123": "prover-alice",
            "pmt_reviewer_secret_456": "reviewer-bob",
        }
        self.works: dict[str, dict[str, Any]] = {
            "p1/w1": {"work_version": 1, "lease_epoch": 1, "owner": None},
        }
        self.deliveries: dict[str, dict[str, Any]] = {}
        self.by_request_id: dict[str, str] = {}
        self.fail_next_submit_503 = False
        self.submit_attempts: list[dict[str, Any]] = []


def _make_server(state: _MockProofMeshState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth(self) -> str | None:
            hdr = self.headers.get("Authorization", "")
            if not hdr.startswith("Bearer "):
                return None
            return state.tokens.get(hdr[7:].strip())

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

        def do_GET(self) -> None:  # noqa: N802
            actor = self._auth()
            if actor is None:
                self._send(401, {"error": "unauthorized"})
                return
            parts = self.path.split("?", 1)[0].strip("/").split("/")
            # /api/v4/projects/{pid}/deliveries/{did}
            if len(parts) == 6 and parts[:3] == ["api", "v4", "projects"] and parts[4] == "deliveries":
                did = parts[5]
                with state.lock:
                    d = state.deliveries.get(did)
                if d is None:
                    self._send(404, {"error": "not_found"})
                    return
                self._send(200, d)
                return
            self._send(404, {"error": "unknown_route"})

        def do_POST(self) -> None:  # noqa: N802
            actor = self._auth()
            if actor is None:
                self._send(401, {"error": "unauthorized"})
                return
            parts = self.path.split("?", 1)[0].strip("/").split("/")
            body = self._read_json()

            # claim
            if len(parts) == 7 and parts[:3] == ["api", "v4", "projects"] and parts[4] == "work" and parts[6] == "claim":
                key = f"{parts[3]}/{parts[5]}"
                with state.lock:
                    w = state.works.get(key)
                    if w is None:
                        self._send(404, {"error": "work_not_found"})
                        return
                    w["owner"] = actor
                    w["lease_epoch"] += 1
                    w["work_version"] += 1
                    resp = {"work_id": parts[5], "work_version": w["work_version"], "lease_epoch": w["lease_epoch"], "owner": actor}
                self._send(200, resp)
                return

            # submit delivery
            if len(parts) == 7 and parts[:3] == ["api", "v4", "projects"] and parts[4] == "work" and parts[6] == "deliveries":
                req_id = body.get("request_id", "")
                content = body.get("content", "")
                sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
                with state.lock:
                    state.submit_attempts.append({"request_id": req_id, "sha256": sha, "actor": actor})
                    if state.fail_next_submit_503:
                        state.fail_next_submit_503 = False
                        self._send(503, {"error": "temporarily_unavailable"})
                        return
                    existing_did = state.by_request_id.get(req_id)
                    if existing_did is not None:
                        prev = state.deliveries[existing_did]
                        if prev["content_sha256"] != sha:
                            self._send(409, {"error": "request_id_conflict"})
                            return
                        self._send(200, {"delivery_id": existing_did, "content_sha256": sha, "idempotent_replay": True})
                        return
                    did = f"del-{len(state.deliveries) + 1}"
                    state.by_request_id[req_id] = did
                    state.deliveries[did] = {
                        "delivery_id": did,
                        "project_id": parts[3],
                        "work_id": parts[5],
                        "author_id": actor,
                        "version": 1,
                        "content": content,
                        "content_sha256": sha,
                        "verification_status": "pending",
                        "reviews": [],
                    }
                self._send(201, {"delivery_id": did, "content_sha256": sha, "verification_status": "pending"})
                return

            # review delivery
            if len(parts) == 7 and parts[:3] == ["api", "v4", "projects"] and parts[4] == "deliveries" and parts[6] == "review":
                did = parts[5]
                with state.lock:
                    d = state.deliveries.get(did)
                    if d is None:
                        self._send(404, {"error": "delivery_not_found"})
                        return
                    if d["author_id"] == actor:
                        self._send(403, {"error": "self_review_forbidden"})
                        return
                    d["version"] += 1
                    d["reviews"].append({"reviewer_id": actor, "decision": body.get("decision"), "note": body.get("note")})
                    # 绝不自动晋升为 verified
                    resp = {"delivery_id": did, "decision": body.get("decision"), "verification_status": d["verification_status"], "version": d["version"]}
                self._send(200, resp)
                return

            self._send(404, {"error": "unknown_route"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


class OnlineEngineWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _MockProofMeshState()
        self.server, self.url = _make_server(self.state)
        self.td = tempfile.TemporaryDirectory(prefix="pm725-online-")
        self.outbox_a = Path(self.td.name) / "outbox_alice"
        self.outbox_b = Path(self.td.name) / "outbox_bob"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.td.cleanup()

    def test_full_claim_solve_deliver_and_peer_review_cycle(self) -> None:
        alice = OnlineEngineWorker(base_url=self.url, token="pmt_prover_secret_123", actor_id="prover-alice", outbox_dir=self.outbox_a)
        bob = OnlineEngineWorker(base_url=self.url, token="pmt_reviewer_secret_456", actor_id="reviewer-bob", outbox_dir=self.outbox_b)

        work_spec = {
            "goal": "4 ≤ N",
            "context": ["2 ≤ p", "2 ≤ q", "N = p + q", "0 ≤ k"],
            "masked_declarations": ["Secret.hidden_lemma"],
        }
        run = alice.run_once(
            project_id="p1", work_id="w1", work_version=1, expected_epoch=1,
            request_id="req-001", kind="bridge_candidate", work_spec=work_spec,
        )
        did = run["receipt"]["delivery_id"]
        sha = run["receipt"]["content_sha256"]
        self.assertEqual(run["receipt"]["verification_status"], "pending")

        # 同人自审被客户端拦截
        with self.assertRaises(alice.BridgeError) as ctx:
            alice.peer_review_delivery(project_id="p1", delivery_id=did, decision="accepted", note="self approve")
        self.assertEqual(ctx.exception.error_code, "self_review_forbidden")

        # 异人复核通过，但 verification_status 保持 pending（不越权）
        rev = bob.peer_review_delivery(
            project_id="p1", delivery_id=did, decision="accepted",
            note="独立复核通过 pmt_reviewer_secret_456", expected_content_sha256=sha,
        )
        self.assertEqual(rev["decision"], "accepted")
        self.assertEqual(rev["verification_status"], "pending")
        # 验证 Token 已从复核备注中脱敏
        self.assertNotIn("pmt_reviewer_secret_456", self.state.deliveries[did]["reviews"][0]["note"])

    def test_retry_503_reuses_request_id_and_409_stops(self) -> None:
        alice = OnlineEngineWorker(base_url=self.url, token="pmt_prover_secret_123", actor_id="prover-alice", outbox_dir=self.outbox_a)
        self.state.fail_next_submit_503 = True
        with self.assertRaises(alice.BridgeError) as ctx:
            alice.run_once(
                project_id="p1", work_id="w1", work_version=1, expected_epoch=1,
                request_id="req-retry-01", kind="bridge_candidate",
                work_spec={"goal": "a = c", "context": ["a = b", "b = c"]},
            )
        self.assertEqual(ctx.exception.status_code, 503)

        # 从 outbox 恢复重发，必须复用同一个 request_id 与 content_sha256
        resumed = alice.resume_outbox()
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0]["request_id"], "req-retry-01")
        self.assertEqual(len(self.state.submit_attempts), 2)
        self.assertEqual(self.state.submit_attempts[0]["request_id"], self.state.submit_attempts[1]["request_id"])
        self.assertEqual(self.state.submit_attempts[0]["sha256"], self.state.submit_attempts[1]["sha256"])

        # 409 request_id_conflict 必须立即停机抛错
        with self.assertRaises(alice.BridgeError) as conflict_ctx:
            alice.run_once(
                project_id="p1", work_id="w1", work_version=2, expected_epoch=2,
                request_id="req-retry-01", kind="bridge_candidate",
                work_spec={"goal": "x = y", "context": ["x = z", "z = y"]},
            )
        self.assertEqual(conflict_ctx.exception.error_code, "request_id_conflict")

    def test_oversized_payload_rejected_and_redact_works(self) -> None:
        alice = OnlineEngineWorker(
            base_url=self.url, token="pmt_prover_secret_123", actor_id="prover-alice",
            outbox_dir=self.outbox_a, solver_fn=lambda _: {"blob": "x" * 70_000},
        )
        with self.assertRaises(alice.BridgeError) as ctx:
            alice.run_once(
                project_id="p1", work_id="w1", work_version=1, expected_epoch=1,
                request_id="req-big", kind="bridge_candidate", work_spec={"goal": "True"},
            )
        self.assertEqual(ctx.exception.error_code, "payload_too_large")
        self.assertNotIn("pmt_prover_secret_123", redact_secrets("Bearer pmt_prover_secret_123"))
        self.assertNotIn("abc999", redact_secrets("https://example.com/api?token=abc999&x=1"))

    def test_config_sha256_binds_context_and_masks_and_review_fails_closed(self) -> None:
        from research.swarm.online_engine_worker import _compute_config_sha256

        s1 = _compute_config_sha256(project_id="p1", work_id="w1", kind="k", actor_id="a", work_spec={"goal": "G", "context": ["A"], "masked_declarations": ["M1"]})
        s2 = _compute_config_sha256(project_id="p1", work_id="w1", kind="k", actor_id="a", work_spec={"goal": "G", "context": ["B"], "masked_declarations": ["M1"]})
        s3 = _compute_config_sha256(project_id="p1", work_id="w1", kind="k", actor_id="a", work_spec={"goal": "G", "context": ["A"], "masked_declarations": ["M2"]})
        self.assertNotEqual(s1, s2)
        self.assertNotEqual(s1, s3)

        # 注入缺失 content / version 的交付物，确认 peer_review_delivery fail-closed
        with self.state.lock:
            self.state.deliveries["del-bad"] = {"delivery_id": "del-bad", "author_id": "prover-alice", "version": None, "content": None}
        bob = OnlineEngineWorker(base_url=self.url, token="pmt_reviewer_secret_456", actor_id="reviewer-bob", outbox_dir=self.outbox_b)
        with self.assertRaises(bob.BridgeError):
            bob.peer_review_delivery(project_id="p1", delivery_id="del-bad", decision="accepted", note="bad")


if __name__ == "__main__":
    unittest.main()
