"""T05 (request attribution, hit versions, cross-platform drafts) and T06 (monotonic clock, causal overlap, missing sources)."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
TESTS_DIR = REPO_ROOT / "tests"
for _p in (str(REPO_ROOT), str(BENCH_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _gateway_fixtures import _http_json, _make_kb_repo  # noqa: E402
from atlas_client import ResidentAtlasClient, query_atlas  # noqa: E402
from benchmarks.m4_relay import schema, telemetry  # noqa: E402
try:
    from benchmarks.m4_relay import replay_audit  # noqa: E402
except ModuleNotFoundError:
    replay_audit = None  # Windows lacks fcntl used by workspace.py
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class T05AttributionAndDraftsTests(unittest.TestCase):
    def test_request_id_propagates_to_main_and_atlas_logs_with_versions_and_drafts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_kb_repo(root / "kb")
            card_path = repo / "kb" / "v3" / "lemmas" / "lem-1.json"
            card_path.parent.mkdir(parents=True, exist_ok=True)
            card_bytes = b'{"id":"lem-1","trust_state":"verified","findings":"parity lemma"}\n'
            card_path.write_bytes(card_bytes)
            expected_sha = hashlib.sha256(card_bytes).hexdigest()

            bb = BlackboardStore(repo)
            bb.post_card(
                entry_id="draft-hit-1", category="handoffs", author_id="alice",
                goal="Parity draft note", findings="Found parity clue", barriers="Unverified",
            )
            tel_path = root / "telemetry.jsonl"
            audit_path = root / "atlas_audit.jsonl"

            class _StubAtlas(ResidentAtlasClient):
                def __init__(self, audit: Path, kb_root: Path) -> None:
                    self.audit_path = audit
                    self.kb_roots = [str(kb_root)]
                    self.relay_baton_id = None
                    self.relay_arm = None
                    self.relay_role = "atlas_query"
                    self.audit_write_error = None
                    import threading
                    self._audit_lock = threading.Lock()

                def _rpc(self, payload: dict) -> dict:
                    return {
                        "ok": True,
                        "retrieval_status": "direct_hits",
                        "hits": [{"doc_id": "lem-1", "source_path": "kb/v3/lemmas/lem-1.json"}],
                    }

            atlas = _StubAtlas(audit_path, repo / "kb" / "v3")
            app = Research1227App(
                atlas_client=atlas, kb_v3_root=repo / "kb" / "v3", blackboard=bb, telemetry_path=tel_path
            )
            auth = GatewayAuth({"tok-a": {"agent_id": "alice", "model_id": "gpt-5"}})
            gw = BlackboardGatewayServer(app, port=0, auth=auth)
            gw.start_background()
            base = "http://%s:%s" % gw.server_address
            try:
                import urllib.request
                req_body = json.dumps({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {
                        "name": "pm1227_atlas_query",
                        "arguments": {"query": "parity", "include_drafts": True, "limit": 5},
                    },
                }).encode("utf-8")
                req = urllib.request.Request(
                    f"{base}/mcp", data=req_body, method="POST",
                    headers={
                        "Authorization": "Bearer tok-a",
                        "Content-Type": "application/json",
                        "X-Baton-Id": "baton-7",
                        "X-Relay-Arm": "C",
                    },
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    header_req_id = resp.headers.get("X-Request-Id")
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(header_req_id and header_req_id.startswith("req-"))
                data = json.loads(payload["result"]["content"][0]["text"])
                self.assertEqual([h["doc_id"] for h in data["draft_hits"]], ["draft-hit-1"])

                # 变体校验主日志必须记录 variant_id 与 passed。
                code_v, payload_v = _http_json(
                    f"{base}/mcp", method="POST",
                    headers={"Authorization": "Bearer tok-a"},
                    body={
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {
                            "name": "pm1227_verify_variant_submission",
                            "arguments": {"variant_id": "sieve-210-v1", "answer": [1, 2, 3, 4]},
                        },
                    },
                )
                self.assertEqual(code_v, 200)
                self.assertFalse(payload_v["result"]["isError"])

                main_events = [json.loads(line) for line in tel_path.read_text(encoding="utf-8").splitlines()]
                q_ev = next(e for e in main_events if e["tool"] == "pm1227_atlas_query")
                self.assertEqual(q_ev["request_id"], header_req_id)
                self.assertEqual(q_ev["arm"], "C")
                self.assertEqual(q_ev["baton_id"], "baton-7")

                v_ev = next(e for e in main_events if e["tool"] == "pm1227_verify_variant_submission")
                self.assertEqual(v_ev["extra"]["variant_id"], "sieve-210-v1")
                self.assertIs(v_ev["extra"]["passed"], False)

                audit_events = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
                main_audit = next(e for e in audit_events if not e["filters"].get("draft_delivery_only"))
                self.assertEqual(main_audit["request_id"], header_req_id)
                self.assertEqual(main_audit["agent_id"], "alice")
                self.assertEqual(main_audit["arm"], "C")
                self.assertEqual(main_audit["baton_id"], "baton-7")
                self.assertEqual(main_audit["hit_card_versions"], [{"id": "lem-1", "sha256": expected_sha}])

                draft_audit = next(e for e in audit_events if e["filters"].get("draft_delivery_only"))
                self.assertEqual(draft_audit["request_id"], header_req_id)
                self.assertEqual(draft_audit["delivered_draft_ids"], ["draft-hit-1"])
            finally:
                gw.shutdown()


class T06ClockCausalAndMissingSourcesTests(unittest.TestCase):
    def test_monotonic_duration_handles_utc_rollback(self) -> None:
        dur, skew, skew_ms = schema.monotonic_duration_ms(
            1_000_000_000,
            2_500_000_000,
            "2026-12-30T10:00:01.000000Z",
            "2026-12-30T10:00:00.320000Z",
        )
        self.assertEqual(dur, 1500)
        self.assertTrue(skew)
        self.assertEqual(skew_ms, 680)

        # 正常递增 UTC 不触发回退标记。
        dur_ok, skew_ok, skew_ok_ms = schema.monotonic_duration_ms(
            1_000_000_000,
            2_000_000_000,
            "2026-12-30T10:00:00.000000Z",
            "2026-12-30T10:00:03.250000Z",
        )
        self.assertEqual(dur_ok, 3250)
        self.assertFalse(skew_ok)
        self.assertEqual(skew_ok_ms, 0)

    def test_causal_ordering_in_atlas_query_contribution(self) -> None:
        rows = [
            {
                "baton_id": "b1",
                "finished_at": "2026-12-30T10:05:00Z",
                "atlas_queries": [
                    {"hit_card_ids": ["card-ok"], "hit_count": 1, "timestamp": "2026-12-30T10:01:00Z"},
                ],
                "sources": [],
            },
            {
                "baton_id": "b2",
                "finished_at": "2026-12-30T10:10:00Z",
                "atlas_queries": [],
                "sources": [{"id": "card-ok"}, {"id": "card-late"}],
            },
            {
                "baton_id": "b3",
                "finished_at": "2026-12-30T10:20:00Z",
                # 在第 3 棒才查询到 card-late，不能反向计为第 2 棒的因果重叠！
                "atlas_queries": [
                    {"hit_card_ids": ["card-late"], "hit_count": 1, "timestamp": "2026-12-30T10:15:00Z"},
                ],
                "sources": [],
            },
        ]
        res = telemetry.atlas_query_contribution(rows)
        self.assertEqual(res["downstream_source_overlap_count"], 1)
        self.assertAlmostEqual(res["downstream_source_overlap_rate"], 0.5)
        self.assertEqual(res["non_causal_overlap_count"], 1)

    def test_source_metrics_surfaces_missing_sources(self) -> None:
        if replay_audit is None:
            self.skipTest("replay_audit requires POSIX fcntl")
        rows = [
            {"baton_id": "b1", "sources": [], "source_traceability_warning": "legacy_observation_without_sources"},
            {"baton_id": "b2", "sources": [{"traced": True, "contamination": False}]},
        ]
        metrics = replay_audit.source_metrics(rows)
        self.assertEqual(metrics["missing_sources_count"], 1)
        self.assertEqual(metrics["missing_sources_batons"], ["b1"])
        self.assertTrue(metrics["source_telemetry_missing"])


if __name__ == "__main__":
    unittest.main()
