"""Tests for free-exploration lightweight guardrails, /healthz count, and /join.md prompt rules."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
TESTS_DIR = REPO_ROOT / "tests"
for _p in (str(BENCH_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _gateway_fixtures import _http_json, _make_kb_repo  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class FreeExploreGuardrailsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _make_kb_repo(self.root / "kb")
        self.bb = BlackboardStore(self.repo)
        self.tokens = {
            "tok-hq": {"agent_id": "hq-editor", "can_curate": True, "can_review": True, "scope": "full"},
            "tok-alice": {"agent_id": "alice", "can_curate": False, "can_review": False, "scope": "draft_question"},
            "tok-bob": {"agent_id": "bob", "can_curate": False, "can_review": True, "scope": "reviewer"},
        }
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.root / "tel.jsonl")
        self.gw = BlackboardGatewayServer(self.app, port=0, auth=GatewayAuth(self.tokens))
        self.gw.start_background()
        self.addCleanup(self.gw.shutdown)
        self.base = "http://%s:%s" % self.gw.server_address

    def _post(self, token: str, entry_id: str, evidence: list[str] | None) -> tuple[int, dict]:
        args = {
            "entry_id": entry_id,
            "category": "routes",
            "goal": "Explore parity weight bound",
            "findings": "Finite check at n=30",
            "barriers": "Unbounded case open",
        }
        if evidence is not None:
            args["evidence"] = evidence
        return _http_json(
            f"{self.base}/mcp",
            method="POST",
            headers={"Authorization": f"Bearer {token}"},
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "pm1227_blackboard_post", "arguments": args},
            },
        )

    def test_evidence_gate_rejects_empty_or_placeholders(self) -> None:
        for idx, bad_ev in enumerate((None, [], ["none"], ["待补"], ["TBD"], ["a"])):
            with self.subTest(bad_ev=bad_ev):
                st, resp = self._post("tok-alice", f"bad-ev-{idx}", bad_ev)
                self.assertEqual(st, 200)
                self.assertTrue(resp["result"]["isError"])
                self.assertIn("evidence", resp["result"]["content"][0]["text"])

    def test_pending_draft_cap_and_hq_exemption(self) -> None:
        for i in range(1, 4):
            st, resp = self._post("tok-alice", f"alice-draft-{i}", [f"exact-check:n={20 + i}"])
            self.assertEqual(st, 200)
            self.assertFalse(resp["result"]["isError"], resp)

        # 第 4 条待审草稿必须被拦截并提示上限与讨论频道。
        st4, resp4 = self._post("tok-alice", "alice-draft-4", ["exact-check:n=24"])
        self.assertEqual(st4, 200)
        self.assertTrue(resp4["result"]["isError"])
        msg4 = resp4["result"]["content"][0]["text"]
        self.assertIn("上限", msg4)
        self.assertIn("讨论频道", msg4)

        # 非作者复核晋级 1 条后，名额释放，alice 可再次投稿。
        st_rev, resp_rev = _http_json(
            f"{self.base}/mcp",
            method="POST",
            headers={"Authorization": "Bearer tok-bob"},
            body={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "pm1227_blackboard_review",
                    "arguments": {
                        "entry_id": "alice-draft-1",
                        "decision": "accepted",
                        "note": "Checked finite witness",
                        "model_id": "reviewer-model",
                        "verification_method": "analytic_check",
                        "evidence_summary": "Verified n=21 exact check",
                    },
                },
            },
        )
        self.assertEqual(st_rev, 200)
        self.assertFalse(resp_rev["result"]["isError"], resp_rev)

        st5, resp5 = self._post("tok-alice", "alice-draft-4", ["exact-check:n=24"])
        self.assertEqual(st5, 200)
        self.assertFalse(resp5["result"]["isError"], resp5)

        # HQ (can_curate=True) 不受单人 3 条待审配额限制，也不被 evidence 占位词阻断。
        for j in range(1, 5):
            st_hq, resp_hq = self._post("tok-hq", f"hq-draft-{j}", [])
            self.assertEqual(st_hq, 200)
            self.assertFalse(resp_hq["result"]["isError"], resp_hq)

    def test_healthz_open_bounties_count_not_truncated_and_join_prompt(self) -> None:
        self.bb.curate_digest(
            editor_id="hq-editor",
            add_bounties=[{"id": f"bty-cnt-{i}", "title": f"Task {i}", "role": "explorer"} for i in range(1, 11)],
        )
        st, hz = _http_json(f"{self.base}/healthz")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(hz["open_bounties_count"], 10)

        with urllib.request.urlopen(f"{self.base}/join.md", timeout=10) as resp:
            join_md = resp.read().decode("utf-8")
        for token in ("自由探索与科研纪律", "evidence", "讨论频道", "量词域", "上限 3 条"):
            self.assertIn(token, join_md)


if __name__ == "__main__":
    unittest.main()
