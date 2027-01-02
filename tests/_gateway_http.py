"""Gateway concurrency, Git synchronization and telemetry."""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

from blackboard import BlackboardStore
from gateway import BlackboardGatewayServer, GatewayAuth, GitSyncWorker
from mcp_server import Research1227App, TelemetryLogger

from _gateway_fixtures import _http_json, _make_kb_repo


class GatewayHttpCases:
    def test_gateway_telemetry_records_atlas_hits_and_depends_on(self) -> None:
        class FakeAtlas:
            def query(self, query, **kwargs):
                return {"ok": True, "retrieval_status": "direct_hits", "hits": [{"doc_id": "card-1"}]}

            def refresh(self):
                return {"ok": True}

        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            tel = Path(td) / "telemetry.jsonl"
            bb = BlackboardStore(repo)
            app = Research1227App(
                atlas_client=FakeAtlas(), kb_v3_root=repo / "kb/v3", blackboard=bb, telemetry_path=tel
            )
            app.call_tool("pm1227_atlas_query", {"query": "lemma"}, meta={"agent_id": "agent-a"})
            app.call_tool(
                "pm1227_blackboard_post",
                {
                    "entry_id": "telemetry-card",
                    "category": "routes",
                    "author_id": "agent-a",
                    "goal": "goal",
                    "findings": "finding",
                    "barriers": "barrier",
                    "depends_on": ["card-1"],
                },
            )
            events = [json.loads(line) for line in tel.read_text(encoding="utf-8").splitlines()]
            atlas = next(event for event in events if event["tool"] == "pm1227_atlas_query")
            self.assertEqual(atlas["agent_id"], "agent-a")
            self.assertEqual(atlas["extra"]["query"], "lemma")
            self.assertEqual(atlas["extra"]["hit_card_ids"], ["card-1"])
            self.assertEqual(atlas["extra"]["status"], "direct_hits")
            post = next(event for event in events if event["tool"] == "pm1227_blackboard_post")
            self.assertEqual(post["extra"]["depends_on"], ["card-1"])

    def test_failed_atlas_query_telemetry_records_query_and_error_status(self) -> None:
        atlas = Mock()
        atlas.query.side_effect = [RuntimeError("atlas unavailable"), {"ok": False, "retrieval_status": "query_failed"}]
        with tempfile.TemporaryDirectory() as td:
            tel = Path(td) / "telemetry_calls.jsonl"
            app = Research1227App(atlas_client=atlas, telemetry_path=tel)
            for term in ("exception", "negative-response"):
                result = app.call_tool("pm1227_atlas_query", {"query": term}, meta={"agent_id": "agent-a"})
                self.assertTrue(result["isError"])
            events = [json.loads(line) for line in tel.read_text(encoding="utf-8").splitlines()]
            for term, event in zip(("exception", "negative-response"), events, strict=True):
                self.assertFalse(event["ok"])
                self.assertEqual(event["tool"], "pm1227_atlas_query")
                self.assertEqual(event["agent_id"], "agent-a")
                self.assertGreaterEqual(event["duration_ms"], 0)
                self.assertEqual(event["retrieval_status"], "query_failed")
                self.assertEqual(event["extra"], {
                    "query": term, "status": "error", "hit_card_ids": [], "hit_count": 0,
                    "include_drafts": False,
                })

    def test_gateway_auth_monitor_tokens_and_10_thread_race(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            tel = Path(td) / "telemetry.jsonl"
            bb = BlackboardStore(repo)
            app = Research1227App(kb_v3_root=repo / "kb/v3", blackboard=bb, telemetry_path=tel)

            # 非回环无令牌拒绝启动
            with self.assertRaises(ValueError):
                BlackboardGatewayServer(app, host="0.0.0.0", port=0, auth=GatewayAuth())

            tokens = {
                "tok-editor": {"agent_id": "editor-1", "role": "synthesizer", "can_review": True, "can_curate": True},
                **{
                    f"tok-a{i}": {"agent_id": f"agent-{i}", "role": "explorer", "can_review": True, "can_curate": False}
                    for i in range(10)
                },
            }
            gw = BlackboardGatewayServer(app, host="127.0.0.1", port=0, auth=GatewayAuth(tokens))
            gw.start_background()
            host, port = gw.server_address
            base = f"http://{host}:{port}"
            try:
                # 1. /healthz, /api/blackboard, /monitor 均 200
                st, h = _http_json(f"{base}/healthz")
                self.assertEqual(st, 200)
                self.assertTrue(h["ok"])
                self.assertTrue(h["auth_enabled"])

                st, ab = _http_json(f"{base}/api/blackboard")
                self.assertEqual(st, 200)
                self.assertIn("overview", ab)

                with urllib.request.urlopen(f"{base}/monitor", timeout=10) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("大黑板实时监工台", html)

                # 2. 无令牌 401
                st, _ = _http_json(
                    f"{base}/mcp",
                    method="POST",
                    body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                self.assertEqual(st, 401)

                # 3. 普通 Agent 调 curate 被拒 403
                st, _ = _http_json(
                    f"{base}/mcp",
                    method="POST",
                    headers={"Authorization": "Bearer tok-a0"},
                    body={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "pm1227_blackboard_curate", "arguments": {"editor_id": "agent-0"}},
                    },
                )
                self.assertEqual(st, 403)

                # 4. 冒名 post 被拒 403
                st, _ = _http_json(
                    f"{base}/mcp",
                    method="POST",
                    headers={"Authorization": "Bearer tok-a0"},
                    body={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "pm1227_blackboard_post",
                            "arguments": {
                                "entry_id": "spoof-1",
                                "category": "routes",
                                "author_id": "agent-1",
                                "goal": "g",
                                "findings": "f",
                                "barriers": "b",
                            },
                        },
                    },
                )
                self.assertEqual(st, 403)

                # 5. 合法 Token + Token 计量头落入遥测
                st, r_ok = _http_json(
                    f"{base}/mcp",
                    method="POST",
                    headers={
                        "Authorization": "Bearer tok-editor",
                        "X-Model-Id": "test-model-x",
                        "X-Input-Tokens": "123",
                        "X-Output-Tokens": "45",
                        "X-Baton-Id": "baton-9",
                    },
                    body={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "pm1227_blackboard_overview", "arguments": {}},
                    },
                )
                self.assertEqual(st, 200)
                self.assertFalse(r_ok["result"]["isError"])
                evs = [json.loads(line) for line in tel.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(evs[-1]["model_id"], "test-model-x")
                self.assertEqual(evs[-1]["input_tokens"], 123)
                self.assertEqual(evs[-1]["output_tokens"], 45)
                self.assertEqual(evs[-1]["agent_id"], "editor-1")

                # 6. 10 线程并发抢同一悬赏：精确 1 胜 9 败
                barrier = threading.Barrier(10)
                outcomes: list[bool] = []
                lock = threading.Lock()

                def _worker(idx: int) -> None:
                    barrier.wait()
                    code, payload = _http_json(
                        f"{base}/mcp",
                        method="POST",
                        headers={"Authorization": f"Bearer tok-a{idx}"},
                        body={
                            "jsonrpc": "2.0",
                            "id": 100 + idx,
                            "method": "tools/call",
                            "params": {
                                "name": "pm1227_blackboard_claim",
                                "arguments": {"bounty_id": "bty-race-1", "agent_id": f"agent-{idx}", "role": "explorer"},
                            },
                        },
                    )
                    won = code == 200 and not payload.get("result", {}).get("isError", True)
                    with lock:
                        outcomes.append(won)

                threads = [threading.Thread(target=_worker, args=(i,)) for i in range(10)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=15)

                self.assertEqual(len(outcomes), 10)
                self.assertEqual(sum(outcomes), 1)
                # 验证 JSON 文件未被写坏
                bdata = json.loads((repo / "blackboard/bounties.json").read_text(encoding="utf-8"))
                target = next(b for b in bdata["bounties"] if b["id"] == "bty-race-1")
                self.assertEqual(target["status"], "claimed")
            finally:
                gw.shutdown()

    def test_git_sync_worker_commits_and_pushes_to_bare_remote(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bare = Path(td) / "remote.git"
            work = Path(td) / "work"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
            _make_kb_repo(work)
            subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "test-bot"], cwd=str(work), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=str(work), check=True)
            subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=str(work), check=True)
            (work / "BLACKBOARD.md").write_text("# init\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(work), check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(work), check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(work), check=True, capture_output=True)

            # 写入新草稿后执行一次同步
            bb = BlackboardStore(work)
            bb.post_card(
                entry_id="sync-draft-1",
                category="conjectures",
                author_id="agent-z",
                goal="测试自动同步",
                findings="正常",
                barriers="无",
            )
            bb.curate_digest(editor_id="editor-1", note="sync")

            worker = GitSyncWorker(work, writer_lock=threading.RLock(), branch="main", auto_push=True)
            status = worker.sync_once()
            self.assertIsNone(status["last_error"])
            self.assertEqual(status["sync_count"], 1)
            self.assertIsNotNone(status["last_commit"])
            self.assertFalse(status["pending_dirty"])

            remote_head = subprocess.check_output(
                ["git", "--git-dir", str(bare), "rev-parse", "main"], text=True
            ).strip()
            self.assertEqual(remote_head, status["last_commit"])


class GatewayTelemetryCases:
    def test_unwritable_log_preserves_mutation_sync_and_forbidden_response(self):
        self.log.mkdir()  # deterministic even when run as root
        sync = Mock()
        sync.status.return_value = {"enabled": True}
        self.gateway(sync=sync)
        status, response = self.call("claim", bounty_id="bty-race-1", role="explorer")
        self.assertEqual(status, 200)
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(self.bb.overview()["claimed_bounties_count"], 1)
        sync.mark_dirty.assert_called_once_with()
        self.assertEqual(self.call("curate")[0], 403)
        self.assertEqual(_http_json(self.base + "/healthz")[1]["telemetry_write_errors"], 2)
        self.log.rmdir()
        self.call("overview")
        self.assertEqual(len(self.log.read_text().splitlines()), 1)
        self.assertEqual(self.app.telemetry.summary()["telemetry_write_errors"], 2)

    def test_incremental_stats_no_dashboard_reparse_and_rotation(self):
        first = {"tool": "evicted", "ok": False, "agent_id": "old", "model_id": "old", "input_tokens": 8}
        event = {"tool": "kept", "duration_ms": 3, "input_tokens": 1, "output_tokens": 0}
        self.log.write_text(json.dumps(first) + "\n" + (json.dumps(event) + "\n") * 2000)
        self.app.telemetry = TelemetryLogger(self.log)
        self.gateway()
        before = self.app.telemetry.summary()
        self.assertEqual(before["total_calls"], 2001)
        # 顶层与 total_calls 同分母（全量累计）；滚动窗口单独置于 rolling_window。
        self.assertEqual(before["input_tokens"], 2008)
        self.assertEqual(before["error_calls"], 1)
        self.assertAlmostEqual(before["error_rate"], 1 / 2001)
        win = before["rolling_window"]
        self.assertEqual(win["window_calls"], 2000)
        self.assertEqual(win["window_capacity"], 2000)
        self.assertEqual(win["window_input_tokens"], 2000)
        self.assertEqual(win["window_error_calls"], 0)
        self.assertEqual(before["by_tool"], {"kept": 2000})
        self.assertEqual(before["by_model"], {})
        self.assertEqual(before["by_agent"], {})
        self.assertEqual(before["token_header_missing_rate"], 1 / 2001)
        original = Path.open
        reads = []

        def track(path, mode="r", *args, **kwargs):
            if path == self.log and "r" in mode:
                reads.append(mode)
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", track):
            self.call("overview")
            for _ in range(2):
                self.assertEqual(_http_json(self.base + "/healthz")[1]["total_calls"], 2002)
                tel = _http_json(self.base + "/api/blackboard")[1]["telemetry"]
                self.assertEqual(tel["by_tool"]["kept"], 1999)
                self.assertEqual(len(tel["recent"]), 15)
            self.assertEqual(reads, [])
            self.log.rename(self.root / "old.jsonl")
            self.log.write_text(json.dumps(event) + "\n")
            self.assertEqual(self.app.telemetry.summary()["total_calls"], 1)
            self.assertEqual(self.app.telemetry.summary()["total_calls"], 1)
            self.assertEqual(len(reads), 1)
            self.log.write_text("")
            self.assertEqual(self.app.telemetry.summary()["total_calls"], 0)

    def test_http_duration_includes_time_queued_on_writer_lock(self):
        gw = self.gateway()
        entered = threading.Event()
        original = gw.writer_lock

        class ObservedLock:
            def acquire(self, **kwargs):
                entered.set()
                return original.acquire(**kwargs)

            def release(self):
                original.release()

        gw.writer_lock = ObservedLock()
        with patch("gateway.time.perf_counter", return_value=10.0) as clock:
            with original:
                worker = threading.Thread(target=self.call, args=("claim",),
                                          kwargs={"bounty_id": "bty-race-1", "role": "explorer"})
                worker.start()
                self.assertTrue(entered.wait(timeout=5))
                clock.return_value = 10.75
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
        event = json.loads(self.log.read_text())
        self.assertTrue(event["ok"])
        self.assertEqual(event["duration_ms"], 750)

    def test_reference_telemetry_http_json_html_and_errors(self):
        self.gateway()
        self.assertEqual(self.app.telemetry.summary()["total_calls"], 0)
        with patch("mcp_server.time.perf_counter", side_effect=[1, 1.125, 2, 2.25]):
            self.call("overview", headers={"X-Model-Id": "gpt-test", "X-Input-Tokens": "0",
                                           "X-Output-Tokens": "42", "X-Retry-Count": "2"})
            self.call("renew", headers={"X-Input-Tokens": "1", "X-Output-Tokens": "-1", "X-Retry-Count": "-1"})
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([e["ok"] for e in events], [True, False])
        self.assertEqual([e["duration_ms"] for e in events], [125, 250])
        self.assertEqual([e["retry_count"] for e in events], [2, 0])
        self.assertEqual([e["token_headers_present"] for e in events], [True, False])
        self.assertTrue(all(e["token_telemetry_mode"] == "reference_only" for e in events))
        summary = _http_json(self.base + "/monitor", headers={"Accept": "application/json"})[1]["telemetry"]
        self.assertEqual(summary, _http_json(self.base + "/api/blackboard")[1]["telemetry"])
        self.assertEqual(summary["total_calls"], 2)
        self.assertEqual(summary["avg_duration_ms"], 187.5)
        self.assertEqual(summary["token_header_missing_rate"], 0.5)
        self.assertEqual(summary["total_retries"], 2)
        with urllib.request.urlopen(self.base + "/monitor", timeout=10) as response:
            html = response.read().decode()
        for field in ("reference_only", "token_header_missing_rate", "avg_duration_ms", "total_calls"):
            self.assertIn(field, html)

    def test_legacy_telemetry_and_missing_headers_outside_recent_window(self):
        self.log.write_text('{"tool":"legacy","input_tokens":0,"output_tokens":0}\n\n{bad\n')
        self.app.call_tool("pm1227_blackboard_overview", {})
        event = json.loads(self.log.read_text().splitlines()[-1])
        self.assertIs(event["token_headers_present"], False)
        self.assertEqual(event["retry_count"], 0)
        summary = self.app.telemetry.summary()
        self.assertEqual(summary["total_calls"], 2)
        self.assertEqual(summary["token_header_missing_rate"], 0.5)
        self.assertEqual(summary["avg_duration_ms"], event["duration_ms"])
