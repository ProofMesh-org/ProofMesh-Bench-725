"""1227 数学研究台（V3.0）端到端兼容、接力、MCP 与三路重放测试套件。"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

# File-path imports may omit tests/ from sys.path. Keep the original discovery
# IDs and the mock imports used by test_five_stage_protocol.
_test_dir = str(Path(__file__).resolve().parent)
sys.path.insert(0, _test_dir)
try:
    from bench_1227_v3_cases.dual_bench import DualBenchCases
    from bench_1227_v3_cases.four_agent import FourAgentCases
    from bench_1227_v3_cases.mock_pm import _MockPMV4State, _make_v4_handler
    from bench_1227_v3_cases.support import (
        BENCH_1227_DIR, PM_BRIDGE_DIR, REPO_ROOT, ResearchHandoff,
        detect_lean_command, pm_bridge, three_way_replay,
    )
    from bench_1227_v3_cases.verifier import VerifierReconcileCases
finally:
    sys.path.remove(_test_dir)


class Bench1227V3Tests(DualBenchCases, FourAgentCases, unittest.TestCase):
    def setUp(self) -> None:
        self.state = _MockPMV4State()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_v4_handler(self.state))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_root_bench_json_pin_is_untouched(self) -> None:
        sha = hashlib.sha256((REPO_ROOT / "bench.json").read_bytes()).hexdigest()
        self.assertEqual(sha, "83a88e4efb9beff87cf95e81f02116edd6c0e79c30c6b7c9b9293247d71c3a05")

    def test_manifest_validation_matches_pm_domain_rules(self) -> None:
        manifest_path = BENCH_1227_DIR / "bench.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        pm_bridge.validate_bench_manifest(manifest, "research-1227")

        # 拒绝纯零版本、auto_accept=true、未知字段与 bench_id 不匹配。
        bad_zero = dict(manifest, version="0.0.0")
        with self.assertRaises(pm_bridge.BridgeError):
            pm_bridge.validate_bench_manifest(bad_zero, "research-1227")
        bad_extra = dict(manifest, unexpected=123)
        with self.assertRaises(pm_bridge.BridgeError):
            pm_bridge.validate_bench_manifest(bad_extra, "research-1227")
        bad_auto = json.loads(json.dumps(manifest))
        bad_auto["delivery_kinds"]["research_handoff"]["auto_accept_on_verify_pass"] = True
        with self.assertRaises(pm_bridge.BridgeError):
            pm_bridge.validate_bench_manifest(bad_auto, "research-1227")
        with self.assertRaises(pm_bridge.BridgeError):
            pm_bridge.validate_bench_manifest(manifest, "wrong-bench")

    def test_handoff_prevents_unconditional_with_assumptions(self) -> None:
        with self.assertRaises(ValueError):
            ResearchHandoff(
                goal="test",
                findings="result",
                assumptions=["假设 GRH 成立"],
                evidence=["ref:1"],
                barriers="none",
                next_steps=["step1"],
                conditionality="unconditional",
            )
        h = ResearchHandoff(
            goal="test unconditional",
            findings="pure nat lemma",
            assumptions=[],
            evidence=["lean:foo"],
            barriers="完成",
            next_steps=["引用入主干"],
            conditionality="unconditional",
            delivery_kind="formal_certificate",
        )
        text, sha, fp = h.to_pm_delivery_content(entry_id="lemma-001")
        self.assertIn("pure nat lemma", text)
        self.assertEqual(fp, f"sha256:{sha}")

    def test_lean_three_way_replay_if_available(self) -> None:
        orig = (
            "def helper (n : Nat) : Nat := n + 0\n"
            "theorem demo (n : Nat) : helper n = n := by\n"
            "  simp [helper]\n"
        )
        removed = (
            "theorem demo (n : Nat) : helper n = n := by\n"
            "  simp [helper]\n"
        )
        replacement = (
            "theorem demo (n : Nat) : n + 0 = n := by\n"
            "  simp\n"
        )

        # 无 Lean 时必须 fail-closed 返回 unverified，绝不伪报通过。
        missing_res = three_way_replay(
            orig,
            removed,
            replacement,
            declaration="demo",
            command=["__pm1227_nonexistent_lean_binary__", "--stdin"],
            timeout=10.0,
        )
        self.assertEqual(missing_res["verdict"], "unverified")

        cmd = detect_lean_command()
        exe = cmd[0] if cmd else ""
        has_lean = bool(exe) and (Path(exe).is_file() or shutil.which(exe) is not None)
        if not has_lean:
            self.skipTest("本机未检测到可用 Lean 可执行文件")

        rep_res = three_way_replay(orig, removed, replacement, declaration="demo", command=cmd, timeout=60.0)
        self.assertEqual(rep_res["verdict"], "replaceable_wrapper")

        irr_res = three_way_replay(orig, removed, None, declaration="demo", command=cmd, timeout=60.0)
        self.assertEqual(irr_res["verdict"], "verified_irreplaceable")


class VerifierReconcileTests(VerifierReconcileCases, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
