#!/usr/bin/env python3
"""纯黑板审稿闭环、租约回收、编辑部增删悬赏、单写入者 HTTP/MCP 网关与 Git 同步单测。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
BENCH_1227_DIR = ROOT / "contracts" / "bench-1227"
if str(BENCH_1227_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_1227_DIR))

from blackboard import BlackboardStore, _model_family  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth, GitSyncWorker  # noqa: E402
from mcp_server import Research1227App, TOOL_SPECS, TelemetryLogger  # noqa: E402


def _make_kb_repo(base: Path) -> Path:
    for rel in (
        "blackboard",
        "tools",
        "kb/v3/lemmas",
        "kb/v3/routes",
        "kb/v3/barriers",
        "kb/v3/counterexamples",
        "kb/v3/handoffs",
        "kb/v3/_drafts",
    ):
        (base / rel).mkdir(parents=True, exist_ok=True)
    (base / "kb/v3/lemmas/lem-base.json").write_text(
        json.dumps(
            {
                "entry_id": "lem-base",
                "title": "基础引理",
                "trust_state": "reviewed",
                "depends_on": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (base / "kb/v3/routes/route-dep.json").write_text(
        json.dumps(
            {
                "entry_id": "route-dep",
                "title": "依赖基础引理的路线",
                "trust_state": "reviewed",
                "depends_on": ["lem-base"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (base / "blackboard/state.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    (base / "blackboard/bounties.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "bounties": [
                    {
                        "id": "bty-race-1",
                        "title": "并发抢单测试悬赏",
                        "role": "explorer",
                        "priority": "P0",
                        "status": "open",
                        "claimed_by": None,
                    },
                    {
                        "id": "bty-exp-1",
                        "title": "过期租约测试悬赏",
                        "role": "refuter",
                        "priority": "P1",
                        "status": "claimed",
                        "claimed_by": "ghost-agent",
                        "claimed_role": "refuter",
                        "claimed_at": "2020-01-01T00:00:00Z",
                        "lease_expires_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (base / "tools/registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
    return base


def _http_json(url: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        with exc:
            raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(raw) if raw.startswith("{") else {"raw": raw}


class BlackboardReviewAndGatewayTests(unittest.TestCase):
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

    def _registration_server(self, **options):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        auth = GatewayAuth({"test-key": {"agent_id": "editor"}}, token_file=root / "tokens.json")
        app = Research1227App(blackboard=BlackboardStore(_make_kb_repo(root / "kb")),
                              telemetry_path=root / "calls.jsonl")
        gw = BlackboardGatewayServer(app, port=0, auth=auth,
                                     registration_passkey="test-invite", **options)
        gw.start_background()
        self.addCleanup(gw.shutdown)
        return gw

    def test_registration_ignores_rotating_forwarded_headers_by_default(self):
        with patch.dict(os.environ, PM1227_TRUSTED_PROXY=""):
            gw = self._registration_server(registration_per_ip_limit=2)
        host, port = gw.server_address
        for i, expected in enumerate((403, 403, 429), 1):
            status, _ = _http_json(
                f"http://{host}:{port}/register", method="POST",
                body={"agent_id": f"agent-{i}", "passkey": "wrong"},
                headers={"X-Forwarded-For": f"198.51.100.{i}"},
            )
            self.assertEqual(status, expected)
        self.assertEqual(set(gw._registration_by_ip), {"127.0.0.1"})

    def test_registration_proxy_uses_last_hop_and_validates_ip(self):
        gw = self._registration_server(trusted_proxy=True, registration_per_ip_limit=1)
        host, port = gw.server_address
        for forwarded, expected in (("192.0.2.1, 2001:db8::1", 403), ("192.0.2.2, 2001:db8::01", 429),
                                    ("invalid", 403), ("also-invalid", 429)):
            status, _ = _http_json(
                f"http://{host}:{port}/register", method="POST", body={"passkey": "wrong"},
                headers={"X-Forwarded-For": forwarded},
            )
            self.assertEqual(status, expected)
        self.assertEqual(set(gw._registration_by_ip), {"127.0.0.1", "2001:db8::1"})

    def test_registration_sweeps_expired_ips_and_bounds_active_keys(self):
        gw = self._registration_server(registration_window_secs=60, registration_per_ip_limit=1,
                                       registration_max_ip_keys=2, registration_global_limit=3)
        with patch("gateway.time.monotonic", return_value=0.0) as clock:
            self.assertTrue(gw._registration_allowed("192.0.2.1"))
            clock.return_value = 10.0
            self.assertTrue(gw._registration_allowed("192.0.2.2"))
            for i in range(3, 100):
                self.assertFalse(gw._registration_allowed(f"192.0.2.{i}"))
            self.assertEqual(set(gw._registration_by_ip), {"192.0.2.1", "192.0.2.2"})
            clock.return_value = 60.0
            self.assertTrue(gw._registration_allowed("192.0.2.3"))
            self.assertEqual(set(gw._registration_by_ip), {"192.0.2.2", "192.0.2.3"})
            clock.return_value = 120.0
            self.assertFalse(gw._registration_allowed("192.0.2.4"))  # global limit
            self.assertFalse(gw._registration_by_ip)
            clock.return_value = 3600.0
            self.assertTrue(gw._registration_allowed("192.0.2.4"))

    def test_review_requires_evidence_for_bare_lgtm_and_records_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.post_card(
                entry_id="review-evidence", category="routes", author_id="agent-a",
                goal="goal", findings="finding", barriers="barrier",
            )
            with self.assertRaisesRegex(ValueError, "LGTM"):
                bb.review_draft("review-evidence", "agent-b", "accepted", "LGTM")
            result = bb.review_draft(
                "review-evidence", "agent-b", "accepted", "LGTM",
                model_id="review-model", verification_method="counterexample-check",
                evidence_summary="recomputed the boundary case and checked the cited dependency",
            )
            self.assertEqual(result["trust_state"], "reviewed")
            review = json.loads((repo / "kb/v3/routes/review-evidence.json").read_text(encoding="utf-8"))["review"]
            self.assertEqual(review["model_id"], "review-model")
            self.assertEqual(review["verification_method"], "counterexample-check")

    def test_direct_review_rejects_blank_evidence_for_bare_lgtm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.post_card(
                entry_id="review-blank-evidence", category="routes", author_id="agent-a",
                goal="goal", findings="finding", barriers="barrier",
            )
            for evidence in ("   ", " LGTM! ", "unknown", "Manual", "N/A", "无", [], False):
                with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, "evidence_summary"):
                    bb.review_draft("review-blank-evidence", "agent-b", "accepted", "LGTM",
                                    evidence_summary=evidence, model_id="model-b", verification_method="replay")
            for note in ("   ", " LGTM. ", "unknown", "manual"):
                with self.subTest(note=note), self.assertRaises(ValueError):
                    bb.review_draft("review-blank-evidence", "agent-b", "accepted", note)
            app = Research1227App(blackboard=bb, telemetry_path=Path(td) / "tel.jsonl")
            for field, value in (("model_id", "unknown"), ("verification_method", "manual"),
                                 ("evidence_summary", "   "), ("note", 42)):
                args = dict(entry_id="review-blank-evidence", reviewer_id="agent-b", decision="accepted",
                            note="LGTM", evidence_summary="Replayed the boundary case.",
                            model_id="model-b", verification_method="replay")
                args[field] = value
                with self.subTest(field=field):
                    self.assertTrue(app.call_tool("pm1227_blackboard_review", args)["isError"])
            self.assertEqual(bb.list_drafts()["drafts"][0]["review_count"], 0)

    def test_missing_review_fields_leave_draft_and_bounty_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            bb.claim_bounty("bty-race-1", "agent-a", "explorer")
            bb.post_card(entry_id="proof-1", category="routes", author_id="agent-a",
                         goal="bound", findings="holds for n > 0", barriers="check zero",
                         bounty_id="bty-race-1")
            draft = repo / "kb/v3/_drafts/proof-1.json"
            bounty = repo / "blackboard/bounties.json"
            before = (draft.read_bytes(), bounty.read_bytes())
            evidence = dict(model_id="review-model", verification_method="boundary-check",
                            evidence_summary="Recomputed the bound at n=0 and n=1.")
            for field in evidence:
                incomplete = evidence.copy()
                del incomplete[field]
                with self.subTest(missing=field):
                    with self.assertRaisesRegex(ValueError, field):
                        bb.review_draft("proof-1", "agent-b", "accepted", "Checked both endpoints.",
                                        bounty_action="complete", **incomplete)
                    self.assertEqual((draft.read_bytes(), bounty.read_bytes()), before)
                    self.assertFalse((repo / "kb/v3/routes/proof-1.json").exists())

            subprocess.run([
                sys.executable, str(BENCH_1227_DIR / "workbench_cli.py"), "bb-review",
                "--kb-repo", str(repo), "--entry-id", "proof-1", "--reviewer", "agent-b",
                "--decision", "needs_revision", "--note", "Clarify the lower endpoint.",
                "--model-id", evidence["model_id"], "--verification-method", evidence["verification_method"],
                "--evidence-summary", evidence["evidence_summary"],
            ], check=True, capture_output=True, timeout=10)
            review = json.loads(draft.read_text(encoding="utf-8"))["review"]
            self.assertEqual({key: review[key] for key in evidence}, evidence)

    def test_pure_blackboard_review_and_refutation_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            app = Research1227App(kb_v3_root=repo / "kb/v3", blackboard=bb, telemetry_path=Path(td) / "tel.jsonl")
            self.assertEqual(len(TOOL_SPECS), 20)

            # 1. 认领 + 投递草稿 + 列表（认领时已顺带回收过期的 bty-exp-1）
            c1 = bb.claim_bounty("bty-race-1", "agent-a", "explorer", ttl_minutes=60)
            self.assertIn("bty-exp-1", c1["reaped_expired_ids"])
            bb.post_card(
                entry_id="cand-review-1",
                category="routes",
                author_id="agent-a",
                goal="探索新上界",
                findings="条件成立",
                barriers="需独立复核",
                bounty_id="bty-race-1",
            )
            dl = bb.list_drafts()
            self.assertEqual(dl["total"], 1)
            self.assertEqual(dl["drafts"][0]["entry_id"], "cand-review-1")

            check = dict(model_id="review-model", verification_method="proof-check",
                         evidence_summary="逐项核对上界推导，确认结论只在所列条件下成立。")

            # 2. 禁止自审
            with self.assertRaises(PermissionError):
                bb.review_draft("cand-review-1", "agent-a", "accepted", "self approve", **check)

            # 3. 退修保留在 _drafts/
            rev1 = bb.review_draft("cand-review-1", "agent-b", "needs_revision", "补齐条件说明", **check)
            self.assertEqual(rev1["trust_state"], "draft")
            self.assertTrue((repo / "kb/v3/_drafts/cand-review-1.json").is_file())

            # 4. 非作者通过 → 晋级 reviewed 并关闭悬赏
            rev2 = bb.review_draft("cand-review-1", "agent-b", "accepted", "复核通过",
                                   bounty_action="complete", **check)
            self.assertEqual(rev2["trust_state"], "reviewed")
            self.assertTrue((repo / "kb/v3/routes/cand-review-1.json").is_file())
            self.assertFalse((repo / "kb/v3/_drafts/cand-review-1.json").exists())
            self.assertEqual(rev2["bounty_updated"]["status"], "completed")

            # 5. 证伪立墓碑并传播 needs_recheck 给依赖卡片
            bb.post_card(
                entry_id="ce-base-1",
                category="counterexamples",
                author_id="agent-c",
                goal="反驳基础引理",
                findings="找到反例",
                barriers="无",
                refutes=["lem-base"],
            )
            r_ref = bb.review_draft(
                "ce-base-1", "agent-b", "refuted", "反例成立", model_id="review-model",
                verification_method="counterexample-check", evidence_summary="将反例代入 lem-base，前提成立但结论不成立。",
            )
            self.assertEqual(r_ref["trust_state"], "refuted")
            self.assertTrue((repo / "kb/v3/barriers/ce-base-1.json").is_file())
            self.assertIn("lem-base", r_ref["marked_stale_entries"])
            self.assertIn("route-dep", r_ref["marked_stale_entries"])
            dep_doc = json.loads((repo / "kb/v3/routes/route-dep.json").read_text(encoding="utf-8"))
            self.assertTrue(dep_doc["needs_recheck"])
            self.assertEqual(dep_doc["stale_reason"], "refuted_by:ce-base-1")

            # 6. 验证 MCP 层调用 list_drafts 与 curate 回收过期租约、增删悬赏并保留协议链接
            bp = repo / "blackboard/bounties.json"
            b_doc = json.loads(bp.read_text(encoding="utf-8"))
            b_doc["bounties"].append(
                {
                    "id": "bty-exp-2",
                    "title": "待修剪回收的过期悬赏",
                    "role": "synthesizer",
                    "priority": "P2",
                    "status": "claimed",
                    "claimed_by": "stale-agent",
                    "claimed_role": "synthesizer",
                    "claimed_at": "2020-01-01T00:00:00Z",
                    "lease_expires_at": (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )
            bp.write_text(json.dumps(b_doc, ensure_ascii=False), encoding="utf-8")

            res_cur = app.call_tool(
                "pm1227_blackboard_curate",
                {
                    "editor_id": "editor-1",
                    "note": "二公预演修剪",
                    "add_bounties": [{"id": "bty-new-1", "title": "新悬赏", "role": "formalizer", "priority": "P1"}],
                    "close_bounty_ids": ["bty-exp-1"],
                },
            )
            self.assertFalse(res_cur["isError"])
            cur_data = json.loads(res_cur["content"][0]["text"])
            self.assertIn("bty-exp-2", cur_data["reaped_expired_ids"])
            self.assertEqual(cur_data["added_bounty_ids"], ["bty-new-1"])
            self.assertEqual(cur_data["closed_bounty_ids"], ["bty-exp-1"])
            bb_md = (repo / "BLACKBOARD.md").read_text(encoding="utf-8")
            self.assertIn("blackboard/MODERATOR_PROTOCOL.md", bb_md)
            self.assertIn("bty-new-1", bb_md)

    def test_lease_expiry_reap_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            ov = bb.overview()
            self.assertEqual(ov["expired_reclaimable_count"], 1)

            # 自动回收过期租约后可被新 Agent 认领
            c = bb.claim_bounty("bty-exp-1", "agent-fresh", "refuter", ttl_minutes=30)
            self.assertTrue(c["ok"])
            self.assertIn("bty-exp-1", c["reaped_expired_ids"])
            self.assertEqual(c["bounty"]["claimed_by"], "agent-fresh")

            # 非认领者且非强制释放被拒
            with self.assertRaises(PermissionError):
                bb.release_bounty("bty-exp-1", "other-agent", force=False)

            # 认领者主动退单成功
            rel = bb.release_bounty("bty-exp-1", "agent-fresh", reason="换题")
            self.assertEqual(rel["bounty"]["status"], "open")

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

    def test_registered_scope_allows_reads_and_posts_but_denies_other_tools(self):
        gw = self._registration_server()
        host, port = gw.server_address
        base = f"http://{host}:{port}"
        status, created = _http_json(base + "/register", method="POST",
                                     body={"agent_id": "agent-new", "passkey": "test-invite"})
        self.assertEqual(status, 201)
        headers = {"Authorization": "Bearer " + created["token"]}

        def call(tool, **arguments):
            return _http_json(base + "/mcp", method="POST", headers=headers, body={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            })

        for tool in ("pm1227_pm_create_work", "pm1227_pm_claim", "pm1227_pm_review",
                     "pm1227_pm_submit_handoff", "pm1227_blackboard_review", "pm1227_blackboard_curate",
                     "pm1227_blackboard_claim", "pm1227_blackboard_renew", "pm1227_blackboard_release", "pm1227_atlas_refresh",
                     "pm1227_lean_verify", "ext_future_tool"):
            with self.subTest(tool=tool):
                self.assertEqual(call(tool)[0], 403)
        self.assertEqual(_http_json(base + "/admin/promote-reviewer", method="POST", headers=headers,
                                    body={"agent_id": "agent-new"})[0], 403)
        status, response = call("pm1227_blackboard_overview")
        self.assertEqual(status, 200)
        self.assertFalse(response["result"]["isError"])
        status, response = call("pm1227_blackboard_post", entry_id="draft-01", category="problems",
                                goal="Check endpoint", findings="Open question", barriers="Missing bound")
        self.assertEqual(status, 200)
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(gw.app.blackboard.list_drafts()["drafts"][0]["author_id"], "agent-new")

        gw.app.blackboard.post_card(entry_id="draft-02", category="routes", author_id="agent-other",
                                    goal="Prove bound", findings="Holds for n > 0", barriers="Check zero")
        headers["X-Model-Id"] = "untrusted-model"
        review = dict(entry_id="draft-02", decision="needs_revision", note="Clarify the domain.",
                      verification_method="boundary-check", evidence_summary="The n=0 case is undefined.")
        self.assertEqual(call("pm1227_blackboard_review", **review)[0], 403)
        gw.auth.promote_reviewer("agent-new", model_id="review-model")
        status, response = call("pm1227_blackboard_review", **review)
        self.assertEqual(status, 200)
        self.assertFalse(response["result"]["isError"])
        draft = gw.app.blackboard.root / "kb/v3/_drafts/draft-02.json"
        record = json.loads(draft.read_text(encoding="utf-8"))["review"]
        self.assertEqual(record["model_id"], "review-model")
        self.assertEqual(record["reviewer_id"], "agent-new")
        self.assertEqual(call("pm1227_pm_create_work")[0], 403)
        self.assertEqual(call("ext_future_tool")[0], 403)

    @unittest.skipUnless(os.name == "posix", "requires symlinks and POSIX permissions")
    def test_token_store_rejects_symlinks_and_never_chmods_after_replace(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tokens.json"
            target = Path(td) / "other.json"
            target.write_text("{}", encoding="utf-8")
            path.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "symlink"):
                GatewayAuth.from_json_file(path)
            with self.assertRaisesRegex(ValueError, "symlink"):
                GatewayAuth(token_file=path)
            path.unlink()
            path.write_text("{}", encoding="utf-8")
            auth = GatewayAuth.from_json_file(path)
            with patch("gateway.os.chmod", side_effect=AssertionError("path chmod")):
                created = auth.register_agent("agent-new")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                auth.promote_reviewer("agent-new")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            header = "Bearer " + created["token"]
            self.assertEqual(GatewayAuth.from_json_file(path).authenticate(header), auth.authenticate(header))
            path.unlink()
            path.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "symlink"):
                auth.register_agent("another-agent")
            self.assertEqual(target.read_text(encoding="utf-8"), "{}")

    def test_token_store_write_failure_rolls_back_registration_and_promotion(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tokens.json"
            auth = GatewayAuth(token_file=path)
            created = auth.register_agent("agent-new")
            before = path.read_bytes()
            with patch("gateway.os.replace", side_effect=OSError("write failed")):
                with self.assertRaises(OSError):
                    auth.promote_reviewer("agent-new")
                with self.assertRaises(OSError):
                    auth.register_agent("another-agent")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertFalse(auth.authenticate("Bearer " + created["token"])["can_review"])
            auth.register_agent("another-agent")  # The failed attempt did not reserve this ID.

    def test_safe_registration_join_and_hq_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            tel = Path(td) / "telemetry.jsonl"
            token_file = Path(td) / "tokens.json"
            tokens = {
                "hq-token": {"agent_id": "hq-editor", "role": "synthesizer", "can_review": True, "can_curate": True},
                "tok-a": {"agent_id": "agent-a", "role": "explorer", "can_review": False, "can_curate": False},
            }
            token_file.write_text(json.dumps(tokens), encoding="utf-8")
            auth = GatewayAuth.from_json_file(token_file)
            app = Research1227App(
                kb_v3_root=repo / "kb/v3", blackboard=BlackboardStore(repo), telemetry_path=tel
            )
            gw = BlackboardGatewayServer(
                app, host="127.0.0.1", port=0, auth=auth,
                registration_passkey="join-secret", registration_per_ip_limit=10,
            )
            gw.start_background()
            host, port = gw.server_address
            base = f"http://{host}:{port}"
            try:
                with urllib.request.urlopen(f"{base}/join.md", timeout=10) as resp:
                    onboarding = resp.read().decode("utf-8")
                self.assertIn("/register", onboarding)
                self.assertNotIn("join-secret", onboarding)

                status, invalid = _http_json(
                    base + "/register", method="POST",
                    body={"agent_id": "agent-new", "passkey": "wrong"},
                )
                self.assertEqual(status, 403)
                self.assertEqual(invalid["error"], "invalid_join_passkey")
                status, created = _http_json(
                    base + "/register", method="POST",
                    body={"agent_id": "agent-new", "passkey": "join-secret"},
                )
                self.assertEqual(status, 201)
                self.assertFalse(created["can_review"])
                self.assertFalse(created["can_curate"])
                self.assertEqual(created["scope"], "draft_question")
                self.assertNotIn("join-secret", json.dumps(created))
                self.assertEqual(os.stat(token_file).st_mode & 0o777, 0o600)

                status, _ = _http_json(
                    base + "/admin/promote-reviewer", method="POST",
                    body={"agent_id": "agent-new"}, headers={"Authorization": "Bearer tok-a"},
                )
                self.assertEqual(status, 403)
                status, promoted = _http_json(
                    base + "/admin/promote-reviewer", method="POST",
                    body={"agent_id": "agent-new"}, headers={"Authorization": "Bearer " + "hq-token"},
                )
                self.assertEqual(status, 200)
                self.assertTrue(promoted["can_review"])
                status, _ = _http_json(
                    base + "/register", method="POST",
                    body={"agent_id": "agent-new", "passkey": "join-secret"},
                )
                self.assertEqual(status, 409)
                status, _ = _http_json(
                    base + "/register", method="POST",
                    body={"agent_id": "admin-evil", "passkey": "join-secret"},
                )
                self.assertEqual(status, 400)
            finally:
                gw.shutdown()


class P1BlackboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = _make_kb_repo(Path(tmp.name))
        self.bb = BlackboardStore(self.root)
        self.log = self.root / "telemetry_calls.jsonl"
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.log)
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        clock = patch("blackboard._now_utc", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        env = patch.dict(os.environ, {"PM1227_BOUNTY_SHORT_TTL_MINUTES": "", "PM1227_BOUNTY_LONG_TTL_MINUTES": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_task_tiers_overrides_and_reclaim_at_exact_expiry(self):
        short = ("review", "refute", "counterexample", "regression", "verify")
        long = ("explore", "formalize", "analytic", "synthesize", "other")
        self.bb.curate_digest(editor_id="editor", add_bounties=[
            {"id": task, "task_type": task, "title": task, "role": "explorer"} for task in short + long
        ])
        for task in short + long:
            with self.subTest(task=task):
                bounty = self.bb.claim_bounty(task, "agent-a", "explorer")["bounty"]
                expiry = datetime.fromisoformat(bounty["lease_expires_at"])
                self.assertEqual((expiry - self.now).total_seconds(), 1800 if task in short else 7200)
        self.clock.return_value = self.now + timedelta(minutes=30)
        claim = self.bb.claim_bounty("review", "agent-b", "explorer")
        self.assertCountEqual(claim["reaped_expired_ids"], short)
        self.assertEqual(self.bb.overview()["claimed_bounties_count"], 6)
        self.clock.return_value = self.now + timedelta(minutes=120)
        reaped = self.bb.curate_digest(editor_id="editor")["reaped_expired_ids"]
        self.assertCountEqual(reaped, (*long, "review"))
        with patch.dict(os.environ, PM1227_BOUNTY_SHORT_TTL_MINUTES="15", PM1227_BOUNTY_LONG_TTL_MINUTES="150"):
            for task, override, expected in (("review", None, 15), ("explore", None, 150), ("verify", 60, 15),
                                             ("bty-exp-1", None, 15), ("bty-race-1", None, 150)):
                b = self.bb.claim_bounty(task, "agent-c", "explorer", ttl_minutes=override)["bounty"]
                self.assertEqual(b["lease_ttl_minutes"], expected)

    def test_renewal_requires_current_owner_and_progress_and_never_stacks(self):
        bid = "bty-race-1"
        with self.assertRaises(RuntimeError):
            self.bb.renew_bounty(bid, "agent-a", progress_note="unclaimed")
        self.bb.claim_bounty(bid, "agent-a", "explorer", ttl_minutes=45)
        self.clock.return_value = self.now + timedelta(minutes=15)
        with self.assertRaises(PermissionError):
            self.bb.renew_bounty(bid, "agent-b", progress_note="wrong owner")
        for invalid in ("  ", None, 42):
            with self.assertRaises(ValueError):
                self.bb.renew_bounty(bid, "agent-a", progress_note=invalid)
        for progress in ({"progress_note": "checked cases 1–10"}, {"artifact_ref": "runs/10.json"}):
            b = self.bb.renew_bounty(bid, "agent-a", **progress)["bounty"]
            self.assertEqual(b["lease_expires_at"], "2030-01-01T01:00:00Z")
            self.assertEqual(b["claimed_at"], "2030-01-01T00:00:00Z")
            self.assertTrue(progress.items() <= b["last_heartbeat"].items())
        self.clock.return_value = self.now + timedelta(hours=1)
        with self.assertRaises(RuntimeError):
            self.bb.renew_bounty(bid, "agent-a", artifact_ref="late.json")
        reclaimed = self.bb.claim_bounty(bid, "agent-b", "explorer")
        self.assertIn(bid, reclaimed["reaped_expired_ids"])
        self.assertNotIn("last_heartbeat", reclaimed["bounty"])

    def gateway(self, tokens=None, sync=None):
        auth = GatewayAuth(tokens or {
            "owner": {"agent_id": "agent-a"}, "editor": {"agent_id": "agent-b", "can_curate": True},
        })
        gw = BlackboardGatewayServer(self.app, port=0, auth=auth, git_sync=sync)
        gw.start_background()
        self.addCleanup(gw.shutdown)
        self.base = "http://%s:%s" % gw.server_address
        return gw

    def call(self, tool, token="owner", headers=None, **args):
        return _http_json(self.base + "/mcp", method="POST",
                          headers={"Authorization": "Bearer " + token, **(headers or {})},
                          body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "pm1227_blackboard_" + tool, "arguments": args}})

    def test_gateway_cannot_invent_an_independent_family_or_hq_dispute(self):
        self.gateway({
            "one": {"agent_id": "first", "model_id": "gpt-5"},
            "two": {"agent_id": "second", "model_family": "openai"},
            "three": {"agent_id": "third", "model_family": "anthropic"},
            "unbound": {"agent_id": "fourth"},
        })
        self.post(core_route=True)
        args = dict(entry_id="route-01", decision="accepted", note="Checked endpoints",
                    verification_method="replay", evidence_summary="All endpoints positive",
                    model_id="claude-spoof", model_family="anthropic", model_family_verified=True,
                    identity={"model_family": "anthropic"})
        for token in ("one", "two", "unbound"):
            status, response = self.call("review", token, {"X-Model-Id": "gemini-spoof"}, **args)
            self.assertEqual(status, 200)
            result = json.loads(response["result"]["content"][0]["text"])
            self.assertEqual(result["verification_status"], "needs_second_review")
            self.assertFalse(result["needs_hq_review"])
        history = json.loads((self.root / result["path"]).read_text())["review_history"]
        self.assertEqual([r["model_family"] for r in history], ["openai", "openai", None])
        self.assertEqual(history[0]["model_id"], "gpt-5")
        self.assertFalse(history[-1]["model_family_verified"])
        self.assertEqual(json.loads(self.log.read_text().splitlines()[0])["model_id"], "gemini-spoof")
        args["decision"] = "refuted"
        args.pop("model_id")
        self.assertEqual(self.call("review", "unbound", {"X-Model-Id": "claude-4"}, **args)[0], 403)
        args["model_id"] = "claude-4"
        self.call("review", "unbound", **args)
        self.assertEqual(self.bb.overview()["hq_alerts"], [])
        args["decision"] = "accepted"
        result = self.call("review", "three", **args)[1]["result"]
        self.assertEqual(json.loads(result["content"][0]["text"])["trust_state"], "reviewed")

    def test_historical_and_stdio_model_claims_do_not_vote(self):
        self.post(core_route=True)
        path = self.root / "kb/v3/_drafts/route-01.json"
        draft = json.loads(path.read_text())
        old = dict(reviewer_id="legacy", decision="accepted", model_id="claude-4", model_family="anthropic",
                   verification_method="replay", evidence_summary="Replayed every case")
        draft["review_history"] = [old, dict(old, reviewer_id="bad", model_family="unknown", model_family_verified=True)]
        path.write_text(json.dumps(draft))
        args = dict(old, reviewer_id="stdio", note="Checked boundary", entry_id="route-01",
                    reviewer_identity={"agent_id": "stdio", "model_family": "anthropic"})
        result = self.app.call_tool("pm1227_blackboard_review", args, meta={"model_id": "claude-4"})
        self.assertFalse(result["isError"])
        self.assertFalse(json.loads(path.read_text())["review"]["model_family_verified"])
        self.assertEqual(self.review()["verification_status"], "needs_second_review")
        self.assertEqual(self.review("second", "gemini-3")["trust_state"], "reviewed")

    def test_hq_provisions_and_persists_canonical_family(self):
        path = self.root / "tokens.json"
        auth = GatewayAuth(token_file=path)
        created = auth.register_agent("review-agent")
        self.assertIsNone(created["model_family"])
        with self.assertRaises(ValueError):
            auth.promote_reviewer("review-agent", model_family="unknown")
        auth.promote_reviewer("review-agent", model_family="Claude")
        identity = GatewayAuth.from_json_file(path).authenticate("Bearer " + created["token"])
        self.assertEqual(identity["model_family"], "anthropic")

    def test_analytic_and_explicit_double_review_bounties_override_card_flags(self):
        self.bb.curate_digest(editor_id="editor", add_bounties=[
            dict(id="analysis", title="Open", role="explorer", task_type="analytic"),
            dict(id="special", title="Special", role="refuter", requires_double_review=True),
        ])
        for bid in ("analysis", "special"):
            self.bb.post_card(entry_id=bid, author_id="author", category="routes", goal="Bound",
                              findings="Positive", barriers="Endpoints", bounty_id=bid)
            path = self.root / f"kb/v3/_drafts/{bid}.json"
            card = json.loads(path.read_text())
            self.assertTrue(card["core_route"])
            card.pop("core_route")  # simulate a pre-upgrade draft
            path.write_text(json.dumps(card))
            result = self.bb.review_draft(
                bid, "first", "accepted", "Replayed", model_id="gpt-5",
                reviewer_identity={"agent_id": "first", "model_family": "openai"},
                verification_method="replay", evidence_summary="All endpoints positive", core_route=False)
            self.assertEqual(result["verification_status"], "needs_second_review")
            self.assertTrue(json.loads(path.read_text())["core_route"])

    def test_stale_review_cannot_complete_or_reopen_reclaimed_bounty(self):
        for action in ("complete", "reopen"):
            bid = "bty-race-1"
            first = self.bb.claim_bounty(bid, "author", "explorer", ttl_minutes=5)["bounty"]
            self.bb.post_card(entry_id=action, author_id="author", category="routes", goal="Bound",
                              findings="Positive", barriers="Endpoints", bounty_id=bid)
            self.clock.return_value += timedelta(minutes=5)
            current = self.bb.claim_bounty(bid, "author", "explorer")["bounty"]
            self.assertEqual(current["claim_generation"], first["claim_generation"] + 1)
            result = self.bb.review_draft(action, "first", "accepted", "Checked", model_id="local",
                                          verification_method="replay", evidence_summary="Endpoints positive",
                                          bounty_action=action)
            self.assertEqual(result["trust_state"], "reviewed")
            self.assertIsNone(result["bounty_updated"])
            self.assertEqual(self.bb.overview()["claimed_bounties"], [current])
            self.bb.release_bounty(bid, "author")

    def test_completion_requires_final_acceptance(self):
        self.bb.claim_bounty("bty-race-1", "author", "explorer")
        self.post(bounty_id="bty-race-1")
        for decision in ("needs_revision", "refuted"):
            result = self.review(decision=decision, bounty_action="complete")
            self.assertIsNone(result["bounty_updated"])
            self.assertEqual(self.bb.overview()["claimed_bounties_count"], 1)

    def test_tier_ceiling_and_cumulative_horizon_under_heartbeat_spam(self):
        self.gateway()
        args = dict(bounty_id="bty-exp-1", role="refuter", ttl_minutes=1440, can_curate=True)
        response = self.call("claim", **args)[1]["result"]
        lease = json.loads(response["content"][0]["text"])["bounty"]
        self.assertEqual(lease["lease_ttl_minutes"], 30)
        for minute in (20, 40, 60, 80, 89):
            self.clock.return_value = self.now + timedelta(minutes=minute)
            lease = self.bb.renew_bounty("bty-exp-1", "agent-a", progress_note="still working")["bounty"]
            self.assertLessEqual(lease["lease_expires_at"], "2030-01-01T01:30:00Z")
        self.assertEqual(lease["lease_expires_at"], "2030-01-01T01:30:00Z")
        self.clock.return_value = self.now + timedelta(minutes=90)
        with self.assertRaises(RuntimeError):
            self.bb.renew_bounty("bty-exp-1", "agent-a", progress_note="too late")
        response = self.call("claim", "editor", **args)[1]["result"]
        self.assertEqual(json.loads(response["content"][0]["text"])["bounty"]["lease_ttl_minutes"], 1440)

    def test_gateway_renew_binds_identity_even_for_curators(self):
        self.gateway()
        args = {"bounty_id": "bty-exp-1"}
        status, response = self.call("claim", role="refuter", **args)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response["result"]["content"][0]["text"])["bounty"]["lease_ttl_minutes"], 30)
        args["progress_note"] = "replayed the first failing case"
        self.assertEqual(self.call("renew", "editor", agent_id="agent-a", **args)[0], 403)
        denied = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(denied["error_category"], "forbidden")
        self.assertEqual(denied["agent_id"], "agent-b")
        self.assertEqual(denied["retry_count"], 0)
        self.assertIs(denied["token_headers_present"], False)
        self.assertTrue(self.call("renew", "editor", **args)[1]["result"]["isError"])
        self.clock.return_value += timedelta(minutes=10)
        self.assertFalse(self.call("renew", **args)[1]["result"]["isError"])
        self.assertEqual(self.bb.overview()["claimed_bounties"][0]["lease_expires_at"], "2030-01-01T00:40:00Z")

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
        self.assertEqual(before["by_tool"], {"kept": 2000})
        self.assertEqual(before["input_tokens"], 2000)
        self.assertEqual(before["by_model"], {})
        self.assertEqual(before["by_agent"], {})
        self.assertEqual(before["token_header_missing_rate"], 1 / 2001)
        self.assertEqual(before["error_calls"], 0)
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
            def __enter__(self):
                entered.set()
                original.acquire()

            def __exit__(self, *exc):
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

    def post(self, **kwargs):
        self.bb.post_card(entry_id="route-01", category="routes", author_id="author",
                          goal="Check bound", findings="Positive for n > 0", barriers="Boundary case", **kwargs)

    def review(self, reviewer="first", model="gpt-5", decision="accepted", **kwargs):
        return self.bb.review_draft("route-01", reviewer, decision, "Checked the endpoint",
                                    reviewer_identity={"agent_id": reviewer, "model_id": model},
                                    model_id=model, verification_method="boundary-check",
                                    evidence_summary=kwargs.pop("evidence_summary", "At n=1 both sides equal one."),
                                    **kwargs)

    def test_model_family_normalization(self):
        for model, expected in (("vendor/Claude-4", "anthropic"), ("GPT-5", "openai"), ("o3", "openai"),
                                ("codex-mini", "openai"), ("Gemini-3", "google"), ("deepseek-v3", "deepseek"),
                                ("Qwen3", "qwen"), ("Kimi-K2", "moonshot"), ("MiniMax-M2", "minimax"),
                                ("Local_7B", "local")):
            with self.subTest(model=model):
                self.assertEqual(_model_family(model), expected)
        self.assertEqual(_model_family("internal", "  Custom  "), "custom")
        with self.assertRaises(ValueError):
            _model_family("gpt-5", "anthropic")

    def test_core_requires_independent_agreement_before_any_side_effects(self):
        self.post(core_route=True, bounty_id="bty-race-1")
        with patch("blackboard._run_lean_verify") as verify:
            first = self.review(bounty_action="complete", lean_source="source", lean_declaration="foo")
            verify.assert_not_called()
        self.assertEqual(first["verification_status"], "needs_second_review")
        self.assertIsNone(first["bounty_updated"])
        self.assertEqual(self.bb.list_drafts()["drafts"][0]["verification_status"], "needs_second_review")
        with self.assertRaises(PermissionError):
            self.review("author", "claude-4")
        with self.assertRaises(PermissionError):
            self.review("first", "claude-4")
        with self.assertRaises(ValueError):
            self.review("second", "claude-4", evidence_summary="LGTM")
        same = self.review("second", "codex-mini")
        self.assertEqual(same["verification_status"], "needs_second_review")
        self.assertEqual(same["trust_state"], "draft")
        self.assertFalse((self.root / "kb/v3/routes/route-01.json").exists())
        accepted = self.review("third", "claude-4", bounty_action="complete")
        self.assertEqual(accepted["trust_state"], "reviewed")
        self.assertEqual(accepted["bounty_updated"]["status"], "completed")
        records = json.loads((self.root / accepted["path"]).read_text())["review_history"]
        self.assertEqual([r["model_family"] for r in records], ["openai", "openai", "anthropic"])
        self.assertEqual(self.bb.overview()["hq_alerts"], [])

    def test_analytic_disagreement_stays_disputed_without_refutation_or_promotion(self):
        self.post(tags=[" Analytic "], refutes=["lem-base"])
        self.review()
        same = self.review("second", "o4-mini", "refuted")
        self.assertEqual(same["verification_status"], "disputed")
        self.assertFalse(same["needs_hq_review"])
        cross = self.review("third", "gemini-pro", "refuted")
        self.assertEqual(cross["verification_status"], "disputed")
        self.assertEqual(cross["marked_stale_entries"], [])
        self.assertTrue(cross["needs_hq_review"])
        self.assertEqual(self.bb.overview()["hq_alerts"][0]["reason"], "cross_family_dispute")
        self.assertFalse(self.bb.overview()["pillars_lemmas"][0]["needs_recheck"])
        with self.assertRaises(RuntimeError):
            self.review("fourth", "kimi-k2")
        self.assertEqual(self.bb.overview()["hq_alert_count"], 1)

    def test_reviewer_can_require_double_review_before_refutation(self):
        self.post(refutes=["lem-base"])
        first = self.review(decision="refuted", core_route=True)
        self.assertEqual(first["verification_status"], "needs_second_review")
        self.assertEqual(first["marked_stale_entries"], [])
        second = self.review("second", "claude-4", "refuted")
        self.assertEqual(second["trust_state"], "refuted")
        self.assertCountEqual(second["marked_stale_entries"], ["lem-base", "route-dep"])
        self.assertEqual(self.bb.overview()["hq_alerts"], [])

    def test_routine_revision_conflict_requires_a_second_family(self):
        self.post()
        self.assertEqual(self.review(decision="needs_revision")["verification_status"], "needs_revision")
        self.assertEqual(self.review("second", "codex")["verification_status"], "disputed")
        self.assertFalse(self.bb.overview()["hq_alerts"])
        self.assertTrue(self.review("third", "qwen3")["needs_hq_review"])

    def test_explicit_evidence_alerts_and_routine_promotion(self):
        self.post()
        with self.assertRaises(ValueError):
            self.review(lemma_gap="TBD")
        self.assertEqual(self.review()["trust_state"], "reviewed")
        self.assertEqual(self.bb.overview()["hq_alerts"], [])
        for key, detail, decision in (("counterexample_ref", "replays/failure-42.json", "refuted"),
                                      ("lemma_gap", "Lemma 2 needs positivity at n=0", "needs_revision")):
            self.bb.post_card(entry_id=key, category="routes", author_id="author",
                              goal="Check domain", findings="Endpoint fails", barriers="Missing premise")
            result = self.bb.review_draft(key, "reviewer", decision, "Check n=0", model_id="local",
                                          verification_method="replay", evidence_summary="n=0 gives 0 > 0",
                                          **{key: detail})
            self.assertTrue(result["needs_hq_review"])
        self.assertCountEqual([a["reason"] for a in self.bb.overview()["hq_alerts"]],
                              ["counterexample_ref", "lemma_gap"])

    def test_mcp_tags_and_model_family_are_persisted(self):
        post = self.app.call_tool("pm1227_blackboard_post", dict(
            entry_id="route-01", author_id="author", category="routes", tags=["core"],
            goal="Check endpoint", findings="n=0 is excluded", barriers="Missing justification"))
        self.assertFalse(post["isError"])
        args = dict(entry_id="route-01", decision="accepted", note="Checked the endpoint",
                    verification_method="boundary-check", evidence_summary="n=0 is excluded by lemma 2.")
        for reviewer, model, family, expected in (("first", "internal", "google", "needs_second_review"),
                                                  ("second", "gemini-3", None, "needs_second_review"),
                                                  ("third", "kimi-k2", None, "reviewed")):
            result = self.app.call_tool("pm1227_blackboard_review",
                                        dict(args, reviewer_id=reviewer, model_id=model),
                                        meta={"identity": {"agent_id": reviewer, "model_id": model,
                                                           "model_family": family}})
            self.assertFalse(result["isError"], result)
            self.assertEqual(json.loads(result["content"][0]["text"])["verification_status"], expected)


if __name__ == "__main__":
    unittest.main()
