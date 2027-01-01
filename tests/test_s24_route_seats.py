"""Exercise the S24 cap in the store, MCP dispatch and public snapshot without a server."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BENCH = Path(__file__).resolve().parents[1] / "contracts" / "bench-1227"
with patch.object(sys, "path", [str(BENCH), *sys.path]):
    from _public_board import build_public_board_snapshot
    from blackboard import BlackboardStore
    from mcp_server import Research1227App

MAIN = "route-s24-even-rank-kernel"
OTHER = "route-s24-first-arrival"
FOCUS = "Check the central divisor window independently"
LIMIT = "PM1227_ROUTE_EXPLORE_MAX_SEATS"


class S24SeatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "blackboard").mkdir()
        self.board = BlackboardStore(root)
        self.app = Research1227App(blackboard=self.board, telemetry_path=root / "telemetry.jsonl")
        for route in (MAIN, OTHER):
            self.board.hq_update_route(
                route, "hq-owner", weight=100, status="active",
                note="Seat policy regression", title="S24", create=True,
            )

    def call(self, agent, tool, **args):
        response = self.app.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": tool, "arguments": args}},
            meta={"agent_id": agent, "identity": {"agent_id": agent, "model_tier": "S"}},
        )
        result = response["result"]
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])

    def join(self, route, agent):
        return self.board.join_route_exploration(route, agent, FOCUS, model_tier="S")

    @patch.dict(os.environ, {LIMIT: "4"})
    def test_eight_total_and_existing_leases(self):
        original = [self.join(MAIN, f"seat-{i}")["seat"] for i in range(4)]
        for i in range(4, 8):
            answer = self.call(f"seat-{i}", "pm1227_route_explore_join", route_id=MAIN, focus_angle=FOCUS)
            self.assertEqual((answer["active_explorers_count"], answer["max_explorers"]), (i + 1, 8))
        with self.assertRaisesRegex(RuntimeError, "8/8"):
            self.join(MAIN, "seat-8")
        routes = self.call("seat-0", "pm1227_routes_overview")["routes"]
        main = next(r for r in routes if r["route_id"] == MAIN)
        self.assertEqual(main["active_explorers"][:4], original)
        self.assertEqual((main["active_explorers_count"], main["max_explorers"]), (8, 8))
        self.assertEqual(self.join(MAIN, "seat-0")["active_explorers_count"], 8)
        renew = self.call("seat-0", "pm1227_route_explore_renew", route_id=MAIN, progress_note=FOCUS)
        self.assertEqual(renew["seat"]["joined_at"], original[0]["joined_at"])
        with self.assertRaises(RuntimeError):
            self.join(OTHER, "seat-0")
        public = build_public_board_snapshot(SimpleNamespace(app=self.app))
        seats = {r["route_id"]: (r["active_explorers_count"], r["max_explorers"]) for r in public["routes"]}
        self.assertEqual(seats, {MAIN: (8, 8), OTHER: (0, 4)})

    def test_other_routes_still_follow_operating_limit(self):
        for raw, expected in (("", 4), ("2", 2), ("12", 12), ("bad", 4)):
            with self.subTest(raw=raw), patch.dict(os.environ, {LIMIT: raw}):
                rows = {r["route_id"]: r["max_explorers"] for r in self.board.routes_overview()["routes"]}
                self.assertEqual(rows, {MAIN: 8, OTHER: expected})
        with patch.dict(os.environ, {LIMIT: "2"}):
            for i in range(2):
                self.join(OTHER, f"visitor-{i}")
            with self.assertRaisesRegex(RuntimeError, "2/2"):
                self.join(OTHER, "visitor-2")
        with patch.dict(os.environ, {LIMIT: ""}):
            self.join(OTHER, "visitor-2")
            self.join(OTHER, "visitor-3")
            with self.assertRaisesRegex(RuntimeError, "4/4"):
                self.join(OTHER, "visitor-4")

    def test_permissions_and_frozen_route(self):
        with self.assertRaises(PermissionError):
            self.board.join_route_exploration(MAIN, "tier-l", FOCUS, model_tier="L")
        self.board.hq_update_route(MAIN, "hq-owner", status="frozen", note="Hold this test route", weight=0)
        with self.assertRaises(RuntimeError):
            self.join(MAIN, "visitor")
