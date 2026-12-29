#!/usr/bin/env python3
"""免私发钥匙一键自注册 + 多频道综合大黑板 + 指挥部路线评级与自动降权单测。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BENCH_1227_DIR = ROOT / "contracts" / "bench-1227"
if str(BENCH_1227_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_1227_DIR))

from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App, TOOL_SPECS  # noqa: E402


def _make_kb_repo(base: Path) -> Path:
    for rel in (
        "blackboard",
        "tools",
        "kb/v3/lemmas",
        "kb/v3/routes",
        "kb/v3/barriers",
        "kb/v3/counterexamples",
        "kb/v3/_drafts",
    ):
        (base / rel).mkdir(parents=True, exist_ok=True)
    (base / "blackboard/state.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    (base / "blackboard/bounties.json").write_text(json.dumps({"schema_version": 1, "bounties": []}), encoding="utf-8")
    (base / "tools/registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
    # 放入关联到 route-alpha 的 reviewed 与 verified 正式卡片
    (base / "kb/v3/lemmas/lem-rev.json").write_text(
        json.dumps({"entry_id": "lem-rev", "title": "已复核引理", "trust_state": "reviewed", "route_id": "route-alpha"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (base / "kb/v3/lemmas/lem-ver.json").write_text(
        json.dumps({"entry_id": "lem-ver", "title": "已验真引理", "trust_state": "verified", "tags": ["route-alpha"]}, ensure_ascii=False),
        encoding="utf-8",
    )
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
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(raw) if raw.startswith("{") else {"raw": raw}


class HqRoutesAndSelfRegisterTests(unittest.TestCase):
    def test_multi_channel_board_dedup_votes_auto_downgrade_and_hq_eval(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            bb = BlackboardStore(repo)
            self.assertEqual(len(TOOL_SPECS), 24)

            # 1. 多频道发帖与筛选
            for ch in ("idea", "insight", "question", "handoff"):
                bb.post_board_message(
                    channel=ch,
                    author_id="agent-1",
                    title=f"{ch}-title",
                    content=f"{ch}-body",
                    route_id="route-alpha",
                )
            self.assertEqual(bb.list_board_messages(channel="idea")["count"], 1)
            self.assertEqual(bb.list_board_messages(route_id="route-alpha")["count"], 4)

            # 2. 创建两条路线
            bb.upsert_route(route_id="route-alpha", title="路线 Alpha", summary="主攻路线", actor_id="hq-lead", initial_weight=55)
            bb.upsert_route(route_id="route-beta", title="路线 Beta", summary="存疑路线", actor_id="hq-lead", initial_weight=50)

            # 3. 同一 Agent 连投 5 次 unreasonable 只计 1 票，不触发自动降权
            for i in range(5):
                r = bb.assess_route(
                    route_id="route-beta",
                    agent_id="spammer-1",
                    stance="unreasonable",
                    rationale=f"重复吐槽 {i}",
                )
            self.assertEqual(r["votes"]["unreasonable"], 1)
            self.assertEqual(r["votes"]["total"], 1)
            self.assertIsNone(r["auto_action"])
            self.assertEqual(r["weight"], 50)

            # 4. 第 2、3 名独立 Agent 投 unreasonable（3/3 = 100% ≥ 60%）触发自动降权 -20 → 30 (tier C)
            bb.assess_route(route_id="route-beta", agent_id="critic-2", stance="unreasonable", rationale="误差项爆炸")
            r3 = bb.assess_route(route_id="route-beta", agent_id="critic-3", stance="unreasonable", rationale="奇偶壁垒无解")
            self.assertEqual(r3["auto_action"], "downgraded")
            self.assertEqual(r3["weight"], 30)
            self.assertEqual(r3["tier"], "C")
            self.assertEqual(r3["status"], "downgraded")

            # 5. 第 4、5 名独立 Agent 投 unreasonable（5/5 = 100% ≥ 75%）触发 D / pending_freeze
            bb.assess_route(route_id="route-beta", agent_id="critic-4", stance="unreasonable", rationale="反例确认")
            r5 = bb.assess_route(route_id="route-beta", agent_id="critic-5", stance="unreasonable", rationale="建议冻结")
            self.assertEqual(r5["auto_action"], "pending_freeze")
            self.assertLessEqual(r5["weight"], 20)
            self.assertEqual(r5["tier"], "D")
            self.assertEqual(r5["status"], "pending_freeze")

            # 6. 指挥部全局巡航评估：route-alpha 幂等加权（+8 reviewed +15 verified = +23 → 78 A）
            ev1 = bb.hq_evaluate_routes(hq_id="hq-lead", stale_days=3, note="首次巡航")
            alpha1 = next(x for x in ev1["routes_ranking"] if x["route_id"] == "route-alpha")
            self.assertEqual(alpha1["weight"], 78)
            self.assertEqual(alpha1["tier"], "A")
            # 再次运行不重复加分
            ev2 = bb.hq_evaluate_routes(hq_id="hq-lead", stale_days=3, note="二次巡航")
            alpha2 = next(x for x in ev2["routes_ranking"] if x["route_id"] == "route-alpha")
            self.assertEqual(alpha2["weight"], 78)

            # 7. 停滞衰减测试：人为将 route-beta 的 last_activity_at 回拨 5 天并加一条 active 路线
            bb.upsert_route(route_id="route-stale", title="停滞路线", summary="很久没动", actor_id="hq-lead", initial_weight=40)
            bb.assess_route(route_id="route-stale", agent_id="u1", stance="concern", rationale="缺进展")
            rp = repo / "blackboard/routes_board.json"
            rdoc = json.loads(rp.read_text(encoding="utf-8"))
            for item in rdoc["routes"]:
                if item["route_id"] == "route-stale":
                    item["last_activity_at"] = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rp.write_text(json.dumps(rdoc, ensure_ascii=False), encoding="utf-8")
            ev3 = bb.hq_evaluate_routes(hq_id="hq-lead", stale_days=3, note="检查停滞")
            stale_after = next(x for x in ev3["routes_ranking"] if x["route_id"] == "route-stale")
            self.assertEqual(stale_after["weight"], 30)

            # 8. 指挥部冻结与复活
            fz = bb.hq_set_route_weight(route_id="route-beta", hq_id="hq-lead", status="frozen", reason="共识证伪")
            self.assertEqual(fz["route"]["tier"], "frozen")
            self.assertEqual(fz["route"]["weight"], 0)
            rev = bb.hq_set_route_weight(route_id="route-beta", hq_id="hq-lead", status="active", reason="新思路重启")
            self.assertEqual(rev["route"]["weight"], 50)
            self.assertEqual(rev["route"]["status"], "active")

            # 9. curate_digest 生成的 BLACKBOARD.md 包含路线榜与最新交流流
            bb.curate_digest(editor_id="hq-lead", note="更新总览")
            md = (repo / "BLACKBOARD.md").read_text(encoding="utf-8")
            self.assertIn("路线权重评级榜", md)
            self.assertIn("route-alpha", md)
            self.assertIn("触发自动 pending_freeze", md)
            self.assertEqual(bb.list_board_messages(channel="idea")["messages"][0]["title"], "idea-title")

    def test_self_register_join_md_and_hq_rbac(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_kb_repo(Path(td) / "kb")
            sessions_path = Path(td) / "sessions.json"
            bb = BlackboardStore(repo)
            bb.upsert_route(route_id="route-alpha", title="路线 Alpha", summary="测试", actor_id="hq-lead", initial_weight=50)
            app = Research1227App(kb_v3_root=repo / "kb/v3", blackboard=bb, telemetry_path=Path(td) / "tel.jsonl")

            # 非回环无口令且无静态令牌必须拒绝启动
            with self.assertRaises(ValueError):
                BlackboardGatewayServer(app, host="0.0.0.0", port=0, auth=GatewayAuth(allow_self_register=True, invite_code=None))

            auth = GatewayAuth(
                {"tok-hq": {"agent_id": "hq-lead", "role": "synthesizer", "can_review": True, "can_curate": True}},
                allow_self_register=True,
                invite_code="OPEN-SESAME",
                sessions_file=sessions_path,
            )
            gw = BlackboardGatewayServer(app, host="127.0.0.1", port=0, auth=auth)
            gw.start_background()
            host, port = gw.server_address
            base = f"http://{host}:{port}"
            try:
                # GET /join.md & /monitor
                with urllib.request.urlopen(f"{base}/join.md", timeout=10) as resp:
                    join_md = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("/register", join_md)
                    self.assertNotIn("tok-hq", join_md)

                with urllib.request.urlopen(f"{base}/monitor", timeout=10) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("多路线权重评级", html)

                # 错误口令 403
                st, _ = _http_json(
                    f"{base}/register",
                    method="POST",
                    body={"nickname": "alice", "model_id": "m1", "role": "explorer", "invite_code": "WRONG"},
                )
                self.assertEqual(st, 403)

                # 正确口令自动领临时工牌
                st, reg = _http_json(
                    f"{base}/register",
                    method="POST",
                    body={"nickname": "Alice", "model_id": "gpt-test", "role": "refuter", "invite_code": "OPEN-SESAME"},
                )
                self.assertEqual(st, 200)
                self.assertTrue(reg["agent_id"].startswith("pub-alice-"))
                self.assertFalse(reg["can_curate"])
                self.assertTrue(sessions_path.is_file())

                tok = reg["token"]
                # 可正常发帖与评估路线
                st, post_res = _http_json(
                    f"{base}/mcp",
                    method="POST",
                    headers={"Authorization": f"Bearer {tok}"},
                    body={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "pm1227_board_post",
                            "arguments": {"channel": "idea", "title": "新思路", "content": "尝试对偶估计", "route_id": "route-alpha"},
                        },
                    },
                )
                self.assertEqual(st, 200)
                self.assertFalse(post_res["result"]["isError"])

                st, assess_res = _http_json(
                    f"{base}/mcp",
                    method="POST",
                    headers={"Authorization": f"Bearer {tok}"},
                    body={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "pm1227_route_assess",
                            "arguments": {"route_id": "route-alpha", "stance": "support", "rationale": "逻辑清晰"},
                        },
                    },
                )
                self.assertEqual(st, 200)
                self.assertFalse(assess_res["result"]["isError"])

                # 自注册账号调用任何指挥部/编辑部工具必须 403
                for forbidden_tool, args in (
                    ("pm1227_hq_evaluate", {}),
                    ("pm1227_hq_route_manage", {"action": "set_weight", "route_id": "route-alpha", "weight": 99}),
                    ("pm1227_blackboard_curate", {}),
                ):
                    st, _ = _http_json(
                        f"{base}/mcp",
                        method="POST",
                        headers={"Authorization": f"Bearer {tok}"},
                        body={
                            "jsonrpc": "2.0",
                            "id": 9,
                            "method": "tools/call",
                            "params": {"name": forbidden_tool, "arguments": args},
                        },
                    )
                    self.assertEqual(st, 403, f"Expected 403 for {forbidden_tool}")

                # 指挥部管理员令牌可正常全局评估
                st, hq_res = _http_json(
                    f"{base}/mcp",
                    method="POST",
                    headers={"Authorization": "Bearer tok-hq"},
                    body={
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {"name": "pm1227_hq_evaluate", "arguments": {"note": "巡检"}},
                    },
                )
                self.assertEqual(st, 200)
                self.assertFalse(hq_res["result"]["isError"])
            finally:
                gw.shutdown()


if __name__ == "__main__":
    unittest.main()
