"""Client-facing errors must not expose server filesystem details (paths, lock files, errno text)."""

from __future__ import annotations

import contextlib
import errno
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
BRIDGE_DIR = REPO_ROOT / "contracts" / "pm-bridge"
for d in (BENCH_DIR, BRIDGE_DIR):
    if str(d) not in sys.path:
        sys.path.insert(0, str(d))

import _public_errors  # noqa: E402
import atlas_client  # noqa: E402
import client as pm_bridge  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from extensions import ExtensionContext, ExtensionRegistry  # noqa: E402
from _gateway_sync import public_sync_status  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth, GitSyncWorker  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


def _make_app(root: Path) -> Research1227App:
    kb = root / "kb"
    for d in ("blackboard", "kb/v3/_drafts", "kb/v3/handoffs", "tools"):
        (kb / d).mkdir(parents=True, exist_ok=True)
    (kb / "tools" / "registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
    return Research1227App(blackboard=BlackboardStore(kb), telemetry_path=root / "tel.jsonl")


def _payload(result: dict) -> dict:
    return json.loads(result["content"][0]["text"])


class ToolErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.app = _make_app(self.root)
        self.kb = self.app.blackboard.root
        self.stderr = io.StringIO()
        redirect = contextlib.redirect_stderr(self.stderr)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def _call_with(self, exc: BaseException, meta: dict | None = None) -> dict:
        with patch.object(BlackboardStore, "overview", side_effect=exc):
            return self.app.call_tool("pm1227_blackboard_overview", {}, meta=meta)

    def test_os_error_is_reported_as_internal_error_without_path(self) -> None:
        lock = self.kb / "blackboard" / ".bounties.lock"
        result = self._call_with(OSError(errno.EMFILE, "Too many open files", str(lock)), {"request_id": "req-abc"})
        body = _payload(result)
        self.assertTrue(result["isError"])
        self.assertEqual(body["error"], "internal_error")
        self.assertEqual(body["error_code"], "EMFILE")
        self.assertEqual(body["trace_id"], "req-abc")
        self.assertNotIn("request_id", body)
        text = result["content"][0]["text"]
        for leaked in (str(self.kb), ".bounties.lock", "Too many open files", "Errno"):
            self.assertNotIn(leaked, text)

    def test_filename_only_os_error_is_a_system_error(self) -> None:
        body = _payload(self._call_with(PermissionError(None, None, str(self.kb / "x.lock"))))
        self.assertEqual(body["error"], "internal_error")
        self.assertNotIn("x.lock", json.dumps(body))

    def test_real_missing_file_keeps_type_but_hides_path(self) -> None:
        missing = self.kb / "blackboard" / "does-not-exist.json"

        def overview(*_a, **_k):
            with open(missing, encoding="utf-8"):
                pass

        with patch.object(BlackboardStore, "overview", side_effect=overview):
            result = self.app.call_tool("pm1227_blackboard_overview", {})
        body = _payload(result)
        # A concurrent withdraw looks like this; clients keep seeing FileNotFoundError.
        self.assertEqual(body["error"], "FileNotFoundError")
        self.assertNotIn("does-not-exist", result["content"][0]["text"])
        self.assertNotIn(str(self.kb), result["content"][0]["text"])

    def test_wrapped_os_error_is_still_hidden(self) -> None:
        try:
            try:
                raise OSError(errno.EMFILE, "Too many open files", str(self.kb / "lean" / "Foo.lean"))
            except OSError as inner:
                raise RuntimeError(f"pm-atlas resident RPC 失败：{inner}") from inner
        except RuntimeError as wrapped:
            body = _payload(self._call_with(wrapped))
        self.assertEqual((body["error"], body["error_code"]), ("internal_error", "EMFILE"))
        self.assertNotIn("Foo.lean", json.dumps(body, ensure_ascii=False))

    def test_full_detail_is_kept_in_telemetry_and_stderr(self) -> None:
        lock = self.kb / "blackboard" / ".bounties.lock"
        self._call_with(OSError(errno.EMFILE, "Too many open files", str(lock)), {"request_id": "req-xyz"})
        row = [json.loads(line) for line in (self.root / "tel.jsonl").read_text(encoding="utf-8").splitlines()][-1]
        self.assertEqual(row["error_category"], "OSError")
        self.assertEqual(row["request_id"], "req-xyz")
        self.assertIn(".bounties.lock", row["error_message"])
        log = json.loads(self.stderr.getvalue().strip().splitlines()[-1])
        self.assertEqual((log["event"], log["trace_id"]), ("internal_error", "req-xyz"))
        self.assertIn(".bounties.lock", log["detail"])

    def test_stderr_keeps_detail_when_telemetry_cannot_be_written(self) -> None:
        with patch.object(self.app.telemetry, "record", side_effect=lambda **_k: None):
            body = _payload(self._call_with(OSError(errno.EMFILE, "Too many open files", str(self.kb / "a.lock"))))
        self.assertIn(body["trace_id"], self.stderr.getvalue())
        self.assertIn("a.lock", self.stderr.getvalue())

    def test_stdio_call_without_meta_gets_a_trace_id(self) -> None:
        body = _payload(self._call_with(OSError(errno.EIO, "I/O error", str(self.kb / "x"))))
        self.assertTrue(body["trace_id"].startswith("err-"))
        row = [json.loads(line) for line in (self.root / "tel.jsonl").read_text(encoding="utf-8").splitlines()][-1]
        self.assertEqual(row["request_id"], body["trace_id"])

    def test_business_errors_keep_their_type_and_message(self) -> None:
        for exc in (
            FileNotFoundError("草稿不存在：bar-s264-demo"),
            PermissionError("仅当前审稿锁持有者 (a) 或指挥部可释放软锁：d1"),
            ValueError("非法 entry_id：'x'（仅允许字母数字与 ._-，长度 2–96）"),
        ):
            with self.subTest(exc=type(exc).__name__):
                body = _payload(self._call_with(exc))
                self.assertEqual(body["error"], type(exc).__name__)
                self.assertEqual(body["message"], str(exc))

    def test_paths_in_other_messages_are_redacted_uniformly(self) -> None:
        real = _payload(self._call_with(RuntimeError(f"cannot parse {self.kb}/kb/v3/lemmas/x.json")))
        self.assertEqual(real["error"], "RuntimeError")
        self.assertEqual(real["message"], "cannot parse <server-path>")
        # A guessed path and a real server root produce the same output: no confirmation oracle.
        for guess in (str(REPO_ROOT), str(Path.home()), "/srv/not/a/root"):
            with self.subTest(guess=guess):
                body = _payload(self._call_with(ValueError(f"非法 entry_id：'{guess}'")))
                self.assertEqual(body["message"], "非法 entry_id：'<server-path>'")

    def test_ordinary_text_is_not_mangled(self) -> None:
        for text in ("see https://example.org/app/x for details", "kb/v3/lemmas/a.json is relative",
                     "ratio 1/2/3 and /register route"):
            with self.subTest(text=text):
                self.assertEqual(_payload(self._call_with(ValueError(text)))["message"], text)

    def test_bridge_network_error_gets_fixed_text(self) -> None:
        cause = urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))
        try:
            try:
                raise cause
            except urllib.error.URLError as exc:
                raise pm_bridge.BridgeError(f"network error on GET /p1/work: {exc.reason}") from exc
        except pm_bridge.BridgeError as bridge_exc:
            err = bridge_exc
        body = _payload(self._call_with(err))
        self.assertEqual(body["error"], "bridge_error")
        self.assertIn("ECONNREFUSED", body["message"])
        self.assertNotIn("Errno", body["message"])

    def test_bridge_business_error_keeps_text_without_paths(self) -> None:
        err = pm_bridge.BridgeError(f"outbox path escapes outbox_dir: {self.kb}/outbox/x.json", error_code="invalid_record")
        body = _payload(self._call_with(err))
        self.assertEqual(body["error"], "invalid_record")
        self.assertEqual(body["message"], "outbox path escapes outbox_dir: <server-path>")

    def test_atlas_failure_result_is_scrubbed(self) -> None:
        class _Atlas:
            def refresh(self):
                return {"ok": False, "error": "corrupt_kb_json: /srv/deploy/kb/v3/lemmas/x.json: bad"}

        self.app.atlas_client = _Atlas()
        body = _payload(self.app.call_tool("pm1227_atlas_refresh", {}))
        self.assertEqual(body["error"], "corrupt_kb_json: <server-path>: bad")


class GatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.app = _make_app(Path(td.name))
        auth = GatewayAuth({"tok-hq": {"agent_id": "hq-admin", "can_curate": True, "can_announce": True}})
        with patch.dict(os.environ, {"PM1227_JOIN_PASSKEY": ""}):
            self.gw = BlackboardGatewayServer(self.app, port=0, auth=auth)
        self.gw.start_background()
        self.addCleanup(self.gw.shutdown)
        redirect = contextlib.redirect_stderr(io.StringIO())
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def _post(self, path: str, body: dict) -> tuple[http.client.HTTPResponse, str]:
        conn = http.client.HTTPConnection(*self.gw.server_address, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", path, body=json.dumps(body),
                     headers={"Content-Type": "application/json", "Authorization": "Bearer tok-hq"})
        resp = conn.getresponse()
        return resp, resp.read().decode("utf-8")

    def test_http_error_carries_the_request_id_as_trace_id(self) -> None:
        err = OSError(errno.EMFILE, "Too many open files", str(self.app.blackboard.root / "blackboard" / ".bounties.lock"))
        with patch.object(BlackboardStore, "overview", side_effect=err):
            resp, raw = self._post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "pm1227_blackboard_overview", "arguments": {}}})
        inner = json.loads(json.loads(raw)["result"]["content"][0]["text"])
        self.assertEqual(inner["error"], "internal_error")
        self.assertEqual(inner["trace_id"], resp.getheader("X-Request-Id"))
        self.assertNotIn(".bounties.lock", raw)

    def test_admin_endpoint_message_hides_os_error(self) -> None:
        err = FileExistsError(errno.EEXIST, "File exists", str(self.app.blackboard.root / "blackboard" / "ann.json"))
        with patch.object(BlackboardStore, "publish_announcement", side_effect=err):
            resp, raw = self._post("/admin/announcements", {"action": "publish", "title": "t", "body": "b"})
        self.assertEqual(resp.status, 409)
        self.assertEqual(json.loads(raw)["error"], "announcement_exists")
        self.assertNotIn("ann.json", raw)
        self.assertNotIn("File exists", raw)

    def test_admin_endpoint_keeps_business_message(self) -> None:
        with patch.object(BlackboardStore, "publish_announcement", side_effect=ValueError("title 不能为空")):
            resp, raw = self._post("/admin/announcements", {"action": "publish"})
        self.assertEqual(resp.status, 400)
        self.assertEqual(json.loads(raw)["message"], "title 不能为空")


class GitSyncPublicStatusTests(unittest.TestCase):
    def test_public_status_reduces_last_error_to_its_code(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        worker = GitSyncWorker(Path(td.name), writer_lock=threading.RLock())
        for raw, code in (
            ("validate_kb_failed:Traceback … File \"/srv/kb/kb/scripts/validate_kb.py\"", "validate_kb_failed"),
            ("OSError:[Errno 24] Too many open files: '/srv/kb/blackboard/.bounties.lock'", "sync_failed"),
        ):
            with self.subTest(code=code):
                worker._set_result(error=raw, dirty=True)
                self.assertEqual(public_sync_status(worker.status())["last_error"], code)
                self.assertIn("/srv/kb", worker.status()["last_error"])


class AtlasAuditTests(unittest.TestCase):
    def test_audit_write_error_has_no_path_or_os_text(self) -> None:
        client = atlas_client.ResidentAtlasClient.__new__(atlas_client.ResidentAtlasClient)
        client.audit_path = Path("/proc/1/status")
        client.relay_baton_id = client.relay_arm = None
        client.relay_role = "worker"
        client.audit_write_error = None
        client._audit_lock = threading.Lock()
        client._rpc = lambda payload: {"ok": True, "hits": []}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            result = client.query("x")
        warning = result["audit_write_error"]
        self.assertEqual(set(warning), {"code", "error_type", "errno"})
        self.assertNotIn("/proc", json.dumps(warning))
        self.assertIn("/proc/1/status", err.getvalue())


class ExtensionListTests(unittest.TestCase):
    def test_no_absolute_path_for_dirs_outside_repo_and_home(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        outside = Path(td.name) / "srv" / "site-extensions"
        outside.mkdir(parents=True)
        (outside / "broken.py").write_text("raise OSError(2, 'No such file', '/etc/secret/config')\n", encoding="utf-8")
        inside = REPO_ROOT / "extensions"
        reg = ExtensionRegistry(enabled=True)
        reg.loaded_dirs = [str(inside)]
        reg.extensions = {"demo": {"id": "demo", "source": str(inside / "demo.py"), "tools": []}}
        reg.load_dir(outside, ExtensionContext(repo_root=REPO_ROOT, kb_v3_root=Path(td.name) / "kb" / "v3"))
        desc = reg.describe()
        self.assertEqual(desc["loaded_dirs"], ["extensions", "<ext-dir-1>"])
        self.assertEqual(desc["extensions"][0]["source"], "extensions/demo.py")
        self.assertEqual(desc["load_errors"][0]["source"], "<ext-dir-1>/broken.py")
        text = json.dumps(desc, ensure_ascii=False)
        for leaked in (td.name, str(REPO_ROOT), "/etc/secret"):
            self.assertNotIn(leaked, text)
        # Internal absolute paths are unchanged for dedupe and conflict checks.
        self.assertEqual(reg.loaded_dirs[1], str(outside.resolve()))


class ClassifierTests(unittest.TestCase):
    def test_is_system_error(self) -> None:
        self.assertTrue(_public_errors.is_system_error(OSError(errno.EMFILE, "x")))
        self.assertTrue(_public_errors.is_system_error(FileNotFoundError(errno.ENOENT, "x", "/p")))
        self.assertFalse(_public_errors.is_system_error(FileNotFoundError("草稿不存在：x")))
        self.assertFalse(_public_errors.is_system_error(ValueError("x")))

    def test_errno_name_not_applied_to_non_errno_errors(self) -> None:
        import ssl

        self.assertIsNone(_public_errors.errno_name(ssl.SSLError(1, "handshake")))
        self.assertEqual(_public_errors.errno_name(OSError(errno.EMFILE, "x")), "EMFILE")


if __name__ == "__main__":
    unittest.main()
