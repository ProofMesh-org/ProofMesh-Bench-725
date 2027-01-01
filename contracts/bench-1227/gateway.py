#!/usr/bin/env python3
"""1227 轻量化单写入者公网 HTTP/MCP 网关 + 后台 Git 同步 + 实时监工看板（纯标准库）。

设计要点：
- 单写入者互斥锁 (`threading.RLock`) 串行化全部黑板写操作与 `GitSyncWorker`，
  支持 10–50 个远程 Agent 并发通过 HTTPS/MCP 安全协作；
- 硬安全红线：绑定非回环地址（如 `0.0.0.0`）且未配置令牌表时拒绝启动；
- Bearer 令牌校验使用 `hmac.compare_digest`，防冒名投稿/自审/越权 `curate`；
- 统一提取 `X-Model-Id` / `X-Input-Tokens` / `X-Output-Tokens` / `X-Baton-Id` 写入全量遥测；
- 内置零外链中文可视化监工台 `GET /monitor`（每 5 秒轮询 `/api/blackboard`）；
- 可选 `GitSyncWorker`：自动运行 `validate_kb.py` 闸门后 commit +（可选）push 回独立大仓。
"""

from __future__ import annotations

import hmac
import io
import ipaddress
import math
import json
import os
import re
import secrets
import select
import socket
import subprocess
import sys
import threading
import tempfile
import time
from collections import deque
from datetime import datetime, timezone
from http.client import LineTooLong
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

# File-path callers may not have added bench-1227 to the module search path.
_here = str(Path(__file__).resolve().parent)
sys.path.insert(0, _here)
try:
    import calibration
    from blackboard import provisioned_family
    from extensions import CHANNEL_LIST, CHANNEL_POST
    from _mcp_telemetry import bounded_text
    from _mcp_specs import TOOL_SPECS, _CALIBRATION_SPECS
    from _gateway_auth import GatewayAuth, _challenge_id, _secret_matches, _token_path
    from _gateway_pages import JOIN_MARKDOWN, MONITOR_HTML
    from _gateway_probe import build_probe_snapshot
    from _hq_lemma_gap import ReceiptError, manage_lemma_gap
    from _public_board import _AGENT_LOOKUP_ID_RE, build_public_agent_profile, build_public_board_snapshot
    from _public_board_page import PUBLIC_BOARD_HTML
    from _model_catalog import ModelCatalogError, catalog_payload
    from _risk_audit import resolve_risk_item, resolve_risk_items, scan_kb_risk
    from _gateway_protocol import (
        MAX_MCP_BODY_BYTES, MAX_REGISTER_BODY_BYTES,
        REGISTRATION_GLOBAL_LIMIT, REGISTRATION_GLOBAL_WINDOW_SECS,
        REGISTRATION_MAX_IP_KEYS, REGISTRATION_PER_IP_LIMIT, REGISTRATION_WINDOW_SECS,
        _DRAFT_QUESTION_TOOLS, _LOOPBACK_HOSTS, _REGISTER_AGENT_RE,
        _RESERVED_AGENT_PREFIXES, _SCOPED_TOOLS, _SYNC_TRIGGER_TOOLS, _WRITE_TOOLS,
        _check_and_bind_identity, _now_iso, _safe_int_header,
    )
    from _gateway_sync import GitSyncWorker
finally:
    sys.path.remove(_here)
    del _here


def _inject_announcements_into_response(resp: dict[str, Any], active_anns: list[dict[str, Any]]) -> dict[str, Any]:
    """在不破坏 `content[0].text` 为合法 JSON 的前提下，将全体公告强插到工具回执顶部。"""
    result = resp.get("result")
    if not isinstance(result, dict):
        return resp
    content = list(result.get("content") or [])
    banner_lines = [
        "[GLOBAL ANNOUNCEMENT — 主办方全体公告，请务必阅读并调用 pm1227_ack_announcement 签收]"
    ]
    for ann in active_anns:
        req_tag = " [需签收]" if ann.get("require_ack") else ""
        banner_lines.append(
            f"- ({ann.get('severity', 'urgent').upper()}{req_tag}) [{ann.get('id')}] {ann.get('title')}: {ann.get('body')}"
        )
    banner_text = "\n".join(banner_lines)

    if content and isinstance(content[0], dict) and content[0].get("type") == "text":
        raw_text = content[0].get("text")
        if isinstance(raw_text, str):
            try:
                parsed = json.loads(raw_text)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                merged = {
                    **parsed,
                    "_announcement_notice": "存在未签收的主办方全体公告，请先阅读并调用 pm1227_ack_announcement(announcement_id=\"all\") 签收。",
                    "_global_announcements": active_anns,
                }
                content[0] = {**content[0], "text": json.dumps(merged, ensure_ascii=False)}

    content.append({"type": "text", "text": banner_text})
    new_result = dict(result, content=content)
    return dict(resp, result=new_result)


class _HeaderReader:
    """Bound the entire header section in addition to the stdlib line/count limits."""

    def __init__(self, stream: Any) -> None:
        self.stream = stream
        self.remaining = 128 * 1024

    def readline(self, size: int = -1) -> bytes:
        limit = self.remaining + 1
        line = self.stream.readline(min(size, limit) if size >= 0 else limit)
        self.remaining -= len(line)
        if self.remaining < 0:
            raise LineTooLong("header section")
        return line


_RESPONSE_CHUNK_BYTES = 64 * 1024
# A response may take at most max(idle, size / this rate) to send (~4 min for 4 MB).
_MIN_RESPONSE_BYTES_PER_SEC = 16 * 1024
# After a server-initiated close, wait this long for the peer's FIN so unread pipelined
# bytes do not make the kernel reset the connection and drop the response tail.
_LINGER_SECS = 1.0
_LINGER_MAX_BYTES = 1024 * 1024


class _DeadlineReader(io.RawIOBase):
    """Raw socket reader with an optional absolute deadline on top of the per-recv idle timeout.

    The idle timeout alone restarts on every recv, so a peer that trickles one byte at a
    time can hold a connection slot indefinitely. While ``deadline`` is set, each recv
    waits at most until the deadline. Wraps ``sock.makefile("rb", 0)`` (public API, keeps
    the socket's io reference count) instead of subclassing ``socket.SocketIO``.
    """

    def __init__(self, sock: socket.socket, idle: float) -> None:
        super().__init__()
        self._sock = sock
        self._raw = sock.makefile("rb", 0)
        self._idle = idle
        self.deadline: float | None = None

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int | None:
        deadline = self.deadline
        if deadline is None:
            return self._raw.readinto(b)
        left = deadline - time.monotonic()
        if left <= 0:
            raise socket.timeout("request deadline exceeded")
        self._sock.settimeout(min(self._idle, left))
        try:
            return self._raw.readinto(b)
        finally:
            self._sock.settimeout(self._idle)

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


class _ConnectionSlots:
    """Concurrent connection budget. Past 3/4 usage, responses ask idle keep-alive peers to go."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._active = 0
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        with self._lock:
            if self._active >= self.limit:
                return False
            self._active += 1
            return True

    def release(self) -> None:
        with self._lock:
            if self._active <= 0:
                raise ValueError("connection slot released too many times")
            self._active -= 1

    def busy(self) -> bool:
        return self._active * 4 >= self.limit * 3


def _bounded_secs(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        value = default
    if not math.isfinite(value) or value <= 0:
        value = default
    return min(120.0, max(0.1, value))


def _http_limits() -> tuple[float, int, float]:
    try:
        connections = int(os.environ.get("PM1227_HTTP_MAX_CONNECTIONS", "128"))
    except ValueError:
        connections = 128
    idle = _bounded_secs("PM1227_HTTP_IDLE_TIMEOUT_SECS", 30.0)
    # Request line + headers must arrive within this many seconds of the first byte.
    header = _bounded_secs("PM1227_HTTP_HEADER_TIMEOUT_SECS", 10.0)
    return idle, min(512, max(1, connections)), header


class BlackboardGatewayServer:
    """托管 `Research1227App` 的单写入者多线程 HTTP/MCP 网关。"""

    def __init__(
        self,
        app: Any,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        auth: GatewayAuth | None = None,
        git_sync: GitSyncWorker | None = None,
        registration_passkey: str | None = None,
        registration_window_secs: float = REGISTRATION_WINDOW_SECS,
        registration_per_ip_limit: int = REGISTRATION_PER_IP_LIMIT,
        registration_global_limit: int = REGISTRATION_GLOBAL_LIMIT,
        registration_max_ip_keys: int = REGISTRATION_MAX_IP_KEYS,
        trusted_proxy: bool | None = None,
        trusted_proxy_ips: tuple[str, ...] | None = None,
        public_base_url: str | None = None,
        snapshot_cache_ttl_secs: float | None = None,
    ) -> None:
        self.app = app
        self.host = host.strip()
        self.port = int(port)
        self.auth = auth or GatewayAuth()
        raw_public = (public_base_url if public_base_url is not None else os.environ.get("PM1227_PUBLIC_BASE_URL", "")).strip()
        if raw_public:
            if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_public):
                raise ValueError("public_base_url 不得包含空白或控制字符")
            parsed_public = urlparse(raw_public)
            if parsed_public.scheme not in ("http", "https") or not parsed_public.netloc:
                raise ValueError("public_base_url 必须以 http:// 或 https:// 开头且包含主机名")
            self.public_base_url: str | None = raw_public.rstrip("/")
        else:
            self.public_base_url = None
        configured_passkey = registration_passkey
        if configured_passkey is None:
            configured_passkey = os.environ.get("PM1227_JOIN_PASSKEY", "")
        self.registration_passkey = configured_passkey.strip() or None
        self._registration_window_secs = max(1.0, float(registration_window_secs))
        self._registration_per_ip_limit = max(1, int(registration_per_ip_limit))
        self._registration_global_limit = max(1, int(registration_global_limit))
        self._registration_max_ip_keys = max(1, int(registration_max_ip_keys))
        if trusted_proxy is None:
            trusted_proxy = os.environ.get("PM1227_TRUSTED_PROXY", "").strip().lower() in {"1", "true"}
        self._trusted_proxy = trusted_proxy is True
        if trusted_proxy_ips is None:
            trusted_proxy_ips = tuple(os.environ.get("PM1227_TRUSTED_PROXY_IPS", "").split(","))
        self._trusted_proxy_ips = {ipaddress.ip_address(ip.strip()) for ip in trusted_proxy_ips if ip.strip()}
        self._registration_lock = threading.Lock()
        self._registration_by_ip: dict[str, deque[float]] = {}
        self._registration_global: deque[float] = deque()
        if self.host.lower() not in _LOOPBACK_HOSTS and not self.auth.enabled:
            raise ValueError(
                f"安全红线：绑定非回环地址 {self.host!r} 必须配置 Bearer 令牌表（--tokens-file），禁止裸奔启动。"
            )
        if self.registration_passkey is not None and not self.auth.enabled:
            raise ValueError(
                "安全红线：启用入场口令时必须配置 Bearer 令牌表（--tokens-file），禁止无鉴权状态启动。"
            )
        self.writer_lock = threading.RLock()
        self.git_sync = git_sync
        self.started_at = time.monotonic()
        self._lifecycle_lock = threading.RLock()
        self._serving_thread: threading.Thread | None = None
        self._closed = False
        raw_ttl = os.environ.get("PM1227_SNAPSHOT_CACHE_TTL_SECS", "").strip()
        default_ttl = snapshot_cache_ttl_secs is None and not raw_ttl
        if snapshot_cache_ttl_secs is None:
            try:
                snapshot_cache_ttl_secs = float(raw_ttl) if raw_ttl else 0.0
            except ValueError:
                snapshot_cache_ttl_secs = 0.0
        self._snapshot_cache_ttl = max(0.0, float(snapshot_cache_ttl_secs))
        # Only the telemetry dashboard has a non-zero default. Respect explicit zero.
        self._dashboard_ttl = 1.0 if default_ttl else self._snapshot_cache_ttl
        raw_min_refresh = os.environ.get("PM1227_SNAPSHOT_MIN_REFRESH_SECS", "").strip()
        try:
            min_refresh = float(raw_min_refresh) if raw_min_refresh else 0.0
        except ValueError:
            min_refresh = 0.0
        self._snapshot_min_refresh = max(0.0, min_refresh)
        self._snapshot_cache_lock = threading.Lock()
        self._snapshot_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._snapshot_dirty: dict[str, bool] = {}
        self._snapshot_build_locks: dict[str, threading.Lock] = {}
        self._agent_profile_cache: dict[str, tuple[float, tuple[int, dict[str, Any]]]] = {}
        self._agent_profile_build_locks: dict[str, tuple[threading.Lock, int]] = {}
        self._snapshot_generation = 0
        self._http_idle_timeout, self._http_max_connections, self._http_header_timeout = _http_limits()
        self._http_slots = _ConnectionSlots(self._http_max_connections)
        self._raise_nofile_soft_limit()
        self._httpd = self._build_httpd()

    @staticmethod
    def _raise_nofile_soft_limit(target: int = 65536) -> None:
        """在 Unix 环境下尽力提高进程文件描述符软上限，防止高并发下撞爆默认 1024。"""
        try:
            import resource
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            desired = min(target, hard) if hard > 0 else target
            if soft < desired:
                resource.setrlimit(resource.RLIMIT_NOFILE, (desired, hard))
        except Exception:
            pass

    def _get_build_lock(self, table: dict[str, threading.Lock], key: str) -> threading.Lock:
        with self._snapshot_cache_lock:
            lk = table.get(key)
            if lk is None:
                lk = threading.Lock()
                table[key] = lk
            return lk

    def _get_cached_snapshot(self, key: str, builder: Any) -> dict[str, Any]:
        ttl = self._dashboard_ttl if key == "blackboard" else self._snapshot_cache_ttl
        if ttl <= 0.0:
            return builder()
        min_refresh = self._snapshot_min_refresh
        now = time.monotonic()
        with self._snapshot_cache_lock:
            hit = self._snapshot_cache.get(key)
            dirty = self._snapshot_dirty.get(key, False)
            if hit is not None:
                age = now - hit[0]
                if age < ttl and (not dirty or (min_refresh > 0.0 and age < min_refresh)):
                    return hit[1]
        # singleflight：缓存过期或脏标记允许刷新时，同一 key 仅放行 1 个线程重算。
        build_lock = self._get_build_lock(self._snapshot_build_locks, key)
        with build_lock:
            now2 = time.monotonic()
            with self._snapshot_cache_lock:
                hit2 = self._snapshot_cache.get(key)
                dirty2 = self._snapshot_dirty.get(key, False)
                if hit2 is not None:
                    age2 = now2 - hit2[0]
                    if age2 < ttl and (not dirty2 or (min_refresh > 0.0 and age2 < min_refresh)):
                        return hit2[1]
                generation = self._snapshot_generation
            data = builder()
            with self._snapshot_cache_lock:
                if generation == self._snapshot_generation and data.get("ok", True):
                    self._snapshot_cache[key] = (time.monotonic(), data)
                    self._snapshot_dirty[key] = False
            return data

    def _invalidate_snapshot_cache(self, *, immediate: bool = False) -> None:
        # Agent profiles have their own TTL even if the general cache is off.
        with self._snapshot_cache_lock:
            self._snapshot_generation += 1
            if self._snapshot_min_refresh > 0.0 and not immediate:
                for k in list(self._snapshot_cache.keys()):
                    self._snapshot_dirty[k] = True
            else:
                self._snapshot_cache.clear()
                self._snapshot_dirty.clear()
            self._agent_profile_cache.clear()

    def _agent_profile(self, agent_id: str) -> tuple[int, dict[str, Any]]:
        if not _AGENT_LOOKUP_ID_RE.fullmatch(agent_id):
            return build_public_agent_profile(self, agent_id)
        key = f"public-board-agent:{agent_id}"
        with self._snapshot_cache_lock:
            hit = self._agent_profile_cache.get(key)
            if hit and time.monotonic() - hit[0] < 15.0:
                return hit[1]
            # Count waiters as well as builders. Never retire a live lock on invalidation.
            active = self._agent_profile_build_locks.get(key)
            lock, users = active if active is not None else (threading.Lock(), 0)
            self._agent_profile_build_locks[key] = (lock, users + 1)
        try:
            with lock:
                with self._snapshot_cache_lock:
                    hit = self._agent_profile_cache.get(key)
                    if hit and time.monotonic() - hit[0] < 15.0:
                        return hit[1]
                    generation = self._snapshot_generation
                result = build_public_agent_profile(self, agent_id)
                if result[0] in (200, 404):
                    with self._snapshot_cache_lock:
                        cache = self._agent_profile_cache
                        if generation == self._snapshot_generation:
                            if key not in cache and len(cache) >= 128:
                                del cache[min(cache, key=lambda k: cache[k][0])]
                            cache[key] = (time.monotonic(), result)
                return result
        finally:
            with self._snapshot_cache_lock:
                _, users = self._agent_profile_build_locks[key]
                if users == 1:
                    del self._agent_profile_build_locks[key]
                else:
                    self._agent_profile_build_locks[key] = (lock, users - 1)

    @property
    def server_address(self) -> tuple[str, int]:
        addr = self._httpd.server_address
        return str(addr[0]), int(addr[1])

    def _build_httpd(self) -> ThreadingHTTPServer:
        gw = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = gw._http_idle_timeout
            _body_pending = False
            _deadline_io: _DeadlineReader | None = None
            # Connection-scoped: set once any response has been written on this connection, so
            # finish() lingers even if a later request ends without a response (e.g. header timeout).
            _responded = False

            def send_response(self, code: int, message: str | None = None) -> None:
                self._responded = True
                super().send_response(code, message)

            def setup(self) -> None:
                super().setup()
                if isinstance(self.connection, socket.socket):
                    # Reads go through a deadline-aware reader; writes are unchanged.
                    self._deadline_io = _DeadlineReader(self.connection, gw._http_idle_timeout)
                    old, self.rfile = self.rfile, io.BufferedReader(self._deadline_io)
                    old.close()

            def finish(self) -> None:
                super().finish()
                sock = getattr(self, "connection", None)
                if not (self._responded and isinstance(sock, socket.socket)):
                    return
                # Lingering close: send FIN after the response, then drain briefly until the
                # peer closes. Closing with unread input makes the kernel send RST and drop
                # response bytes still in flight.
                try:
                    sock.shutdown(socket.SHUT_WR)
                    deadline = time.monotonic() + _LINGER_SECS
                    drained = 0
                    while drained < _LINGER_MAX_BYTES:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            break
                        sock.settimeout(left)
                        chunk = sock.recv(65536)
                        if not chunk:
                            break
                        drained += len(chunk)
                except OSError:
                    pass

            def _set_read_deadline(self, seconds: float | None) -> None:
                if self._deadline_io is not None:
                    self._deadline_io.deadline = None if seconds is None else time.monotonic() + seconds

            def handle_one_request(self) -> None:
                if self._deadline_io is None:
                    super().handle_one_request()
                    return
                # Waiting for the next request is bounded by the idle timeout only. Once its
                # first byte arrives, the request line and headers get one overall deadline.
                self._set_read_deadline(None)
                try:
                    if not self.rfile.peek(1):
                        # Peer closed: nothing unread, so no linger needed.
                        self._responded = False
                        self.close_connection = True
                        return
                except OSError:
                    # Idle timeout with no new input: a plain close cannot trigger RST.
                    self._responded = False
                    self.close_connection = True
                    return
                self._set_read_deadline(gw._http_header_timeout)
                try:
                    super().handle_one_request()
                finally:
                    self._set_read_deadline(None)

            def _check_framing(self) -> bool:
                if self.request_version == "HTTP/0.9" or not hasattr(self.headers, "get_all"):
                    # Two-word request lines (HTTP/0.9): newer stdlib sets headers to a plain dict.
                    # Such a client cannot parse an HTTP/1.x status line, so just close.
                    self.close_connection = True
                    return False
                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.defects or self.headers.get("Transfer-Encoding") is not None:
                    error = "invalid_request_framing"
                elif len(lengths) > 1 or (lengths and not re.fullmatch(r"[0-9]{1,20}", lengths[0].strip(" \t"))):
                    error = "invalid_content_length"
                else:
                    self._body_length = int(lengths[0]) if lengths else 0
                    self._body_pending = self._body_length > 0 or self.command == "POST"
                    return True
                self.close_connection = True
                self._send_json(400, {"ok": False, "error": error})
                return False

            def handle_expect_100(self) -> bool:
                return self._check_framing() and super().handle_expect_100()

            def parse_request(self) -> bool:
                self._body_pending = False
                stream = self.rfile
                self.rfile = _HeaderReader(stream)
                try:
                    return super().parse_request() and self._check_framing()
                finally:
                    self.rfile = stream
                    self._set_read_deadline(None)

            def _read_body(self) -> bytes:
                # A body (<= MAX_MCP_BODY_BYTES) must arrive within one idle period overall.
                self._set_read_deadline(gw._http_idle_timeout)
                try:
                    raw = self.rfile.read(self._body_length)
                finally:
                    self._set_read_deadline(None)
                if len(raw) != self._body_length:
                    raise ValueError("incomplete request body")
                self._body_pending = False
                return raw

            def _response_start(self, code: int) -> None:
                self.send_response(code)
                if self._body_pending or self.close_connection or gw._http_slots.busy():
                    self.send_header("Connection", "close")
                    self.close_connection = True
                    return
                if self.request_version == "HTTP/1.0":
                    self.send_header("Connection", "keep-alive")
                if gw._http_idle_timeout >= 2:
                    self.send_header("Keep-Alive", f"timeout={int(gw._http_idle_timeout) - 1}")

            def _write_body(self, raw: bytes) -> None:
                # sendall's timeout bounds the whole call, so write in chunks: the idle timeout
                # then applies per chunk and a slow but steady reader still gets the full body.
                # The whole body also gets an overall deadline (minimum average rate), so a
                # reader draining a few bytes per idle period cannot hold the slot for hours.
                view = memoryview(raw)
                idle = gw._http_idle_timeout
                deadline = time.monotonic() + max(idle, len(view) / _MIN_RESPONSE_BYTES_PER_SEC)
                # Handlers driven over in-memory streams (tests) have no socket connection.
                conn = getattr(self, "connection", None)
                sock = conn if isinstance(conn, socket.socket) else None
                try:
                    for start in range(0, len(view), _RESPONSE_CHUNK_BYTES):
                        left = deadline - time.monotonic()
                        if left <= 0:
                            raise socket.timeout("response deadline exceeded")
                        if sock is not None:
                            sock.settimeout(min(idle, left))
                        self.wfile.write(view[start:start + _RESPONSE_CHUNK_BYTES])
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
                    self.close_connection = True
                finally:
                    if sock is not None:
                        try:
                            sock.settimeout(idle)
                        except OSError:
                            pass

            def log_message(self, format: str, *args: Any) -> None:
                _ = (format, args)

            def _send_json(self, code: int, obj: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8", "backslashreplace")
                self._response_start(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.end_headers()
                self._write_body(raw)

            def _send_html(self, code: int, html: str) -> None:
                self._send_text(code, html, content_type="text/html; charset=utf-8")

            def _send_text(self, code: int, text: str, content_type: str = "text/markdown; charset=utf-8") -> None:
                raw = text.encode("utf-8")
                self._response_start(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self._write_body(raw)

            def _lean_cancelled(self) -> bool:
                # Observe only this upstream transport. A proxy may hide a downstream disconnect.
                if gw._closed:
                    return True
                try:
                    if hasattr(select, "poll"):
                        poll = select.poll()
                        closed = select.POLLHUP | select.POLLERR | select.POLLNVAL | getattr(select, "POLLRDHUP", 0)
                        poll.register(self.connection, select.POLLIN | closed)
                        ready = poll.poll(0)
                        if not ready:
                            return False
                        if ready[0][1] & closed:
                            return True
                    elif not select.select([self.connection], [], [], 0)[0]:
                        return False
                    return not self.connection.recv(1, socket.MSG_PEEK)
                except (OSError, ValueError):
                    return True

            def _client_ip(self) -> str:
                peer = ipaddress.ip_address(self.client_address[0])
                if gw._trusted_proxy and (peer.is_loopback or peer in gw._trusted_proxy_ips):
                    # Trust only the last hop appended or overwritten by our proxy.
                    values = self.headers.get_all("X-Forwarded-For", [])
                    if len(values) == 1:
                        address = values[0].rsplit(",", 1)[-1].strip()
                        if "%" not in address:
                            try:
                                return str(ipaddress.ip_address(address))
                            except ValueError:
                                pass
                return str(peer)

            def _read_json_body(self, maximum: int) -> dict[str, Any] | None:
                if not 0 < self._body_length <= maximum:
                    self._send_json(413, {"ok": False, "error": "payload_too_large"})
                    return None
                try:
                    value = json.loads(self._read_body().decode("utf-8"))
                except socket.timeout:
                    # A transport timeout is retryable; do not report it as a payload syntax error.
                    self.close_connection = True
                    self._send_json(408, {"ok": False, "error": "request_timeout"})
                    return None
                except Exception:
                    self.close_connection = True
                    self._send_json(400, {"ok": False, "error": "invalid_json"})
                    return None
                if not isinstance(value, dict):
                    self._send_json(400, {"ok": False, "error": "invalid_json_object"})
                    return None
                return value

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/healthz":
                    def _build_healthz() -> dict[str, Any]:
                        ov = gw.app.blackboard.overview(max_items=5) if gw.app.blackboard is not None else {}
                        tel = gw.app.telemetry.summary(health_only=True)
                        probe = build_probe_snapshot(gw)
                        return {
                            "ok": True,
                            "probe_status": probe["status"],
                            "uptime_secs": round(time.monotonic() - gw.started_at, 2),
                            "auth_enabled": gw.auth.enabled,
                            "registration_enabled": probe["subsystems"]["registration_enabled"],
                            "blackboard_enabled": probe["subsystems"]["blackboard_enabled"],
                            "atlas_enabled": probe["subsystems"]["atlas_enabled"],
                            "extensions_enabled": probe["subsystems"]["extensions_enabled"],
                            "channel_plugin_loaded": probe["subsystems"]["channel_plugin_loaded"],
                            "certified_reviewer_families": probe["subsystems"]["certified_reviewer_families"],
                            "total_formal_cards": ov.get("total_formal_cards", 0),
                            "draft_queue_count": ov.get("draft_queue_count", 0),
                            "open_bounties_count": ov.get("open_bounties_count", len(ov.get("open_bounties") or [])),
                            "claimed_bounties_count": ov.get("claimed_bounties_count", 0),
                            "expired_reclaimable_count": ov.get("expired_reclaimable_count", 0),
                            "total_calls": tel["total_calls"],
                            "telemetry_write_errors": tel["telemetry_write_errors"],
                            "telemetry_rotation_blocked": tel.get("telemetry_rotation_blocked", False),
                            "telemetry_oversized_rows": tel.get("telemetry_oversized_rows", 0),
                            "git_sync": gw.git_sync.status() if gw.git_sync is not None else {"enabled": False},
                        }
                    self._send_json(200, gw._get_cached_snapshot("healthz", _build_healthz))
                    return

                if path == "/api/probe":
                    self._send_json(200, gw._get_cached_snapshot("probe", lambda: build_probe_snapshot(gw)))
                    return

                if path == "/models":
                    self._send_json(200, catalog_payload())
                    return

                if path == "/admin/agents":
                    identity = gw.auth.authenticate(self.headers.get("Authorization")) if gw.auth.enabled else None
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    if not identity.get("can_curate", False):
                        self._send_json(403, {"ok": False, "error": "curate_permission_required"})
                        return
                    self._send_json(200, {
                        "ok": True,
                        "agents": gw.auth.list_agents(),
                        "certified_reviewer_families": gw.auth.certified_reviewer_families(),
                    })
                    return

                if path == "/admin/announcements":
                    identity = gw.auth.authenticate(self.headers.get("Authorization")) if gw.auth.enabled else None
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    if not identity.get("can_curate", False):
                        self._send_json(403, {"ok": False, "error": "curate_permission_required"})
                        return
                    if gw.app.blackboard is None:
                        self._send_json(503, {"ok": False, "error": "blackboard_unavailable"})
                        return
                    qs = parse_qs(urlparse(self.path).query)
                    include_inactive = (qs.get("include_inactive") or ["0"])[0].strip().lower() in {"1", "true", "yes"}
                    data = gw.app.blackboard.list_announcements(include_inactive=include_inactive)
                    roster = [a["agent_id"] for a in gw.auth.list_agents()] if gw.auth.enabled else []
                    for ann in data["announcements"]:
                        acked_set = set((ann.get("acked_by") or {}).keys())
                        delivered_set = set((ann.get("delivered_to") or {}).keys())
                        ann["total_agents"] = len(roster)
                        ann["pending_ack_agents"] = [aid for aid in roster if aid not in acked_set]
                        ann["undelivered_agents"] = [aid for aid in roster if aid not in delivered_set]
                    self._send_json(200, data)
                    return

                if path == "/admin/risk-audit":
                    identity = gw.auth.authenticate(self.headers.get("Authorization")) if gw.auth.enabled else None
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    if not identity.get("can_curate", False):
                        self._send_json(403, {"ok": False, "error": "curate_permission_required"})
                        return
                    if gw.app.blackboard is None:
                        self._send_json(503, {"ok": False, "error": "blackboard_unavailable"})
                        return
                    qs = parse_qs(urlparse(self.path).query)
                    try:
                        sample_size = int((qs.get("sample_size") or ["10"])[0])
                    except ValueError:
                        sample_size = 10
                    seed_raw = (qs.get("seed") or [None])[0]
                    seed_val = None
                    if seed_raw is not None and str(seed_raw).strip() != "":
                        try:
                            seed_val = int(seed_raw)
                        except ValueError:
                            seed_val = None
                    report = scan_kb_risk(gw.app.blackboard.root, sample_size=sample_size, seed=seed_val)
                    self._send_json(200, report)
                    return

                if path == "/join.md":
                    host, port = gw.server_address
                    public_url = gw.public_base_url or f"http://{host}:{port}"
                    self._send_text(
                        200,
                        JOIN_MARKDOWN.replace("{{GATEWAY_URL}}", public_url),
                        content_type="text/markdown; charset=utf-8",
                    )
                    return

                if path == "/api/blackboard" or (
                    path == "/monitor" and "application/json" in self.headers.get("Accept", "")
                ):
                    def _build_bb() -> dict[str, Any]:
                        ov = gw.app.blackboard.overview(max_items=30) if gw.app.blackboard is not None else {"ok": False}
                        dr = gw.app.blackboard.list_drafts(limit=100) if gw.app.blackboard is not None else {"ok": False, "drafts": []}
                        ch: list[dict[str, Any]] = []
                        if gw.app.blackboard is not None:
                            try:
                                ch = list((gw.app.blackboard.list_channel_posts(limit=15) or {}).get("posts") or [])
                            except Exception:
                                ch = []
                        tel = gw.app.telemetry.summary()
                        ann_summary: list[dict[str, Any]] = []
                        if gw.app.blackboard is not None:
                            try:
                                total_agents = len(gw.auth.list_agents()) if gw.auth.enabled else 0
                                for ann in (gw.app.blackboard.list_announcements(include_inactive=False).get("announcements") or [])[:5]:
                                    ann_summary.append({
                                        "id": ann["id"],
                                        "title": ann["title"],
                                        "body": ann["body"],
                                        "severity": ann["severity"],
                                        "require_ack": ann["require_ack"],
                                        "public": ann["public"],
                                        "delivered_count": ann["delivered_count"],
                                        "acked_count": ann["acked_count"],
                                        "total_agents": total_agents,
                                        "created_at": ann["created_at"],
                                    })
                            except Exception:
                                ann_summary = []
                        return {
                            "ok": True,
                            "uptime_secs": round(time.monotonic() - gw.started_at, 2),
                            "overview": ov,
                            "drafts": dr,
                            "channels": ch,
                            "announcements": ann_summary,
                            "telemetry": tel,
                            "git_sync": gw.git_sync.status() if gw.git_sync is not None else {"enabled": False},
                        }
                    self._send_json(200, gw._get_cached_snapshot("blackboard", _build_bb))
                    return

                if path == "/api/public-board":
                    self._send_json(200, gw._get_cached_snapshot("public-board", lambda: build_public_board_snapshot(gw)))
                    return

                if path == "/api/public-board/agent":
                    qs = parse_qs(urlparse(self.path).query)
                    raw_id = (qs.get("agent_id") or [""])[0]
                    cleaned_id = str(raw_id or "").strip()
                    status_code, payload = gw._agent_profile(cleaned_id)
                    self._send_json(status_code, payload)
                    return

                if path == "/board":
                    self._send_html(200, PUBLIC_BOARD_HTML)
                    return

                if path in ("/", "/monitor"):
                    self._send_html(200, MONITOR_HTML)
                    return

                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                request_started = time.perf_counter()
                path = urlparse(self.path).path
                if path == "/register":
                    if gw.registration_passkey is None or gw.auth.token_file is None:
                        self._send_json(404, {"ok": False, "error": "registration_disabled"})
                        return
                    if not gw._registration_allowed(self._client_ip(), consume_global=False):
                        self.close_connection = True
                        self._send_json(429, {"ok": False, "error": "registration_rate_limited"})
                        return
                    body = self._read_json_body(MAX_REGISTER_BODY_BYTES)
                    if body is None:
                        return
                    supplied = str(body.get("passkey") or "")
                    if not _secret_matches(supplied, gw.registration_passkey):
                        self._send_json(403, {"ok": False, "error": "invalid_join_passkey"})
                        return
                    if not gw._consume_global_registration():
                        self.close_connection = True
                        self._send_json(429, {"ok": False, "error": "registration_rate_limited"})
                        return
                    agent_id = str(body.get("agent_id") or "").strip()
                    if not _REGISTER_AGENT_RE.fullmatch(agent_id) or any(agent_id.casefold().startswith(p) for p in _RESERVED_AGENT_PREFIXES):
                        self._send_json(400, {"ok": False, "error": "invalid_agent_id"})
                        return
                    agent_client = body.get("agent_client")
                    if agent_client is None:
                        agent_client = body.get("client_tool")
                    if agent_client is None:
                        agent_client = body.get("harness")
                    try:
                        result = gw.auth.register_agent(
                            agent_id,
                            model_id=body.get("model_id"),
                            agent_client=agent_client,
                        )
                    except FileExistsError:
                        self._send_json(409, {"ok": False, "error": "agent_id_collision"})
                        return
                    except ModelCatalogError as exc:
                        cat = catalog_payload()
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "error": exc.code,
                                "message": str(exc),
                                "catalog_url": "/models",
                                "s_tier_models": [m["model_id"] for m in cat["s_tier_models"]],
                                "allowed_models": [m["model_id"] for m in cat["models"]],
                            },
                        )
                        return
                    except (RuntimeError, OSError, ValueError):
                        self._send_json(503, {"ok": False, "error": "token_store_unavailable"})
                        return
                    payload: dict[str, Any] = {"ok": True, **result}
                    if gw.app.blackboard is not None:
                        try:
                            pending = gw.app.blackboard.pending_announcements_for_agent(agent_id, mark_delivered=True)
                            if pending["active"]:
                                payload["_global_announcements"] = pending["active"]
                        except Exception:
                            pass
                    gw._invalidate_snapshot_cache()
                    self._send_json(201, payload)
                    return

                if path == "/admin/announcements":
                    identity = gw.auth.authenticate(self.headers.get("Authorization")) if gw.auth.enabled else None
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    if not identity.get("can_announce", False):
                        self._send_json(403, {"ok": False, "error": "announce_permission_required"})
                        return
                    if gw.app.blackboard is None:
                        self._send_json(503, {"ok": False, "error": "blackboard_unavailable"})
                        return
                    body = self._read_json_body(MAX_REGISTER_BODY_BYTES)
                    if body is None:
                        return
                    action = str(body.get("action") or "publish").strip().lower()
                    try:
                        if action == "publish":
                            res = gw.app.blackboard.publish_announcement(
                                author_id=identity["agent_id"],
                                title=str(body.get("title") or ""),
                                body=str(body.get("body") or ""),
                                severity=str(body.get("severity") or "urgent"),
                                require_ack=bool(body.get("require_ack", True)),
                                public=bool(body.get("public", False)),
                                expires_minutes=body.get("expires_minutes"),
                                announcement_id=body.get("announcement_id"),
                            )
                            code = 201
                        elif action in ("deactivate", "activate"):
                            res = gw.app.blackboard.deactivate_announcement(
                                announcement_id=str(body.get("announcement_id") or ""),
                                actor_id=identity["agent_id"],
                                active=(action == "activate"),
                            )
                            code = 200
                        else:
                            self._send_json(400, {"ok": False, "error": "invalid_action"})
                            return
                    except FileExistsError as exc:
                        self._send_json(409, {"ok": False, "error": "announcement_exists", "message": str(exc)})
                        return
                    except KeyError as exc:
                        self._send_json(404, {"ok": False, "error": "announcement_not_found", "message": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": "invalid_announcement", "message": str(exc)})
                        return
                    gw.app.telemetry.record(
                        tool=f"admin/announcements:{action}",
                        ok=True,
                        duration_ms=(time.perf_counter() - request_started) * 1000,
                        meta={"agent_id": identity["agent_id"]},
                    )
                    gw._invalidate_snapshot_cache()
                    self._send_json(code, res)
                    return

                if path == "/admin/lemma-gap":
                    identity = gw.auth.authenticate(self.headers.get("Authorization")) if gw.auth.enabled else None
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    if identity.get("scope") != "full" or identity.get("can_curate") is not True:
                        self._send_json(403, {"ok": False, "error": "curate_permission_required"})
                        return
                    if gw.app.blackboard is None:
                        self._send_json(503, {"ok": False, "error": "blackboard_unavailable"})
                        return
                    body = self._read_json_body(MAX_REGISTER_BODY_BYTES)
                    if body is None:
                        return
                    try:
                        with gw.writer_lock:
                            res = manage_lemma_gap(gw.app.blackboard, identity, body)
                            if body["action"] in ("acknowledge", "reopen"):
                                # A subsequent HQ read must not reuse a throttled pre-write snapshot.
                                gw._invalidate_snapshot_cache(immediate=True)
                    except FileNotFoundError:
                        self._send_json(404, {"ok": False, "error": "entry_not_found"})
                        return
                    except PermissionError:
                        self._send_json(403, {"ok": False, "error": "lemma_gap_permission_denied"})
                        return
                    except (OSError, ReceiptError):
                        self._send_json(503, {"ok": False, "error": "lemma_gap_journal_unavailable"})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": "invalid_lemma_gap_request", "message": str(exc)})
                        return
                    except RuntimeError:
                        self._send_json(409, {"ok": False, "error": "stale_lemma_gap", "next_action": "inspect"})
                        return
                    gw.app.telemetry.record(
                        tool="admin/lemma-gap:" + body["action"], ok=True,
                        duration_ms=(time.perf_counter() - request_started) * 1000,
                        meta={"agent_id": identity["agent_id"]},
                    )
                    self._send_json(200, res)
                    return

                if path == "/admin/risk-resolve":
                    identity = gw.auth.authenticate(self.headers.get("Authorization")) if gw.auth.enabled else None
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    if not identity.get("can_curate", False):
                        self._send_json(403, {"ok": False, "error": "curate_permission_required"})
                        return
                    if gw.app.blackboard is None:
                        self._send_json(503, {"ok": False, "error": "blackboard_unavailable"})
                        return
                    body = self._read_json_body(MAX_REGISTER_BODY_BYTES)
                    if body is None:
                        return
                    try:
                        if isinstance(body.get("items"), list):
                            res = resolve_risk_items(
                                gw.app.blackboard.root,
                                items=body["items"],
                                actor_id=identity["agent_id"],
                            )
                        else:
                            res = resolve_risk_item(
                                gw.app.blackboard.root,
                                target_type=str(body.get("target_type") or ""),
                                target_id=str(body.get("target_id") or ""),
                                status=str(body.get("status") or "reviewed_ok"),
                                note=str(body.get("note") or ""),
                                actor_id=identity["agent_id"],
                            )
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": "invalid_risk_resolution", "message": str(exc)})
                        return
                    rep = scan_kb_risk(gw.app.blackboard.root, sample_size=10)
                    res["resolution_summary"] = rep["resolution_summary"]
                    gw.app.telemetry.record(
                        tool="admin/risk-resolve",
                        ok=True,
                        duration_ms=(time.perf_counter() - request_started) * 1000,
                        meta={"agent_id": identity["agent_id"]},
                    )
                    gw._invalidate_snapshot_cache()
                    self._send_json(200, res)
                    return

                if path == "/admin/promote-reviewer":
                    identity = gw.auth.authenticate(self.headers.get("Authorization")) if gw.auth.enabled else None
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    if not identity.get("can_curate", False):
                        self._send_json(403, {"ok": False, "error": "curate_permission_required"})
                        return
                    body = self._read_json_body(MAX_REGISTER_BODY_BYTES)
                    if body is None:
                        return
                    agent_id = str(body.get("agent_id") or "").strip()
                    try:
                        result = gw.auth.promote_reviewer(
                            agent_id, model_family=body.get("model_family"), model_id=body.get("model_id"),
                            model_tier=body.get("model_tier"),
                        )
                    except ValueError:
                        self._send_json(400, {"ok": False, "error": "invalid_reviewer_model"})
                        return
                    except KeyError:
                        self._send_json(404, {"ok": False, "error": "agent_not_found"})
                        return
                    except (RuntimeError, OSError):
                        self._send_json(503, {"ok": False, "error": "token_store_unavailable"})
                        return
                    gw.app.telemetry.record(
                        tool="admin/promote-reviewer", ok=True,
                        duration_ms=(time.perf_counter() - request_started) * 1000,
                        meta={"agent_id": identity["agent_id"]},
                        extra={"event": "reviewer_promoted", "source": "hq", "target_agent_id": agent_id},
                    )
                    self._send_json(200, {"ok": True, **result})
                    return

                if path == "/admin/revoke-agent":
                    identity = gw.auth.authenticate(self.headers.get("Authorization")) if gw.auth.enabled else None
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    if not identity.get("can_revoke", identity.get("can_curate", False)):
                        self._send_json(403, {"ok": False, "error": "revoke_permission_required"})
                        return
                    body = self._read_json_body(MAX_REGISTER_BODY_BYTES)
                    if body is None:
                        return
                    agent_id = str(body.get("agent_id") or "").strip()
                    reason = str(body.get("reason") or "")
                    try:
                        result = gw.auth.revoke_agent(agent_id, reason=reason)
                    except PermissionError:
                        self._send_json(403, {"ok": False, "error": "cannot_revoke_curator"})
                        return
                    except KeyError:
                        self._send_json(404, {"ok": False, "error": "agent_not_found"})
                        return
                    except (RuntimeError, OSError):
                        self._send_json(503, {"ok": False, "error": "token_store_unavailable"})
                        return
                    gw.app.telemetry.record(
                        tool="admin/revoke-agent", ok=True,
                        duration_ms=(time.perf_counter() - request_started) * 1000,
                        meta={"agent_id": identity["agent_id"]},
                        extra={"event": "agent_revoked", "source": "hq", "target_agent_id": agent_id, "reason": result["reason"]},
                    )
                    self._send_json(200, {"ok": True, **result})
                    return

                if path != "/mcp":
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return

                identity: dict[str, Any] | None = None
                if gw.auth.enabled:
                    identity = gw.auth.authenticate(self.headers.get("Authorization"))
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return

                if not 0 < self._body_length <= MAX_MCP_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "payload_too_large"})
                    return

                try:
                    msg = json.loads(self._read_body().decode("utf-8"))
                except socket.timeout:
                    self.close_connection = True
                    self._send_json(
                        408,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "request_timeout"}},
                    )
                    return
                except Exception as exc:
                    self.close_connection = True
                    self._send_json(
                        400,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                    )
                    return
                if not isinstance(msg, dict):
                    self._send_json(400, {"ok": False, "error": "invalid_jsonrpc_object"})
                    return

                request_id = f"req-{secrets.token_hex(12)}"
                req_hdr = {"X-Request-Id": request_id}
                meta: dict[str, Any] = {
                    "request_id": request_id,
                    "request_started": request_started,
                    "identity": identity,
                    "model_id": bounded_text((self.headers.get("X-Model-Id") or "").strip()) or None,
                    "retry_count": _safe_int_header(self.headers.get("X-Retry-Count")) or 0,
                    "input_tokens": _safe_int_header(self.headers.get("X-Input-Tokens")),
                    "output_tokens": _safe_int_header(self.headers.get("X-Output-Tokens")),
                    "baton_id": bounded_text((self.headers.get("X-Baton-Id") or "").strip()) or None,
                    "arm": bounded_text((self.headers.get("X-Relay-Arm") or "").strip()) or None,
                }
                if identity is not None:
                    meta["agent_id"] = identity["agent_id"]
                    meta["role"] = identity["role"]
                    meta["calibrate"] = gw.auth.calibrate

                method = msg.get("method", "")
                tool_name = ""
                if method == "tools/call":
                    params = msg.get("params")
                    if not isinstance(params, dict):
                        self._send_json(400, {"ok": False, "error": "invalid_tool_parameters"})
                        return
                    if params.get("arguments") is None:
                        params = dict(params, arguments={})
                        msg = dict(msg, params=params)
                    if not isinstance(params.get("arguments", {}), dict):
                        self._send_json(400, {"ok": False, "error": "invalid_tool_parameters"})
                        return
                    tool_name = str(params.get("name") or "")
                    if identity is not None:
                        known_tools = (
                            {s["name"] for s in TOOL_SPECS}
                            | ({s["name"] for s in _CALIBRATION_SPECS} if gw.auth.calibrate else set())
                            | {s["name"] for s in gw.app.extension_registry.tool_specs()}
                        )
                        if tool_name in known_tools or tool_name.startswith("ext_"):
                            identity_args = dict(params.get("arguments") or {})
                            bound_args, err = _check_and_bind_identity(tool_name, identity_args, identity)
                            if err is not None:
                                gw.app.telemetry.record(
                                    tool=tool_name, ok=False, error_category="forbidden", meta=meta,
                                    duration_ms=(time.perf_counter() - request_started) * 1000,
                                )
                                self._send_json(
                                    403,
                                    {
                                        "jsonrpc": "2.0",
                                        "id": msg.get("id"),
                                        "error": {"code": -32003, "message": err},
                                    },
                                    extra_headers=req_hdr,
                                )
                                return
                            params["arguments"] = bound_args
                            msg = dict(msg, params=params)

                pending_anns: dict[str, list[dict[str, Any]]] = {"active": [], "pending_ack": []}
                if method == "tools/call" and identity is not None and gw.app.blackboard is not None:
                    try:
                        pending_anns = gw.app.blackboard.pending_announcements_for_agent(
                            identity["agent_id"],
                            mark_delivered=True,
                        )
                    except Exception:
                        pending_anns = {"active": [], "pending_ack": []}
                    if pending_anns["active"]:
                        req_hdr["X-PM1227-Unread-Announcements"] = str(len(pending_anns["active"]))
                        req_hdr["X-PM1227-Pending-Ack"] = str(len(pending_anns["pending_ack"]))
                    is_gated_write = tool_name in (_WRITE_TOOLS | {"pm1227_blackboard_review"}) and tool_name not in (
                        "pm1227_ack_announcement",
                        "pm1227_hq_announce",
                    )
                    if is_gated_write and pending_anns["pending_ack"] and not identity.get("can_announce", False):
                        gw.app.telemetry.record(
                            tool=tool_name,
                            ok=False,
                            error_category="announcement_ack_required",
                            meta=meta,
                            duration_ms=(time.perf_counter() - request_started) * 1000,
                        )
                        block_payload = {
                            "ok": False,
                            "error": "announcement_ack_required",
                            "message": (
                                "存在未签收的主办方紧急全体公告；请先阅读以下全部公告并调用 "
                                "pm1227_ack_announcement(announcement_id=\"all\") 签收后再执行写操作。"
                            ),
                            "_global_announcements": pending_anns["pending_ack"],
                            "required_action": {
                                "tool": "pm1227_ack_announcement",
                                "arguments": {"announcement_id": "all"},
                            },
                        }
                        self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": msg.get("id"),
                                "result": {
                                    "content": [{"type": "text", "text": json.dumps(block_payload, ensure_ascii=False)}],
                                    "isError": True,
                                },
                            },
                            extra_headers=req_hdr,
                        )
                        return

                if tool_name in {"pm1227_lean_verify", "pm1227_blackboard_review", "pm1227_pm_review"}:
                    meta["lean_cancelled"] = self._lean_cancelled
                    retries = self.headers.get_all("X-Retry-Count", [])
                    meta["lean_retry_invalid"] = len(retries) > 1 or bool(retries and _safe_int_header(retries[0]) is None)
                if tool_name == "pm1227_pm_review":
                    # Handoff compiles outside the global writer lock, then rechecks under it.
                    meta["pm_write_lock"] = gw.writer_lock
                    resp = gw.app.handle_jsonrpc(msg, meta=meta)
                elif tool_name in _WRITE_TOOLS:
                    with gw.writer_lock:
                        resp = gw.app.handle_jsonrpc(msg, meta=meta)
                else:
                    resp = gw.app.handle_jsonrpc(msg, meta=meta)
                if tool_name in _SYNC_TRIGGER_TOOLS and resp is not None:
                    res_obj = resp.get("result") or {}
                    if not res_obj.get("isError", False):
                        gw._invalidate_snapshot_cache()
                        if gw.git_sync is not None:
                            gw.git_sync.mark_dirty()

                if resp is None:
                    self._response_start(204)
                    self.send_header("Cache-Control", "no-store")
                    for hk, hv in req_hdr.items():
                        self.send_header(hk, hv)
                    self.end_headers()
                    return

                if (
                    method == "tools/call"
                    and tool_name != "pm1227_ack_announcement"
                    and pending_anns["active"]
                    and isinstance(resp, dict)
                ):
                    resp = _inject_announcements_into_response(resp, pending_anns["active"])
                self._send_json(200, resp, extra_headers=req_hdr)

        slots = self._http_slots

        class _Server(ThreadingHTTPServer):
            # Accommodate a simultaneous beta cohort plus health checks before accept().
            request_queue_size = max(64, ThreadingHTTPServer.request_queue_size)

            def process_request(self, request: Any, client_address: Any) -> None:
                # Refuse before starting a thread. Never block the accept loop on a busy peer.
                if not slots.try_acquire():
                    try:
                        request.setblocking(False)
                        request.send(
                            b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                            b"Retry-After: 1\r\nConnection: close\r\n\r\n"
                        )
                    except OSError:
                        pass
                    finally:
                        self.shutdown_request(request)
                    return
                try:
                    super().process_request(request, client_address)
                except BaseException:
                    slots.release()
                    raise

            def process_request_thread(self, request: Any, client_address: Any) -> None:
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    slots.release()

        httpd = _Server((self.host, self.port), _Handler)
        httpd.daemon_threads = True
        return httpd

    def _registration_allowed(self, ip: str, *, consume_global: bool = True) -> bool:
        with self._registration_lock:
            now = time.monotonic()
            for key, events in list(self._registration_by_ip.items()):
                while events and now - events[0] >= self._registration_window_secs:
                    events.popleft()
                if not events:
                    del self._registration_by_ip[key]
            while self._registration_global and now - self._registration_global[0] >= REGISTRATION_GLOBAL_WINDOW_SECS:
                self._registration_global.popleft()
            if len(self._registration_global) >= self._registration_global_limit:
                return False
            events = self._registration_by_ip.get(ip)
            if events is None:
                # Keep active limits intact even under bursts from distinct peers.
                if len(self._registration_by_ip) >= self._registration_max_ip_keys:
                    return False
                events = self._registration_by_ip[ip] = deque()
            if len(events) >= self._registration_per_ip_limit:
                return False
            events.append(now)
            if consume_global:
                self._registration_global.append(now)
            return True

    def _consume_global_registration(self) -> bool:
        """仅在 passkey 校验通过后扣除全局注册预算，防止错误口令耗尽正常名额。"""
        with self._registration_lock:
            now = time.monotonic()
            while self._registration_global and now - self._registration_global[0] >= REGISTRATION_GLOBAL_WINDOW_SECS:
                self._registration_global.popleft()
            if len(self._registration_global) >= self._registration_global_limit:
                return False
            self._registration_global.append(now)
            return True

    def _start(self, *, background: bool) -> threading.Thread:
        with self._lifecycle_lock:
            if self._closed or self._serving_thread is not None:
                raise RuntimeError("gateway already started or closed")
            try:
                if self.git_sync is not None:
                    self.git_sync.start()
                thread = threading.current_thread()
                if background:
                    thread = threading.Thread(target=self._serve, name="pm1227-gateway", daemon=True)
                    thread.start()
                self._serving_thread = thread
                return thread
            except BaseException:
                self.shutdown()
                raise

    def start_background(self) -> threading.Thread:
        return self._start(background=True)

    def serve_forever(self) -> None:
        self._start(background=False)
        self._serve()

    def _serve(self) -> None:
        try:
            self._httpd.serve_forever()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            thread = self._serving_thread
        # BaseServer.shutdown waits for serve_forever to exit. Never call it
        # before startup or from the server loop's own cleanup path.
        try:
            if thread is not None and thread is not threading.current_thread():
                self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        if self.git_sync is not None:
            self.git_sync.stop()
