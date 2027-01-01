"""Local resource limits and protocol behavior on in-memory HTTP streams."""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "contracts" / "bench-1227"))
import gateway  # noqa: E402


class _Peer:
    """Minimal stdlib handler socket interface without a listener."""

    def __init__(self, wire):
        self.stream = io.BytesIO(wire)
        self.sent = bytearray()
        self.idle = None

    def settimeout(self, timeout):
        self.idle = timeout

    def makefile(self, mode, size):
        return self.stream

    def sendall(self, data):
        self.sent.extend(data)


class GatewayBoundsTests(unittest.TestCase):
    def gateway(self, *, ttl=0.0, idle="1", slots="2"):
        env = {
            "PM1227_HTTP_IDLE_TIMEOUT_SECS": idle,
            "PM1227_HTTP_MAX_CONNECTIONS": slots,
            "PM1227_SNAPSHOT_CACHE_TTL_SECS": "",
            "PM1227_SNAPSHOT_MIN_REFRESH_SECS": "0",
            "PM1227_JOIN_PASSKEY": "",
        }
        app = Mock(blackboard=None)
        app.handle_jsonrpc.return_value = {"jsonrpc": "2.0", "id": 1, "result": {}}
        with (
            patch.dict(os.environ, env),
            patch.object(ThreadingHTTPServer, "server_bind"),
            patch.object(ThreadingHTTPServer, "server_activate"),
            patch.object(gateway.BlackboardGatewayServer, "_raise_nofile_soft_limit"),
        ):
            gw = gateway.BlackboardGatewayServer(app, auth=Mock(enabled=False), snapshot_cache_ttl_secs=ttl)
        self.addCleanup(gw._httpd.server_close)
        return gw

    def request(self, gw, headers="", content=b"", start="POST /mcp", stream=None):
        peer = _Peer(f"{start} HTTP/1.1\r\nHost: localhost\r\n{headers}\r\n".encode() + content)
        if stream is not None:
            peer.stream = stream
        gw._httpd.RequestHandlerClass(peer, ("127.0.0.1", 0), gw._httpd)
        return peer

    def test_idle_is_a_socket_option_and_work_can_take_longer(self):
        gw = self.gateway(idle="0.1")

        def builder(gw):
            time.sleep(0.14)
            return {"ok": True}

        with patch.object(gateway, "build_public_board_snapshot", side_effect=builder):
            peer = self.request(gw, start="GET /api/public-board")
        self.assertEqual(peer.idle, 0.1)
        self.assertEqual(json.loads(peer.sent.partition(b"\r\n\r\n")[2]), {"ok": True})

    def test_bounded_settings(self):
        for idle, slots in (("0", "bad"), ("inf", "0"), ("nan", "-1"), ("999", "9999999"), ("bad", "2")):
            gw = self.gateway(idle=idle, slots=slots)
            self.assertTrue(0 < gw._http_idle_timeout <= 120)
            self.assertTrue(0 < gw._http_max_connections <= 512)

    def test_slots_released_on_start_failure_worker_error_and_completion(self):
        server = self.gateway(slots="1")._httpd
        address = ("127.0.0.1", 0)
        with (
            patch.object(ThreadingHTTPServer, "process_request") as launch,
            patch.object(ThreadingHTTPServer, "process_request_thread") as finish,
            patch.object(server, "shutdown_request") as close,
        ):
            launch.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                server.process_request(Mock(), address)
            launch.side_effect = None
            for fail in (True, False, False):
                peer, refused = Mock(), Mock()
                server.process_request(peer, address)
                launch.assert_called_with(peer, address)
                server.process_request(refused, address)
                self.assertIn(b"503", refused.send.call_args.args[0])
                close.assert_called_with(refused)
                finish.side_effect = OSError if fail else None
                if fail:
                    with self.assertRaises(OSError):
                        server.process_request_thread(peer, address)
                else:
                    server.process_request_thread(peer, address)

    def test_early_responses_close_when_body_is_unread(self):
        gw = self.gateway()
        gw.auth.enabled = True
        gw.auth.authenticate.return_value = None
        for path, status in (
            ("POST /register", 404), ("POST /mcp", 401), ("POST /else", 404),
            ("POST /admin/risk-resolve", 401), ("GET /board", 200), ("GET /models", 200),
        ):
            with self.subTest(path=path):
                peer = self.request(gw, "Content-Length: 2\r\n", b"{}", path)
                self.assertTrue(peer.sent.startswith(f"HTTP/1.1 {status}".encode()))
                self.assertIn(b"Connection: close\r\n", peer.sent)
                self.assertEqual(peer.sent.count(b"HTTP/1.1 "), 1)
        gw.app.handle_jsonrpc.assert_not_called()

    def test_framing_and_short_reads_never_dispatch(self):
        gw = self.gateway()
        for framing, status in (
            ("Transfer-Encoding: chunked", 400),
            ("Expect: 100-continue\r\nTransfer-Encoding: identity", 400),
            ("Content-Length: 2\r\nContent-Length: 2", 400),
            ("Content-Length: -1", 400), ("Content-Length: 3", 400),
            ("Content-Length: 0", 413), ("Content-Length: 9999999", 413),
        ):
            with self.subTest(framing=framing):
                peer = self.request(gw, framing + "\r\n", b"{}")
                self.assertTrue(peer.sent.startswith(f"HTTP/1.1 {status}".encode()))
                self.assertIn(b"Connection: close\r\n", peer.sent)
        gw.app.handle_jsonrpc.assert_not_called()

    def test_header_budget_and_socket_interruptions(self):
        gw = self.gateway()
        peer = self.request(gw, ("X-Test: " + "x" * 8192 + "\r\n") * 16)
        self.assertTrue(peer.sent.startswith(b"HTTP/1.1 431"))
        for interrupted in ("readline", "read"):
            stream = Mock(wraps=io.BytesIO(b"POST /mcp HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}"))
            getattr(stream, interrupted).side_effect = TimeoutError
            peer = self.request(gw, stream=stream)
            if interrupted == "read":
                self.assertIn(b"Connection: close\r\n", peer.sent)
        gw.app.handle_jsonrpc.assert_not_called()

    def test_complete_body_keeps_http11_and_original_tool_dispatch(self):
        gw = self.gateway()
        name = "x" * 180
        raw = json.dumps({"method": "tools/call", "params": {"name": name}}).encode()
        headers = f"Content-Length: {len(raw)}\r\nX-Retry-Count: {1 << 64}\r\n"
        headers += "".join(f"X-{key}: {name}\r\n" for key in ("Model-Id", "Baton-Id", "Relay-Arm"))
        peer = self.request(gw, headers, raw)
        gw.app.handle_jsonrpc.assert_called_once()
        call = gw.app.handle_jsonrpc.call_args
        self.assertEqual(call.args[0]["params"]["name"], name)
        for key in ("model_id", "baton_id", "arm"):
            self.assertLessEqual(len(call.kwargs["meta"][key]), 128)
        self.assertEqual(call.kwargs["meta"]["retry_count"], 0)
        self.assertTrue(peer.sent.startswith(b"HTTP/1.1 200"))
        self.assertNotIn(b"Connection: close", peer.sent)

    def test_profile_validation_eviction_and_cleanup(self):
        gw = self.gateway()
        self.assertEqual(gw._agent_profile("bad!")[0], 400)
        with patch.object(gateway, "build_public_agent_profile", return_value=(404, {})) as build:
            for i in range(130):
                gw._agent_profile(f"agent-{i}")
            self.assertEqual(len(gw._agent_profile_cache), 128)
            self.assertFalse(gw._agent_profile_build_locks)
            gw._invalidate_snapshot_cache()
            self.assertFalse(gw._agent_profile_cache)
            build.side_effect = OSError
            with self.assertRaises(OSError):
                gw._agent_profile("agent-error")
            self.assertFalse(gw._agent_profile_build_locks)

    def test_profile_invalidation_does_not_replace_active_lock_or_restore_old_value(self):
        gw = self.gateway()
        entered = threading.Event()
        release = threading.Event()

        def profile(gw, agent):
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(3))
                return 200, {"version": 1}
            return 200, {"version": 2}

        with patch.object(gateway, "build_public_agent_profile", side_effect=profile) as build:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(gw._agent_profile, "alias")
                self.assertTrue(entered.wait(3))
                gw._invalidate_snapshot_cache()
                self.assertEqual(len(gw._agent_profile_build_locks), 1)
                second = pool.submit(gw._agent_profile, "alias")
                release.set()
                self.assertEqual(first.result(timeout=3)[1]["version"], 1)
                self.assertEqual(second.result(timeout=3)[1]["version"], 2)
            self.assertEqual(gw._agent_profile("alias")[1]["version"], 2)
            self.assertEqual(build.call_count, 2)
            self.assertFalse(gw._agent_profile_build_locks)

    def test_dashboard_default_is_short_and_explicit_zero_is_respected(self):
        for ttl, expected in ((None, 1), (0.0, 2)):
            gw = self.gateway(ttl=ttl)
            build = Mock(return_value={"ok": True})
            gw._get_cached_snapshot("blackboard", build)
            gw._get_cached_snapshot("blackboard", build)
            self.assertEqual(build.call_count, expected)
            gw._invalidate_snapshot_cache()
            gw._get_cached_snapshot("blackboard", build)
            self.assertEqual(build.call_count, expected + 1)
