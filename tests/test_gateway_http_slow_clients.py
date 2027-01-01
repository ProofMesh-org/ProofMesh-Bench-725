"""Real-socket behavior of the gateway with slow, idle and trickling HTTP peers."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

BENCH_DIR = Path(__file__).resolve().parents[1] / "contracts" / "bench-1227"
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

import gateway  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402

_GET = b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n"


def _make_app(root: Path) -> Research1227App:
    kb = root / "kb"
    for d in ("blackboard", "kb/v3/_drafts", "kb/v3/handoffs", "tools"):
        (kb / d).mkdir(parents=True, exist_ok=True)
    (kb / "tools" / "registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
    return Research1227App(blackboard=BlackboardStore(kb), telemetry_path=root / "tel.jsonl")


_LEFTOVER: "weakref.WeakKeyDictionary[socket.socket, bytes]" = weakref.WeakKeyDictionary()


def _read_response(s: socket.socket) -> bytes:
    """Read exactly one Content-Length framed response; keep any pipelined surplus for the next call."""
    buf = _LEFTOVER.pop(s, b"")
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(65536)
        if not chunk:
            return buf
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    length = next(
        int(line.split(b":", 1)[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")
    )
    while len(body) < length:
        chunk = s.recv(65536)
        if not chunk:
            break
        body += chunk
    if len(body) > length:
        _LEFTOVER[s] = body[length:]
    return head + b"\r\n\r\n" + body[:length]


def _closed_by_server_within(s: socket.socket, budget: float) -> float | None:
    """Seconds until the server closes the connection, or None if it stays open for ``budget``."""
    t0 = time.monotonic()
    s.settimeout(budget)
    try:
        while s.recv(65536):
            pass
    except socket.timeout:
        return None
    except OSError:
        pass
    return time.monotonic() - t0


class _LiveGateway(unittest.TestCase):
    env: dict[str, str] = {}

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        env = {"PM1227_SNAPSHOT_CACHE_TTL_SECS": "", "PM1227_JOIN_PASSKEY": "", **self.env}
        with patch.dict(os.environ, env):
            self.gw = BlackboardGatewayServer(_make_app(Path(td.name)), port=0, auth=GatewayAuth({}))
        self.gw.start_background()
        self.addCleanup(self.gw.shutdown)
        self.addr = self.gw.server_address

    def connect(self) -> socket.socket:
        s = socket.create_connection(self.addr, timeout=10)
        self.addCleanup(s.close)
        return s


class HeaderDeadlineTests(_LiveGateway):
    # Idle and header limits far apart, so a header deadline that fell back to idle would fail.
    env = {"PM1227_HTTP_IDLE_TIMEOUT_SECS": "5", "PM1227_HTTP_HEADER_TIMEOUT_SECS": "0.6"}

    def test_header_trickle_is_cut_at_the_header_deadline(self) -> None:
        s = self.connect()
        t0 = time.monotonic()
        try:
            # Each byte arrives well within the idle timeout; only the overall deadline stops it.
            for byte in b"GET /healthz HTTP/1.1\r\nX-Slow: " + b"a" * 40:
                s.sendall(bytes([byte]))
                time.sleep(0.1)
                if time.monotonic() - t0 > 4:
                    break
        except OSError:
            pass
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 3.0, "the 0.6 s header deadline must fire well before the 5 s idle timeout")

    def test_idle_wait_is_not_charged_to_the_header_deadline(self) -> None:
        s = self.connect()
        time.sleep(1.2)  # longer than the 0.6 s header deadline, shorter than the 5 s idle timeout
        s.sendall(_GET)
        self.assertTrue(_read_response(s).startswith(b"HTTP/1.1 200"))
        # Keep-alive: a second request on the same socket is served too.
        s.sendall(_GET)
        self.assertTrue(_read_response(s).startswith(b"HTTP/1.1 200"))


class IdleShorterThanHeaderTests(_LiveGateway):
    env = {"PM1227_HTTP_IDLE_TIMEOUT_SECS": "0.5", "PM1227_HTTP_HEADER_TIMEOUT_SECS": "5"}

    def test_stalled_request_line_is_cut_at_the_idle_timeout(self) -> None:
        # Each recv is still bounded by the idle timeout inside the longer header deadline.
        s = self.connect()
        s.sendall(b"G")
        elapsed = _closed_by_server_within(s, 4.0)
        self.assertIsNotNone(elapsed)
        self.assertLess(elapsed, 1.5)

    def test_idle_after_a_response_releases_the_slot_without_lingering(self) -> None:
        linger = patch.object(gateway, "_LINGER_SECS", 3.0)
        linger.start()
        self.addCleanup(linger.stop)
        s = self.connect()
        s.sendall(_GET)
        self.assertTrue(_read_response(s).startswith(b"HTTP/1.1 200"))
        t0 = time.monotonic()
        deadline = t0 + 4
        while self.gw._http_slots._active and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.gw._http_slots._active, 0)
        # Idle timeout 0.5 s; a needless (here 3 s) linger would push this past 3.5 s.
        self.assertLess(time.monotonic() - t0, 2.5)

    def test_silent_connection_is_closed_and_its_slot_released(self) -> None:
        s = self.connect()
        elapsed = _closed_by_server_within(s, 4.0)
        self.assertIsNotNone(elapsed)
        self.assertLess(elapsed, 1.5)
        deadline = time.monotonic() + 2
        while self.gw._http_slots._active and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.gw._http_slots._active, 0)


def _trickle_body(s: socket.socket, head: bytes, per_byte: float = 0.15, budget: float = 6.0) -> tuple[bytes, float]:
    """Send ``head`` then one body byte every ``per_byte`` s; return what came back and when."""
    s.sendall(head)
    t0 = time.monotonic()
    data = b""
    s.settimeout(0.05)
    try:
        while time.monotonic() - t0 < budget:
            s.sendall(b"{")
            time.sleep(per_byte)
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            data += chunk
    except OSError:
        pass
    return data, time.monotonic() - t0


class BodyDeadlineTests(_LiveGateway):
    env = {"PM1227_HTTP_IDLE_TIMEOUT_SECS": "1.5"}

    def test_trickled_mcp_body_gets_408_request_timeout(self) -> None:
        # 0.15 s per byte never trips the 1.5 s idle timeout; the body deadline does.
        data, elapsed = _trickle_body(self.connect(), b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 200\r\n\r\n")
        self.assertLess(elapsed, 3.5)
        self.assertEqual(data.count(b"HTTP/1.1 "), 1, data)
        self.assertTrue(data.startswith(b"HTTP/1.1 408"), data[:80])
        self.assertIn(b"connection: close", data.lower())
        self.assertIn(b'"request_timeout"', data)
        self.assertNotIn(b"-32700", data)


class RegisterBodyDeadlineTests(unittest.TestCase):
    def test_trickled_json_body_gets_408_not_invalid_json(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        tokens = root / "tokens.json"
        tokens.write_text(json.dumps({"tok-hq": {"agent_id": "hq-admin", "can_curate": True}}), encoding="utf-8")
        with patch.dict(os.environ, {"PM1227_HTTP_IDLE_TIMEOUT_SECS": "1.5", "PM1227_JOIN_PASSKEY": ""}):
            gw = BlackboardGatewayServer(
                _make_app(root), port=0, auth=GatewayAuth(token_file=tokens), registration_passkey="cohort-pass",
            )
        gw.start_background()
        self.addCleanup(gw.shutdown)
        s = socket.create_connection(gw.server_address, timeout=10)
        self.addCleanup(s.close)
        data, elapsed = _trickle_body(s, b"POST /register HTTP/1.1\r\nHost: x\r\nContent-Length: 200\r\n\r\n")
        self.assertLess(elapsed, 3.5)
        self.assertTrue(data.startswith(b"HTTP/1.1 408"), data[:80])
        self.assertIn(b'"request_timeout"', data)
        self.assertNotIn(b"invalid_json", data)


class LoadSheddingTests(_LiveGateway):
    env = {"PM1227_HTTP_IDLE_TIMEOUT_SECS": "5", "PM1227_HTTP_MAX_CONNECTIONS": "4"}

    def _hold_idle(self, n: int) -> list[socket.socket]:
        held = []
        for _ in range(n):
            s = self.connect()
            s.sendall(_GET)
            self.assertTrue(_read_response(s).startswith(b"HTTP/1.1 200"))
            held.append(s)
        return held

    def test_keepalive_offered_while_below_three_quarters(self) -> None:
        self._hold_idle(1)
        s = self.connect()
        s.sendall(_GET)
        resp = _read_response(s)
        self.assertNotIn(b"connection: close", resp.lower())
        self.assertIn(b"keep-alive: timeout=4", resp.lower())

    def test_busy_server_asks_peers_to_close_instead_of_starving_newcomers(self) -> None:
        self._hold_idle(2)
        s = self.connect()  # third of four slots: at the 3/4 threshold
        s.sendall(_GET)
        resp = _read_response(s)
        self.assertTrue(resp.startswith(b"HTTP/1.1 200"))
        self.assertIn(b"connection: close", resp.lower())
        self.assertIsNotNone(_closed_by_server_within(s, 2.0))


class SlowReaderTests(_LiveGateway):
    env = {"PM1227_HTTP_IDLE_TIMEOUT_SECS": "1"}

    def test_non_reading_client_releases_its_slot_at_the_write_deadline(self) -> None:
        # At the default 16 KiB/s the overall deadline for 6 MB is minutes away; only the
        # per-chunk idle bound (min(idle, remaining)) lets a never-reading client go quickly.
        big = {"ok": True, "blob": "x" * 6_000_000}
        with patch.object(gateway, "build_public_board_snapshot", lambda gw: big):
            s = socket.socket()
            self.addCleanup(s.close)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            s.connect(self.addr)
            s.sendall(b"GET /api/public-board HTTP/1.1\r\nHost: x\r\n\r\n")
            t0 = time.monotonic()
            while not self.gw._http_slots._active and time.monotonic() - t0 < 3:
                time.sleep(0.01)  # wait until the server has taken the connection
            self.assertEqual(self.gw._http_slots._active, 1)
            while self.gw._http_slots._active and time.monotonic() - t0 < 8:
                time.sleep(0.05)
            self.assertEqual(self.gw._http_slots._active, 0)
            self.assertLess(time.monotonic() - t0, 4.0)

    def test_http09_request_line_is_closed_without_a_traceback(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            s = self.connect()
            s.sendall(b"GET /healthz\r\n")
            self.assertIsNotNone(_closed_by_server_within(s, 3.0))
            time.sleep(0.2)
        self.assertNotIn("Traceback", err.getvalue())

    def test_steady_slow_reader_receives_the_full_response(self) -> None:
        big = {"ok": True, "blob": "x" * 6_000_000}
        expected = len(json.dumps(big).encode())
        with patch.object(gateway, "build_public_board_snapshot", lambda gw: big):
            s = socket.socket()
            self.addCleanup(s.close)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            s.settimeout(10)
            s.connect(self.addr)
            s.sendall(b"GET /api/public-board HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            buf = b""
            t0 = time.monotonic()
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                time.sleep(0.05)  # ~1.3 MB/s: never idle for 1 s, but the whole body takes several seconds
        body = buf.partition(b"\r\n\r\n")[2]
        self.assertGreater(time.monotonic() - t0, 2.0, "test must outlast the idle period by a wide margin")
        self.assertEqual(len(body), expected)


    def test_slow_reader_is_cut_by_the_overall_response_deadline(self) -> None:
        # End to end: with the rate term made negligible the overall deadline equals the 1 s idle
        # value, and a reader that never idles for 1 s is still cut off.
        big = {"ok": True, "blob": "x" * 6_000_000}
        with (
            patch.object(gateway, "build_public_board_snapshot", lambda gw: big),
            patch.object(gateway, "_MIN_RESPONSE_BYTES_PER_SEC", 10_000_000),
        ):
            s = socket.socket()
            self.addCleanup(s.close)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            s.settimeout(10)
            s.connect(self.addr)
            s.sendall(b"GET /api/public-board HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            got = 0
            t0 = time.monotonic()
            try:
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    got += len(chunk)
                    time.sleep(0.05)
            except OSError:
                pass
        self.assertLess(got, 6_000_000)
        self.assertLess(time.monotonic() - t0, 5.0)

    def test_overall_response_deadline_is_max_of_idle_and_size_over_min_rate(self) -> None:
        # Deterministic: a fake clock advances 1/16 s (exact in binary) per 64 KiB chunk written.
        class _Clock:
            now = 100.0

            def monotonic(self) -> float:
                return self.now

        class _Writer:
            def __init__(self, clock: _Clock) -> None:
                self.clock, self.chunks = clock, 0

            def write(self, data: object) -> None:
                self.chunks += 1
                self.clock.now += 0.0625

        handler_cls = self.gw._httpd.RequestHandlerClass
        raw = b"x" * (100 * gateway._RESPONSE_CHUNK_BYTES)  # 6.55 MB = 100 chunks
        for rate, want in (
            (10**9, 16),  # rate term ~0: deadline = idle 1 s -> 16 chunks
            (len(raw) // 4, 64),  # deadline = size / rate = 4 s -> 64 chunks
            (1, 100),  # deadline effectively unbounded -> all chunks
        ):
            with self.subTest(rate=rate):
                clock = _Clock()
                h = handler_cls.__new__(handler_cls)
                h.wfile, h.close_connection = _Writer(clock), False
                with patch.object(gateway, "time", clock), patch.object(gateway, "_MIN_RESPONSE_BYTES_PER_SEC", rate):
                    h._write_body(raw)
                self.assertEqual(h.wfile.chunks, want)
                self.assertEqual(h.close_connection, want < 100)


class ProtocolCompatibilityTests(_LiveGateway):
    env = {"PM1227_HTTP_IDLE_TIMEOUT_SECS": "5", "PM1227_HTTP_HEADER_TIMEOUT_SECS": "0.5"}

    def test_pipelined_requests_each_get_a_response(self) -> None:
        s = self.connect()
        s.sendall(_GET * 3)
        time.sleep(0.5)  # let all three responses coalesce in the socket buffer before reading
        for _ in range(3):
            resp = _read_response(s)
            self.assertTrue(resp.startswith(b"HTTP/1.1 200"))
            self.assertEqual(resp.count(b"HTTP/1.1 "), 1)

    def test_expect_100_continue_body_wait_is_not_a_header_timeout(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
        s = self.connect()
        s.sendall(
            b"POST /mcp HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
        )
        s.settimeout(5)
        self.assertTrue(s.recv(64).startswith(b"HTTP/1.1 100"))
        time.sleep(1.0)  # longer than the 0.5 s header deadline
        s.sendall(body)
        self.assertTrue(_read_response(s).startswith(b"HTTP/1.1 200"))
        s.sendall(_GET)
        self.assertTrue(_read_response(s).startswith(b"HTTP/1.1 200"))

    def test_http10_keepalive_is_acknowledged(self) -> None:
        s = self.connect()
        s.sendall(b"GET /healthz HTTP/1.0\r\nConnection: keep-alive\r\n\r\n")
        resp = _read_response(s).lower()
        self.assertIn(b"connection: keep-alive", resp)
        self.assertIn(b"keep-alive: timeout=4", resp)

    def test_notification_204_keeps_the_connection(self) -> None:
        note = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
        s = self.connect()
        s.settimeout(5)
        s.sendall(b"POST /mcp HTTP/1.1\r\nHost: x\r\n" + f"Content-Length: {len(note)}\r\n\r\n".encode() + note)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(4096)
            if not chunk:
                break
            head += chunk
        self.assertTrue(head.startswith(b"HTTP/1.1 204"))
        self.assertNotIn(b"connection: close", head.lower())
        s.sendall(_GET)
        self.assertTrue(_read_response(s).startswith(b"HTTP/1.1 200"))


    def test_header_timeout_on_next_request_does_not_truncate_previous_response(self) -> None:
        # Response N is written; request N+1 then trickles past the header deadline. The server
        # closes with N+1's bytes unread, so it must linger or the kernel resets the connection
        # and drops the tail of response N.
        big = {"ok": True, "blob": "x" * 150_000}
        expected = len(json.dumps(big).encode())
        # A long linger window keeps the outcome independent of client scheduling; the
        # per-request-reset bug skips the linger entirely and still fails.
        with patch.object(gateway, "build_public_board_snapshot", lambda gw: big), \
                patch.object(gateway, "_LINGER_SECS", 10.0):
            s = socket.socket()
            self.addCleanup(s.close)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
            s.settimeout(10)
            s.connect(self.addr)
            s.sendall(b"GET /api/public-board HTTP/1.1\r\nHost: x\r\n\r\n")
            try:
                # ~0.85 s of trickle without reading: past the 0.5 s header deadline, within the 1 s
                # linger window. Not reading keeps part of response N queued on the server side.
                for byte in b"GET /healthz HTTP":
                    s.sendall(bytes([byte]))
                    time.sleep(0.05)
            except OSError:
                pass
            buf = b""
            try:
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            except ConnectionResetError:
                pass
        self.assertEqual(len(buf.partition(b"\r\n\r\n")[2]), expected)

    def test_lean_disconnect_probe_sees_live_and_closed_peers(self) -> None:
        # #177's cancellation probe peeks the raw socket; the buffered deadline reader must not hide it.
        import threading

        observed: list[bool] = []
        in_handler, peer_closed = threading.Event(), threading.Event()

        def fake_handle(msg, meta=None):
            probe = meta["lean_cancelled"]
            observed.append(probe())
            in_handler.set()
            peer_closed.wait(5)
            deadline = time.monotonic() + 3
            while not probe() and time.monotonic() < deadline:
                time.sleep(0.02)
            observed.append(probe())
            return {"jsonrpc": "2.0", "id": 1, "result": {"content": []}}

        body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "pm1227_lean_verify", "arguments": {}}}
        ).encode()
        with patch.object(self.gw.app, "handle_jsonrpc", side_effect=fake_handle):
            s = self.connect()
            s.sendall(b"POST /mcp HTTP/1.1\r\nHost: x\r\n" + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            self.assertTrue(in_handler.wait(5))
            s.close()
            peer_closed.set()
            deadline = time.monotonic() + 5
            while len(observed) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(observed, [False, True])


class AlwaysBusyTests(_LiveGateway):
    env = {"PM1227_HTTP_IDLE_TIMEOUT_SECS": "5", "PM1227_HTTP_MAX_CONNECTIONS": "1"}

    def test_busy_close_with_pipelined_input_still_delivers_the_full_response(self) -> None:
        # The server closes after the first response while the second request sits unread;
        # without a lingering close the kernel resets the connection and drops the tail.
        big = {"ok": True, "blob": "x" * 4_000_000}
        expected = len(json.dumps(big).encode())
        with patch.object(gateway, "build_public_board_snapshot", lambda gw: big):
            s = socket.socket()
            self.addCleanup(s.close)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            s.settimeout(10)
            s.connect(self.addr)
            s.sendall(b"GET /api/public-board HTTP/1.1\r\nHost: x\r\n\r\n")
            time.sleep(0.005)
            s.sendall(_GET)
            buf = b""
            try:
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    time.sleep(0.005)  # a slightly slow reader leaves response bytes in flight at close
            except ConnectionResetError:
                pass
            resp = buf
        self.assertIn(b"connection: close", resp.partition(b"\r\n\r\n")[0].lower())
        self.assertEqual(len(resp.partition(b"\r\n\r\n")[2]), expected)

    def test_busy_204_asks_the_peer_to_close(self) -> None:
        note = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
        s = self.connect()
        s.settimeout(5)
        s.sendall(b"POST /mcp HTTP/1.1\r\nHost: x\r\n" + f"Content-Length: {len(note)}\r\n\r\n".encode() + note)
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        self.assertTrue(data.startswith(b"HTTP/1.1 204"))
        self.assertIn(b"connection: close", data.lower())


class SlotAccountingTests(unittest.TestCase):
    def test_over_release_raises(self) -> None:
        slots = gateway._ConnectionSlots(2)
        self.assertTrue(slots.try_acquire())
        slots.release()
        with self.assertRaises(ValueError):
            slots.release()

    def test_keepalive_header_omitted_for_sub_two_second_idle(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        with patch.dict(os.environ, {"PM1227_HTTP_IDLE_TIMEOUT_SECS": "1.5", "PM1227_JOIN_PASSKEY": ""}):
            gw = BlackboardGatewayServer(_make_app(Path(td.name)), port=0, auth=GatewayAuth({}))
        gw.start_background()
        self.addCleanup(gw.shutdown)
        s = socket.create_connection(gw.server_address, timeout=10)
        self.addCleanup(s.close)
        s.sendall(_GET)
        resp = _read_response(s).lower()
        self.assertNotIn(b"keep-alive:", resp)
        self.assertNotIn(b"connection: close", resp)


class HeaderTimeoutSettingTests(unittest.TestCase):
    def test_header_timeout_is_bounded(self) -> None:
        for raw, want in (("", 10.0), ("bad", 10.0), ("inf", 10.0), ("nan", 10.0), ("0", 10.0), ("-3", 10.0),
                          ("0.01", 0.1), ("999", 120.0), ("2.5", 2.5)):
            with self.subTest(raw=raw), patch.dict(os.environ, {"PM1227_HTTP_HEADER_TIMEOUT_SECS": raw}):
                self.assertEqual(gateway._http_limits()[2], want)


if __name__ == "__main__":
    unittest.main()
