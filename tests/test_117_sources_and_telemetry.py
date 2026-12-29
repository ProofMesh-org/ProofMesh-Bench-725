"""Acceptance tests for #117 lineage, telemetry and assignment controls."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path

from benchmarks.m4_relay import replay_audit, stratify
from benchmarks.m4_relay.schema import now, validate_observation
from benchmarks.m4_relay.telemetry import atlas_query_contribution, blocked_heartbeat_alert, read_jsonl, token_telemetry_coverage

sys.path.insert(0, str(Path(__file__).parents[1] / "contracts" / "bench-1227"))
from atlas_client import ResidentAtlasClient  # noqa: E402


PLAN = {"subgoals": {"goal": {"statement": "True", "domain": "logic", "conditions": "none", "quantifiers": "none"}}}


def observation(**updates):
    value = dict(first_substantive_action_at=now(), tokens_used=None, truncated=False, stop_reason=None,
                 attempted_routes=[], review_files=["Proof.lean"], review=None, sources=[], claims=[])
    value.update(updates)
    return value


class SourcesTests(unittest.TestCase):
    def test_sources_claims_and_exact_traceability(self):
        digest = "a" * 64
        value = observation(
            sources=[{"baton_id": "stage1", "path": "Proof.lean", "sha256": digest, "version": 1, "use": "fact"},
                     {"kb_card_id": "card-1", "path": "kb/v3/lemmas/card-1.json", "sha256": digest, "version": 2, "use": "hypothesis"}],
            claims=[{"path": "Proof.lean", "declaration": "result", "goal_id": "goal", "source_id": "stage1"}],
        )
        normalized = validate_observation(value, "B", "agent-2", PLAN)
        entries = {"stage1": {"version": 1, "artifacts": {"Proof.lean": digest}, "accepted": True},
                   "card-1": {"version": 2, "artifacts": {"kb/v3/lemmas/card-1.json": digest}, "accepted": True}}
        refs = replay_audit._check_sources({"sources": normalized["sources"]}, entries, {})
        metrics = replay_audit.source_metrics([{"sources": refs}])
        self.assertEqual((metrics["sources_total"], metrics["traced_sources"], metrics["upstream_traceability_rate"]), (2, 2, 1.0))

    def test_legacy_observation_has_explicit_warning(self):
        value = observation()
        del value["sources"]
        normalized = validate_observation(value, "A", "agent-1", PLAN)
        self.assertEqual(normalized["sources"], [])
        self.assertEqual(normalized["source_traceability_warning"], "legacy_observation_without_sources")


class TelemetryTests(unittest.TestCase):
    def _fake_client(self, audit_path):
        client = object.__new__(ResidentAtlasClient)
        client.audit_path, client.relay_baton_id, client.relay_arm, client.relay_role = audit_path, "stage2", "C", "worker"
        client.audit_write_error = None
        client._audit_lock = threading.Lock()
        client._rpc = lambda payload: {"ok": True, "hits": [{"doc_id": "card-1"}]}
        return client

    def test_unwritable_audit_path_does_not_break_query(self):
        for audit_path in (Path("/proc/1/status"), Path("/proc")):
            with self.subTest(audit_path=audit_path):
                client = self._fake_client(audit_path)
                result = client.query("x")
                self.assertTrue(result["ok"])
                self.assertEqual(result["audit_write_error"]["code"], "audit_write_error")
                self.assertIn(result["audit_write_error"]["error_type"], ("PermissionError", "IsADirectoryError"))
                self.assertEqual(client.audit_write_error, result["audit_write_error"])

    def test_malformed_query_summaries_fail_closed_without_string_splitting(self):
        with self.assertRaisesRegex(ValueError, "hit_count"):
            atlas_query_contribution([{"atlas_queries": [{"hit_card_ids": [], "hit_count": "forged"}], "sources": []}])
        with self.assertRaisesRegex(ValueError, "hit_card_ids"):
            atlas_query_contribution([{"atlas_queries": [{"hit_card_ids": "card-1"}], "sources": []}])

    def test_server_query_log_and_aggregation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "atlas.jsonl"
            client = object.__new__(ResidentAtlasClient)
            client.audit_path, client.relay_baton_id, client.relay_arm, client.relay_role = path, "stage2", "C", "worker"
            client._audit_lock = threading.Lock()
            client._rpc = lambda payload: {"ok": True, "hits": [{"doc_id": "card-1"}, {"doc_id": "card-2"}]}
            client.query("finite weighted", kind="lemma", limit=5)
            record = path.read_text(encoding="utf-8")
            self.assertIn('"event": "atlas_query"', record)
            self.assertIn('"hit_count": 2', record)
            self.assertEqual(read_jsonl(path)[0]["hit_card_ids"], ["card-1", "card-2"])
            path.write_text(record + "{}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "telemetry 2 missing fields"):
                read_jsonl(path)
        rows = [{"baton_id": "one", "sources": [], "atlas_queries": [{"hit_card_ids": ["card-1"], "hit_count": 1}]},
                {"baton_id": "two", "sources": [{"id": "card-1"}], "atlas_queries": []}]
        stats = atlas_query_contribution(rows)
        self.assertEqual((stats["query_count"], stats["downstream_source_overlap_count"]), (1, 1))

    def test_blocked_heartbeat_and_token_coverage(self):
        self.assertTrue(blocked_heartbeat_alert("blocked")["alert"])
        tokens = {"input_tokens": 100, "output_tokens": 20, "cached_tokens": 30, "total_tokens": 120, "telemetry_source": "provider_receipt"}
        value = observation(token_telemetry=tokens, heartbeat_phase="blocked")
        normalized = validate_observation(value, "A", "agent-1", PLAN)
        self.assertEqual(normalized["tokens_used"], 120)
        self.assertTrue(normalized["heartbeat_alert"]["alert"])
        self.assertEqual(token_telemetry_coverage([{"baton_id": "a", "token_telemetry": tokens}, {"baton_id": "b", "token_telemetry": None}])["coverage"], 0.5)


class StratifyTests(unittest.TestCase):
    def test_reproducible_48_baton_family_balance(self):
        participants = [{"participant_id": f"{family}-{i}", "model_family": family}
                        for family in ("Astra", "GPT6", "Claude", "MiniMax") for i in range(12)]
        left = stratify.stratified_assignment(participants, seed=725)
        self.assertEqual(left, stratify.stratified_assignment(participants, seed=725))
        report = stratify.balance_report(left)
        self.assertTrue(report["balanced"], report)
        self.assertEqual(report["max_imbalance"], 0)
        self.assertEqual(len(left), 48)


if __name__ == "__main__":
    unittest.main()
