"""T07 (non-blocking review & telemetry separation) and T08 (lease generations & default auth)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
TESTS_DIR = REPO_ROOT / "tests"
for _p in (str(BENCH_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import unittest  # noqa: E402
from _gateway_fixtures import _http_json, _make_kb_repo  # noqa: E402
from _mcp_telemetry import TelemetryLogger  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class T07NonBlockingAndTelemetryTests(unittest.TestCase):
    def test_slow_lean_review_does_not_block_concurrent_post(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.post_card(
                entry_id="slow-lem", category="lemmas", author_id="alice",
                goal="Slow theorem", findings="Proof ready", barriers="None",
                target_statement="True",
            )
            entered = threading.Event()
            release = threading.Event()

            def _slow_verify(source: str, declaration: str, lean_command=None, *, expected_type=None) -> dict:
                entered.set()
                release.wait(timeout=5.0)
                return {
                    "status": "kernel_checked",
                    "exit_code": 0,
                    "declaration": declaration.strip(),
                    "axioms": [],
                    "stdout": f"'{declaration.strip()}' does not depend on any axioms",
                    "stderr": "",
                    "target_matched": True,
                    "lean_version": "4.36.0",
                }

            orig_hook = BlackboardStore._run_lean_verify
            BlackboardStore._run_lean_verify = staticmethod(_slow_verify)
            app = Research1227App(blackboard=bb, telemetry_path=Path(td) / "tel.jsonl")
            auth = GatewayAuth({
                "tok-rev": {"agent_id": "bob", "model_id": "claude-opus", "can_review": True},
                "tok-post": {"agent_id": "carol", "model_id": "gpt-5"},
            })
            gw = BlackboardGatewayServer(app, port=0, auth=auth)
            gw.start_background()
            base = "http://%s:%s" % gw.server_address
            try:
                review_result: dict = {}

                def _do_review() -> None:
                    code, payload = _http_json(
                        f"{base}/mcp", method="POST",
                        headers={"Authorization": "Bearer tok-rev"},
                        body={
                            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {
                                "name": "pm1227_blackboard_review",
                                "arguments": {
                                    "entry_id": "slow-lem", "reviewer_id": "bob", "decision": "accepted",
                                    "note": "Checked theorem", "model_id": "claude-opus",
                                    "verification_method": "lean_kernel", "evidence_summary": "Kernel replay ok",
                                    "lean_source": "theorem t : True := by trivial\n",
                                    "lean_declaration": "t", "expected_type": "True",
                                },
                            },
                        },
                    )
                    review_result["code"] = code
                    review_result["payload"] = payload

                t = threading.Thread(target=_do_review)
                t.start()
                self.assertTrue(entered.wait(timeout=5.0))

                # 在慢 Lean 核验阻塞期间，并发 post 必须迅速完成（远小于 release 等待）。
                t0 = time.perf_counter()
                code_p, payload_p = _http_json(
                    f"{base}/mcp", method="POST",
                    headers={"Authorization": "Bearer tok-post"},
                    body={
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {
                            "name": "pm1227_blackboard_post",
                            "arguments": {
                                "entry_id": "fast-post", "category": "handoffs", "author_id": "carol",
                                "goal": "Fast goal", "findings": "Quick note", "barriers": "None",
                                "evidence": ["smoke:fast-post"],
                            },
                        },
                    },
                )
                elapsed = time.perf_counter() - t0
                self.assertEqual(code_p, 200)
                self.assertFalse(payload_p["result"]["isError"])
                self.assertLess(elapsed, 2.0)

                release.set()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(review_result["code"], 200)
                self.assertFalse(review_result["payload"]["result"]["isError"])
            finally:
                gw.shutdown()
                BlackboardStore._run_lean_verify = orig_hook

    def test_telemetry_separates_all_time_from_rolling_window_and_persists_write_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "calls.jsonl"
            lines = []
            # 前 1000 条全部失败且 input_tokens=10，会被 2000 滚动窗口挤出。
            for i in range(1000):
                lines.append(json.dumps({
                    "ts": f"2026-12-30T00:{i // 60:02d}:{i % 60:02d}Z",
                    "tool": "old_fail", "ok": False, "duration_ms": 5,
                    "input_tokens": 10, "output_tokens": 0,
                }))
            # 后 2000 条全部成功且 input_tokens=2, output_tokens=3，留在窗口内。
            for i in range(2000):
                lines.append(json.dumps({
                    "ts": f"2026-12-30T01:{(i // 60) % 60:02d}:{i % 60:02d}Z",
                    "tool": "new_ok", "ok": True, "duration_ms": 1,
                    "input_tokens": 2, "output_tokens": 3,
                }))
            log.write_text("\n".join(lines) + "\n", encoding="utf-8")

            tel = TelemetryLogger(log)
            snap = tel.summary()
            self.assertEqual(snap["total_calls"], 3000)
            self.assertEqual(snap["error_calls"], 1000)
            self.assertAlmostEqual(snap["error_rate"], 1000 / 3000)
            self.assertEqual(snap["input_tokens"], 1000 * 10 + 2000 * 2)
            self.assertEqual(snap["output_tokens"], 2000 * 3)
            self.assertEqual(snap["total_tokens"], 1000 * 10 + 2000 * 5)

            win = snap["rolling_window"]
            self.assertEqual(win["window_calls"], 2000)
            self.assertEqual(win["window_capacity"], 2000)
            self.assertEqual(win["window_error_calls"], 0)
            self.assertEqual(win["window_error_rate"], 0.0)
            self.assertEqual(win["window_tokens"], 2000 * 5)
            self.assertIsNotNone(win["window_start_ts"])
            self.assertIsNotNone(win["window_end_ts"])

            # 写入错误计数必须持久化，重建实例后不归零。
            bad_log = Path(td) / "blocked.jsonl"
            bad_log.mkdir()
            tel_bad = TelemetryLogger(bad_log)
            tel_bad.record(tool="x", ok=True, duration_ms=1.0)
            self.assertEqual(tel_bad.telemetry_write_errors, 1)
            tel_bad_restarted = TelemetryLogger(bad_log)
            self.assertEqual(tel_bad_restarted.telemetry_write_errors, 1)


class T08LeasesAndAuthDefaultsTests(unittest.TestCase):
    def test_same_owner_generation_matrix(self) -> None:
        for op in ("renew", "release", "post"):
            for generation in (None, 1, 2):
                with self.subTest(op=op, generation=generation), tempfile.TemporaryDirectory() as td:
                    repo = _make_kb_repo(Path(td) / "kb")
                    bb = BlackboardStore(repo)
                    app = Research1227App(blackboard=bb, telemetry_path=repo / "calls.jsonl")
                    bid = "bty-race-1"
                    g1 = bb.claim_bounty(bid, "alice", "explorer")["bounty"]["claim_generation"]
                    args = {
                        "renew": dict(agent_id="alice", progress_note="progress"),
                        "release": dict(actor_id="alice"),
                        "post": dict(entry_id="late", author_id="alice", category="routes",
                                     goal="Goal", findings="Result", barriers="Open"),
                    }[op]
                    if generation is not None:
                        args["expected_generation"] = generation
                    bb.release_bounty(bid, "alice", expected_generation=g1)
                    g2 = bb.claim_bounty(bid, "alice", "explorer")["bounty"]["claim_generation"]
                    self.assertEqual((g1, g2), (1, 2))
                    path = repo / "blackboard/bounties.json"
                    before = path.read_bytes()
                    result = app.call_tool("pm1227_blackboard_" + op, dict(args, bounty_id=bid))
                    draft = repo / "kb/v3/_drafts/late.json"
                    self.assertEqual(result["isError"], generation != g2)
                    if generation != g2:
                        error = "missing_expected_generation" if generation is None else "stale_claim_generation"
                        self.assertIn(error, result["content"][0]["text"])
                        self.assertEqual(path.read_bytes(), before)
                        self.assertFalse(draft.exists())
                    elif op == "post":
                        self.assertEqual(json.loads(draft.read_bytes())["claim_generation"], g2)
                    else:
                        current = json.loads(path.read_bytes())["bounties"][0]
                        if op == "renew":
                            self.assertEqual(current["last_heartbeat"]["progress_note"], "progress")
                        else:
                            self.assertEqual(current["status"], "open")

    def test_late_submission_requires_a_live_claim_even_at_same_generation(self):
        for case in ("release", "reap", "expired", "other_author", "in_review"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as td:
                bb = BlackboardStore(_make_kb_repo(Path(td)))
                bid = "bty-race-1"
                claim = bb.claim_bounty(bid, "alice", "explorer")["bounty"]
                gen = claim["claim_generation"]
                post = dict(entry_id="late", category="routes", author_id="alice",
                            goal="Goal", findings="Result", barriers="Open", bounty_id=bid)
                if case == "in_review":
                    bb.post_card(**dict(post, entry_id="pending"), expected_generation=gen)
                if case in ("release", "in_review"):
                    bb.release_bounty(bid, "alice", expected_generation=gen)
                if case == "other_author":
                    post["author_id"] = "bob"

                # At the exact expiry boundary the on-disk record may still be claimed.
                now = (datetime.fromisoformat(claim["lease_expires_at"].replace("Z", "+00:00"))
                       if case in ("expired", "reap") else bb._now_utc())
                with patch.object(bb, "_now_utc", return_value=now):
                    if case == "reap":
                        self.assertIn(bid, bb.curate_digest(editor_id="editor")["reaped_expired_ids"])
                    path = bb.root / "blackboard/bounties.json"
                    before = path.read_bytes()
                    bounty = json.loads(before)["bounties"][0]
                    self.assertEqual(bounty["claim_generation"], gen)
                    status = {"release": "open", "reap": "open", "in_review": "in_review"}
                    self.assertEqual(bounty["status"], status.get(case, "claimed"))
                    with self.assertRaisesRegex(RuntimeError, "stale_claim_generation"):
                        bb.post_card(**post, expected_generation=gen)
                    self.assertEqual(path.read_bytes(), before)
                    self.assertFalse((bb.root / "kb/v3/_drafts/late.json").exists())

                if case in ("release", "reap"):
                    # Only a fresh submission without a lease token may bind the open bounty.
                    res = bb.post_card(**post)
                    self.assertEqual(json.loads((bb.root / res["path"]).read_bytes())["claim_status"], "open")
                    review = bb.review_draft(
                        "late", "bob", "accepted", "Reviewed open submission",
                        model_id="local", verification_method="analytic_check",
                        evidence_summary="Checked the open result", bounty_action="complete",
                    )
                    self.assertEqual(review["bounty_updated"]["status"], "completed")

    def test_rejected_revision_cannot_replace_original_after_reap(self):
        with tempfile.TemporaryDirectory() as td:
            bb = BlackboardStore(_make_kb_repo(Path(td)))
            bid = "bty-race-1"
            claim = bb.claim_bounty(bid, "alice", "explorer")["bounty"]
            fields = dict(category="routes", author_id="alice", goal="Goal", findings="Result",
                          barriers="Open", expected_generation=claim["claim_generation"])
            first = bb.post_card(entry_id="first", bounty_id=bid, **fields)
            path = bb.root / first["path"]
            before = path.read_bytes()
            expiry = datetime.fromisoformat(claim["lease_expires_at"].replace("Z", "+00:00"))
            with patch.object(bb, "_now_utc", return_value=expiry):
                self.assertIn(bid, bb.curate_digest(editor_id="editor")["reaped_expired_ids"])
            with self.assertRaisesRegex(RuntimeError, "stale_claim_generation"):
                bb.post_card(entry_id="late", revises="first", **fields)
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(path.with_name("late.json").exists())

    def test_generation_is_strict_and_force_is_separate(self):
        with tempfile.TemporaryDirectory() as td:
            bb = BlackboardStore(_make_kb_repo(Path(td)))
            bid = "bty-race-1"
            bb.claim_bounty(bid, "alice", "explorer")
            for invalid in (True, "1", 1.0, -1):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "expected_generation"):
                    bb.release_bounty(bid, "alice", expected_generation=invalid)
            with self.assertRaises(PermissionError):
                bb.release_bounty(bid, "bob")
            app = Research1227App(blackboard=bb, telemetry_path=bb.root / "calls.jsonl")
            args = dict(bounty_id=bid, actor_id="editor", force=True)
            self.assertTrue(app.call_tool("pm1227_blackboard_release", args)["isError"])
            result = app.call_tool("pm1227_blackboard_release", args, meta={"identity": {"can_curate": True}})
            self.assertFalse(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"])["bounty"]["status"], "open")
            res = bb.post_card(entry_id="open-post", author_id="alice", category="routes",
                               goal="Goal", findings="Result", barriers="Open", bounty_id=bid)
            self.assertEqual(json.loads((bb.root / res["path"]).read_bytes())["claim_status"], "open")

    def test_same_owner_stale_generation_and_revision_drift_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bid = "bty-race-1"
            g1 = bb.claim_bounty(bid, "alice", "explorer", ttl_minutes=30)["bounty"]
            gen1 = g1["claim_generation"]
            bb.release_bounty(bid, "alice", expected_generation=gen1)
            g2 = bb.claim_bounty(bid, "alice", "explorer", ttl_minutes=30)["bounty"]
            gen2 = g2["claim_generation"]
            self.assertEqual(gen2, gen1 + 1)

            # 同一个 owner 持旧代际 gen1 尝试 renew / release / post 必须全部被拒。
            with self.assertRaises(RuntimeError):
                bb.renew_bounty(bid, "alice", progress_note="delayed gen1", expected_generation=gen1)
            with self.assertRaises(RuntimeError):
                bb.release_bounty(bid, "alice", expected_generation=gen1)
            with self.assertRaises(RuntimeError):
                bb.post_card(
                    entry_id="stale-gen-card", category="routes", author_id="alice",
                    goal="g", findings="f", barriers="b", bounty_id=bid, expected_generation=gen1,
                )

            # 当前代际 gen2 可正常提交；若题面 bounty_revision 变更，复核不得静默完结悬赏。
            bb.post_card(
                entry_id="rev-card", category="routes", author_id="alice",
                goal="g", findings="f", barriers="b", bounty_id=bid, expected_generation=gen2,
            )
            bp = repo / "blackboard" / "bounties.json"
            b_doc = json.loads(bp.read_text(encoding="utf-8"))
            for b in b_doc["bounties"]:
                if b["id"] == bid:
                    b["bounty_revision"] = 2
            bp.write_text(json.dumps(b_doc, ensure_ascii=False), encoding="utf-8")

            res = bb.review_draft(
                "rev-card", "bob", "accepted", "Reviewed old revision",
                model_id="claude-opus", verification_method="analytic_check",
                evidence_summary="Checked original statement", bounty_action="complete",
            )
            self.assertEqual(res["trust_state"], "reviewed")
            self.assertIsNone(res["bounty_updated"])
            after = json.loads(bp.read_text(encoding="utf-8"))
            target = next(b for b in after["bounties"] if b["id"] == bid)
            self.assertEqual(target["status"], "claimed")

    def test_static_tokens_default_can_review_false(self) -> None:
        auth = GatewayAuth({"t1": {"agent_id": "agent-1"}})
        ident = auth.authenticate("Bearer t1")
        self.assertIsNotNone(ident)
        self.assertIs(ident["can_review"], False)
        self.assertIs(ident["can_curate"], False)


if __name__ == "__main__":
    unittest.main()
