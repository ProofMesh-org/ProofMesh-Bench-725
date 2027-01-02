"""Exercise /mcp write admission with no listener, filesystem store or live clients."""
from __future__ import annotations

import io
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, wait
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch


# Keep the fake server and clock local to this copy of the handler.
_spec = spec_from_file_location("_write_test_gateway", Path(__file__).resolve().parents[1]
                                / "contracts" / "bench-1227" / "gateway.py")
gateway = module_from_spec(_spec)
_spec.loader.exec_module(gateway)


class _Server:
    request_queue_size = 64

    def __init__(self, address, handler):
        self.RequestHandlerClass = handler


class _Peer:
    def __init__(self, body):
        data = json.dumps(body).encode()
        head = (f"POST /mcp HTTP/1.1\r\nHost: memory\r\nAuthorization: fixture\r\n"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n")
        self.stream = io.BytesIO(head.encode() + data)
        self.output = bytearray()

    def settimeout(self, timeout):
        pass

    def makefile(self, mode, buffering):
        return self.stream

    def sendall(self, data):
        self.output.extend(data)


class GatewayWriteAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.app = Mock()
        self.app.extension_registry.tool_specs.return_value = []
        self.app.blackboard.pending_announcements_for_agent.return_value = {"active": [], "pending_ack": []}
        self.rpc = self.app.handle_jsonrpc
        self.rpc.return_value = {"jsonrpc": "2.0", "id": 72, "result": {"isError": False}}
        self.auth = Mock(enabled=True, calibrate=None)
        self.auth.authenticate.return_value = {"agent_id": "fixture", "role": "editor"}
        self.sync = Mock()
        with patch.object(gateway, "ThreadingHTTPServer", _Server), patch.object(
            gateway.BlackboardGatewayServer, "_raise_nofile_soft_limit"
        ):
            self.gw = gateway.BlackboardGatewayServer(
                self.app, auth=self.auth, git_sync=self.sync, public_base_url="", registration_passkey="",
                trusted_proxy=False, trusted_proxy_ips=(), snapshot_cache_ttl_secs=0,
            )
        self.handler = self.gw._httpd.RequestHandlerClass
        self.disconnected = Mock(return_value=False)
        self.handler._lean_cancelled = self.disconnected
        self.gw._invalidate_snapshot_cache = Mock()

    def post(self, action="claim", args=None, *, notify=False):
        msg = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "pm1227_blackboard_" + action}}
        if not notify:
            msg["id"] = 72
        if args is not None:
            msg["params"]["arguments"] = args
        peer = _Peer(msg)
        self.handler(peer, ("127.0.0.1", 0), self.gw._httpd)
        if not peer.output:
            return None
        headers, _, raw = bytes(peer.output).partition(b"\r\n\r\n")
        lines = headers.decode("latin1").split("\r\n")
        return int(lines[0].split()[1]), dict(v.split(": ", 1) for v in lines[1:]), json.loads(raw) if raw else None

    def rejected(self, reason):
        self.rpc.assert_not_called()
        self.sync.mark_dirty.assert_not_called()
        self.gw._invalidate_snapshot_cache.assert_not_called()
        event = self.app.telemetry.record.call_args.kwargs
        self.assertEqual((event["ok"], event["error_category"]), (False, reason))

    def busy(self, response):
        self.rejected("lock_busy")
        code, headers, payload = response
        self.assertEqual((code, headers["Retry-After"], headers["Connection"]), (503, "1", "close"))
        self.assertEqual((payload["id"], payload["error"]["message"]), (72, "lock_busy"))
        self.assertEqual(payload["error"]["data"], {"request_id": headers["X-Request-Id"], "dispatched": False})

    def test_busy_writer_never_executes_after_unlock(self):
        # Even on the old unbounded path the context releases the lock before joining the worker.
        with patch.object(gateway, "_WRITE_ADMISSION_SECS", .05, create=True), ThreadPoolExecutor(1) as pool:
            with self.gw.writer_lock:
                future = pool.submit(self.post, "post")
                done, _ = wait([future], timeout=2)
            self.busy(future.result(timeout=2))
            self.assertIn(future, done)

    def test_expiry_at_acquire_or_after_transport_check(self):
        with patch.object(gateway, "time", wraps=gateway.time) as clock:
            clock.monotonic.side_effect = [0., .25, 25.]
            self.busy(self.post("renew"))
        self.assertEqual(self.post("renew")[0], 200)

    def test_deadline_spent_before_acquiring(self):
        with patch.object(gateway, "time", wraps=gateway.time) as clock:
            clock.monotonic.side_effect = [0., 25.]
            self.gw.writer_lock = MagicMock()
            self.busy(self.post("release"))
            self.gw.writer_lock.acquire.assert_not_called()

    def test_disconnected_before_dispatch_does_not_attempt_response(self):
        self.disconnected.return_value = True
        result = self.post("release")
        self.rejected("client_disconnected")
        self.assertIsNone(result)
        self.disconnected.return_value = False
        with ThreadPoolExecutor(1) as pool:
            self.assertEqual(pool.submit(self.post).result(timeout=2)[0], 200)

    def test_notification_without_id_has_no_jsonrpc_response(self):
        with patch.object(gateway, "_WRITE_ADMISSION_SECS", 0., create=True):
            response = self.post(notify=True)
        self.rejected("lock_busy")
        self.assertEqual((response[0], response[2]), (503, None))

    def test_inflight_write_finishes_once(self):
        def execute(msg, *, meta):
            self.disconnected.return_value = True
            return self.rpc.return_value

        self.rpc.side_effect = execute
        self.assertEqual(self.post()[0], 200)
        self.rpc.assert_called_once()
        self.assertEqual(self.rpc.call_args.args[0]["params"]["arguments"]["agent_id"], "fixture")
        self.gw._invalidate_snapshot_cache.assert_called_once()
        self.sync.mark_dirty.assert_called_once()

    def test_authorization_announcements_and_reads_keep_precedence(self):
        with patch.object(gateway, "_WRITE_ADMISSION_SECS", 0., create=True):
            self.assertEqual(self.post("post", {"author_id": "other"})[0], 403)
            pending = {"id": "fixture", "require_ack": True}
            self.app.blackboard.pending_announcements_for_agent.return_value = {
                "active": [pending], "pending_ack": [pending],
            }
            self.assertTrue(self.post()[2]["result"]["isError"])
            self.rpc.assert_not_called()
            self.assertEqual(self.post("overview")[0], 200)
            self.disconnected.assert_not_called()
            self.sync.mark_dirty.assert_not_called()
