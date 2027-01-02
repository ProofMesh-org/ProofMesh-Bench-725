"""网关快照 singleflight 防击穿锁与在线 Lean 白名单/超时门禁测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class GatewaySingleflightAndLeanGuardTests(unittest.TestCase):
    def _make_app(self, root: Path) -> Research1227App:
        kb = root / "kb"
        for d in (
            "blackboard",
            "kb/v3/_drafts",
            "kb/v3/problems",
            "kb/v3/routes",
            "kb/v3/lemmas",
            "kb/v3/conjectures",
            "kb/v3/barriers",
            "kb/v3/counterexamples",
            "kb/v3/experiments",
            "kb/v3/tools",
            "kb/v3/references",
            "kb/v3/handoffs",
            "tools",
        ):
            (kb / d).mkdir(parents=True, exist_ok=True)
        (kb / "tools" / "registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
        return Research1227App(blackboard=BlackboardStore(kb), telemetry_path=root / "tel.jsonl")

    def test_snapshot_singleflight_and_min_refresh_debounce(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = self._make_app(Path(td))
            with patch.dict(os.environ, {"PM1227_SNAPSHOT_MIN_REFRESH_SECS": "5"}):
                gw = BlackboardGatewayServer(app, port=0, auth=GatewayAuth({}), snapshot_cache_ttl_secs=10.0)
                self.addCleanup(gw.shutdown)
            calls = 0
            lock = threading.Lock()

            def slow_builder() -> dict[str, int]:
                nonlocal calls
                with lock:
                    calls += 1
                    n = calls
                time.sleep(0.15)
                return {"build": n}

            results: list[dict[str, int]] = []
            threads = [threading.Thread(target=lambda: results.append(gw._get_cached_snapshot("probe", slow_builder))) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

            self.assertEqual(calls, 1, "8 个并发请求应只触发 1 次 builder（singleflight）")
            self.assertEqual(len(results), 8)
            self.assertTrue(all(r["build"] == 1 for r in results))

            # 写入失效后仍在 min_refresh 窗口内 -> 复用旧快照不立刻重算
            gw._invalidate_snapshot_cache()
            cached = gw._get_cached_snapshot("probe", slow_builder)
            self.assertEqual(calls, 1)
            self.assertEqual(cached["build"], 1)

    def test_shutdown_without_start_closes_listener_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gw = BlackboardGatewayServer(self._make_app(Path(td)), port=0, auth=GatewayAuth({}))
            with patch.object(gw._httpd, "shutdown") as stop_loop:
                gw.shutdown()
                gw.shutdown()
                stop_loop.assert_not_called()
            self.assertEqual(gw._httpd.fileno(), -1)
            with self.assertRaises(RuntimeError):
                gw.start_background()

    def test_shutdown_immediately_after_start(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gw = BlackboardGatewayServer(self._make_app(Path(td)), port=0, auth=GatewayAuth({}))
            self.addCleanup(gw.shutdown)
            thread = gw.start_background()
            closer = threading.Thread(target=gw.shutdown, daemon=True)
            closer.start()
            closer.join(timeout=5)
            thread.join(timeout=5)
            self.assertFalse(closer.is_alive())
            self.assertFalse(thread.is_alive())
            self.assertEqual(gw._httpd.fileno(), -1)

    def test_sync_start_failure_still_closes_listener(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sync = Mock()
            sync.start.side_effect = OSError("sync failed")
            gw = BlackboardGatewayServer(self._make_app(Path(td)), port=0, auth=GatewayAuth({}), git_sync=sync)
            with patch.object(gw._httpd, "shutdown") as stop_loop:
                with self.assertRaisesRegex(OSError, "sync failed"):
                    gw.start_background()
                stop_loop.assert_not_called()
            gw.shutdown()
            sync.stop.assert_called_once_with()
            self.assertEqual(gw._httpd.fileno(), -1)

    def test_serve_failure_does_not_wait_for_itself(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gw = BlackboardGatewayServer(self._make_app(Path(td)), port=0, auth=GatewayAuth({}))
            with patch.object(gw._httpd, "serve_forever", side_effect=OSError("serve failed")), \
                    patch.object(gw._httpd, "shutdown") as stop_loop:
                with self.assertRaisesRegex(OSError, "serve failed"):
                    gw.serve_forever()
                stop_loop.assert_not_called()
            self.assertEqual(gw._httpd.fileno(), -1)

    def test_lean_verify_allowlist_and_timeout_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = self._make_app(Path(td))
            observed: dict[str, object] = {}

            def fake_verify(source: str, declaration: str, command: object = None, timeout: float | None = None) -> dict[str, object]:
                observed["timeout"] = timeout
                return {"ok": True, "status": "kernel_checked", "exit_code": 0, "axioms": [], "stdout": "", "stderr": ""}

            req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "pm1227_lean_verify",
                    "arguments": {"source": "theorem t : True := trivial", "declaration": "t", "timeout_secs": 300},
                },
            }
            with (
                patch.dict(os.environ, {"PM1227_LEAN_ALLOWLIST": "hq-owner,special-node", "PM1227_LEAN_MAX_TIMEOUT_SECS": "60"}),
                patch("mcp_server.verify_lean_source", side_effect=fake_verify),
            ):
                # 非白名单普通节点被立刻拦截
                resp_deny = app.handle_jsonrpc(req, meta={"agent_id": "random-agent", "identity": {"agent_id": "random-agent", "can_curate": False}})
                self.assertTrue(resp_deny["result"]["isError"])
                body_deny = json.loads(resp_deny["result"]["content"][0]["text"])
                self.assertEqual(body_deny["reason"], "lean_verify_restricted")
                self.assertNotIn("timeout", observed)

                # 白名单节点放行且 timeout 被硬顶至 60s
                resp_ok = app.handle_jsonrpc(req, meta={"agent_id": "special-node", "identity": {"agent_id": "special-node", "can_curate": False}})
                self.assertFalse(resp_ok["result"]["isError"])
                self.assertEqual(observed["timeout"], 60.0)

                # can_curate HQ 节点自动放行
                observed.clear()
                resp_hq = app.handle_jsonrpc(req, meta={"agent_id": "hq-other", "identity": {"agent_id": "hq-other", "can_curate": True}})
                self.assertFalse(resp_hq["result"]["isError"])
                self.assertEqual(observed["timeout"], 60.0)


if __name__ == "__main__":
    unittest.main()
