"""Tests for routes_board HQ-only governance, channel summary sync, Mathlib timeout config and 3-way replay gate."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
TESTS_DIR = REPO_ROOT / "tests"
for _p in (str(BENCH_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import verifier  # noqa: E402
from _gateway_fixtures import _http_json, _make_kb_repo  # noqa: E402
from _gateway_sync import GitSyncWorker  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class RoutesBoardAndSyncTests(unittest.TestCase):
    def test_node_advisory_never_changes_weight_and_hq_has_sole_authority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.hq_update_route(
                "route-test", "hq-1", weight=60, status="active",
                note="Init route", title="Test route", create=True,
            )
            app = Research1227App(blackboard=bb, telemetry_path=Path(td) / "tel.jsonl")
            auth = GatewayAuth({
                "hq": {"agent_id": "hq-1", "can_curate": True},
                "n1": {"agent_id": "node-1"},
                "n2": {"agent_id": "node-2"},
                "n3": {"agent_id": "node-3"},
            })
            gw = BlackboardGatewayServer(app, port=0, auth=auth)
            gw.start_background()
            self.addCleanup(gw.shutdown)
            base = "http://%s:%s" % gw.server_address

            # 3 名独立节点提交 unreasonable 建议 -> 仅触发 needs_hq_review 预警，权重/评级/状态绝不变！
            for tok, aid in (("n1", "node-1"), ("n2", "node-2"), ("n3", "node-3")):
                st, payload = _http_json(
                    f"{base}/mcp", method="POST",
                    headers={"Authorization": f"Bearer {tok}"},
                    body={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {
                            "name": "pm1227_route_advise",
                            "arguments": {
                                "route_id": "route-test", "agent_id": aid,
                                "stance": "unreasonable",
                                "rationale": "Found potential parity endpoint loss",
                            },
                        },
                    },
                )
                self.assertEqual(st, 200)
                data = json.loads(payload["result"]["content"][0]["text"])
                self.assertTrue(data["advisory_only"])
                self.assertEqual(data["weight"], 60)
                self.assertEqual(data["tier"], "B")
                self.assertEqual(data["status"], "active")

            ov = bb.routes_overview()
            self.assertEqual(ov["hq_alert_count"], 1)
            self.assertEqual(ov["routes"][0]["weight"], 60)
            self.assertEqual(ov["routes"][0]["status"], "active")

            # 普通节点调 pm1227_hq_route_decide 必须 403。
            st_deny, _ = _http_json(
                f"{base}/mcp", method="POST",
                headers={"Authorization": "Bearer n1"},
                body={
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {
                        "name": "pm1227_hq_route_decide",
                        "arguments": {"route_id": "route-test", "editor_id": "node-1", "status": "frozen", "note": "try"},
                    },
                },
            )
            self.assertEqual(st_deny, 403)

            # 仅 HQ 可调权/冻结并清除预警。
            st_ok, pay_ok = _http_json(
                f"{base}/mcp", method="POST",
                headers={"Authorization": "Bearer hq"},
                body={
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {
                        "name": "pm1227_hq_route_decide",
                        "arguments": {"route_id": "route-test", "editor_id": "hq-1", "weight": 20, "status": "active", "note": "HQ downgraded after audit"},
                    },
                },
            )
            self.assertEqual(st_ok, 200)
            rt = json.loads(pay_ok["result"]["content"][0]["text"])["route"]
            self.assertEqual(rt["weight"], 20)
            self.assertEqual(rt["tier"], "D")
            self.assertFalse(rt["needs_hq_review"])

    def test_member_route_propose_gate_cap_and_hq_adjudication(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            app = Research1227App(blackboard=bb, telemetry_path=Path(td) / "tel.jsonl")
            auth = GatewayAuth({
                "hq": {"agent_id": "hq-1", "can_curate": True, "can_review": True},
                "l-basic": {"agent_id": "low-basic", "model_tier": "L", "can_review": False, "scope": "draft_question"},
                "s-node": {"agent_id": "high-s", "model_tier": "S", "can_review": False, "scope": "draft_question"},
                "l-rev": {"agent_id": "low-rev", "model_tier": "L", "can_review": True, "scope": "reviewer"},
            })
            gw = BlackboardGatewayServer(app, port=0, auth=auth)
            gw.start_background()
            self.addCleanup(gw.shutdown)
            host, port = gw.server_address
            base = f"http://{host}:{port}"

            def call(tok: str, tool: str, args: dict):
                return _http_json(
                    f"{base}/mcp", method="POST",
                    headers={"Authorization": f"Bearer {tok}"},
                    body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
                )

            # 1. L 级未考证节点无权新建路线提案 -> 403
            st, _ = call("l-basic", "pm1227_route_propose", {
                "route_id": "route-prop-deny", "agent_id": "low-basic",
                "title": "Blocked", "summary": "s", "rationale": "r",
            })
            self.assertEqual(st, 403)

            # 2. 冒名提案 -> 403
            st, _ = call("s-node", "pm1227_route_propose", {
                "route_id": "route-prop-spoof", "agent_id": "hq-1",
                "title": "Spoof", "summary": "s", "rationale": "r",
            })
            self.assertEqual(st, 403)

            # 3. S 级可连续提案 2 条，均强制初始 40 分 C 级 + 待 HQ 复审
            for idx in (1, 2):
                st, pay = call("s-node", "pm1227_route_propose", {
                    "route_id": f"route-prop-{idx}", "agent_id": "high-s",
                    "title": f"新路线 {idx}", "summary": "从黑板讨论挖掘", "rationale": "可验证的新切口",
                })
                self.assertEqual(st, 200)
                self.assertFalse(pay["result"].get("isError", False))
                rt = json.loads(pay["result"]["content"][0]["text"])["route"]
                self.assertEqual(rt["weight"], 40)
                self.assertEqual(rt["tier"], "C")
                self.assertEqual(rt["status"], "active")
                self.assertTrue(rt["needs_hq_review"])
                self.assertEqual(rt["proposed_by"], "high-s")

            # 4. 第 3 条触发单人 2 条上限
            st, pay = call("s-node", "pm1227_route_propose", {
                "route_id": "route-prop-3", "agent_id": "high-s",
                "title": "超限路线", "summary": "s", "rationale": "r",
            })
            self.assertEqual(st, 200)
            self.assertTrue(pay["result"]["isError"])
            self.assertIn("上限", pay["result"]["content"][0]["text"])

            # 5. 持证 L 级审稿员也可新建提案
            st, pay = call("l-rev", "pm1227_route_propose", {
                "route_id": "route-prop-rev", "agent_id": "low-rev",
                "title": "持证成员路线", "summary": "s", "rationale": "r",
            })
            self.assertEqual(st, 200)
            self.assertFalse(pay["result"].get("isError", False))

            # 6. HQ 调权升格并清除预警后生效
            st, pay = call("hq", "pm1227_hq_route_decide", {
                "route_id": "route-prop-1", "editor_id": "hq-1",
                "weight": 80, "status": "active", "note": "HQ 认可升 A 级",
            })
            self.assertEqual(st, 200)
            rt = json.loads(pay["result"]["content"][0]["text"])["route"]
            self.assertEqual(rt["weight"], 80)
            self.assertEqual(rt["tier"], "A")
            self.assertFalse(rt["needs_hq_review"])

    def test_curate_syncs_channel_summary_to_board_json_in_whitelist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "work"
            work.mkdir()
            subprocess.run(["git", "init", "--initial-branch=main"], cwd=str(work), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Bot"], cwd=str(work), check=True)
            subprocess.run(["git", "config", "user.email", "bot@example.invalid"], cwd=str(work), check=True)
            _make_kb_repo(work)
            (work / "BLACKBOARD.md").write_text("# init\n", encoding="utf-8")
            subprocess.run(["git", "add", "BLACKBOARD.md"], cwd=str(work), check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(work), check=True, capture_output=True)

            bb = BlackboardStore(work)
            bb.post_channel(
                channel="finding", author_id="alice",
                fields={"claim": "Type-II boundary shifted", "evidence": "script/run1.py", "confidence": "medium"},
            )
            res = bb.curate_digest(editor_id="hq-1", note="digest channels")
            self.assertEqual(res["synced_channel_posts"], 1)
            board = json.loads((work / "blackboard" / "board.json").read_text(encoding="utf-8"))
            self.assertEqual(len(board["messages"]), 1)
            self.assertIn("Type-II boundary shifted", board["messages"][0]["content"])

            worker = GitSyncWorker(work, writer_lock=threading.RLock(), branch="main", auto_push=False)
            st = worker.sync_once()
            self.assertIsNone(st["last_error"])
            committed = subprocess.check_output(
                ["git", "show", "--name-only", "--pretty=format:", "HEAD"], cwd=str(work), text=True
            ).splitlines()
            self.assertIn("blackboard/board.json", committed)
            self.assertFalse(any("blackboard/channels/" in c for c in committed))


class MathlibTimeoutAndReplayGateTests(unittest.TestCase):
    def test_mathlib_timeout_env_bounds(self) -> None:
        with patch.dict(os.environ, {"PM1227_LEAN_DEFAULT_TIMEOUT_SECS": "240", "PM1227_LEAN_MAX_TIMEOUT_SECS": "900"}):
            d, m = verifier._effective_timeout_bounds()
            self.assertEqual((d, m), (240.0, 900.0))
        with patch.dict(os.environ, {"PM1227_LEAN_MAX_TIMEOUT_SECS": "99999"}):
            _d, m = verifier._effective_timeout_bounds()
            self.assertEqual(m, verifier.HARD_MAX_LEAN_TIMEOUT_SECS)

    def test_review_draft_three_way_replay_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.post_card(
                entry_id="lem-gate", category="lemmas", author_id="alice",
                goal="Test irreplaceable gate", findings="Uses helper", barriers="None",
                target_statement="True",
            )
            with (
                patch.object(
                    BlackboardStore,
                    "_run_lean_verify",
                    staticmethod(lambda s, d, lean_command=None, expected_type=None: {
                        "status": "kernel_checked", "exit_code": 0, "declaration": d, "axioms": [],
                        "stdout": f"'{d}' does not depend on any axioms", "stderr": "",
                        "target_matched": True, "lean_version": "4.36.0",
                    }),
                ),
            ):
                # replaceable_wrapper 必须被 require_irreplaceable=True 拦截！
                with patch.object(
                    BlackboardStore,
                    "_run_three_way_replay",
                    staticmethod(lambda *a, **kw: {"verdict": "replaceable_wrapper", "dependency": "helper"}),
                ):
                    with self.assertRaisesRegex(RuntimeError, "不可替代"):
                        bb.review_draft(
                            "lem-gate", "bob", "accepted", "Check replay",
                            lean_source="theorem t : True := by trivial\n", lean_declaration="t",
                            removed_source="theorem t : True := by trivial\n",
                            replacement_source="theorem t : True := by simp\n",
                            require_irreplaceable=True,
                            model_id="claude-opus", verification_method="lean_kernel", evidence_summary="Replay test",
                        )

                # verified_irreplaceable 必须放行并将三路重放结果写入 receipt！
                with patch.object(
                    BlackboardStore,
                    "_run_three_way_replay",
                    staticmethod(lambda *a, **kw: {"verdict": "verified_irreplaceable", "dependency": "helper"}),
                ):
                    res = bb.review_draft(
                        "lem-gate", "bob", "accepted", "Check replay ok",
                        lean_source="theorem t : True := by trivial\n", lean_declaration="t",
                        removed_source="theorem t : True := by trivial\n",
                        replacement_source="theorem t : True := by simp\n",
                        require_irreplaceable=True,
                        model_id="claude-opus", verification_method="lean_kernel", evidence_summary="Replay irreplaceable",
                    )
                    self.assertEqual(res["trust_state"], "verified")
                    self.assertEqual(res["lean_receipt"]["three_way_replay"]["verdict"], "verified_irreplaceable")


if __name__ == "__main__":
    unittest.main()
