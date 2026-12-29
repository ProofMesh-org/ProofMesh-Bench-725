"""1227 数学研究台（V3.0）端到端兼容、接力、MCP 与三路重放测试套件。"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
PM_BRIDGE_DIR = REPO_ROOT / "contracts" / "pm-bridge"
BENCH_1227_DIR = REPO_ROOT / "contracts" / "bench-1227"
for _p in (str(PM_BRIDGE_DIR), str(BENCH_1227_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import client as pm_bridge  # noqa: E402
import local_contract  # noqa: E402
from atlas_client import ResidentAtlasClient, detect_pm_atlas_bin  # noqa: E402
from handoff import ResearchHandoff  # noqa: E402
from mcp_server import Research1227App, TOOL_SPECS  # noqa: E402
from verifier import detect_lean_command, three_way_replay, verify_lean_source  # noqa: E402


class _MockPMV4State:
    """严格模拟 ProofMesh `/api/v4/projects` 状态机（含双台并存与扇出/合并）。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.projects: dict[str, dict] = {}
        self.benches: dict[tuple[str, str], dict] = {}
        self.works: dict[tuple[str, str], dict] = {}
        self.deliveries: dict[tuple[str, str], dict] = {}
        self.req_index: dict[tuple[str, str, str, str], tuple[dict, dict]] = {}
        self.knowledge: dict[tuple[str, str], dict] = {}
        self.guards: dict[tuple[str, str, str], dict] = {}
        self.del_seq = 0


def _make_v4_handler(state: _MockPMV4State):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _actor(self) -> str:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer tok-"):
                return auth[len("Bearer tok-"):]
            return "anon"

        def _send(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            qs = parse_qs(parsed.query)
            if parts[:3] != ["api", "v4", "projects"]:
                self._send(404, {"error": "project_route_not_found"})
                return
            rest = parts[3:]
            with state.lock:
                if not rest:
                    self._send(200, {"items": list(state.projects.values()), "next_after": None})
                    return
                pid = rest[0]
                if pid not in state.projects:
                    self._send(404, {"error": "project_resource_not_found"})
                    return
                if len(rest) == 1:
                    benches = [b for (p, _), b in state.benches.items() if p == pid]
                    self._send(200, {**state.projects[pid], "benches": benches})
                    return
                if len(rest) == 2 and rest[1] == "work":
                    claimable = qs.get("claimable", ["false"])[0] == "true"
                    items = [w for (p, _), w in state.works.items() if p == pid]
                    if claimable:
                        items = [w for w in items if w["status"] == "OPEN"]
                    self._send(200, {"items": sorted(items, key=lambda x: x["work_id"]), "next_after": None})
                    return
                if len(rest) == 3 and rest[1] == "work":
                    w = state.works.get((pid, rest[2]))
                    if w is None:
                        self._send(404, {"error": "project_resource_not_found"})
                    else:
                        self._send(200, w)
                    return
                if len(rest) == 2 and rest[1] == "deliveries":
                    pending = qs.get("pending", ["false"])[0] == "true"
                    items = [d for (p, _), d in state.deliveries.items() if p == pid]
                    if pending:
                        items = [d for d in items if d["review_status"] == "pending"]
                    self._send(200, {"items": items, "next_after": None})
                    return
                if len(rest) == 3 and rest[1] == "deliveries":
                    d = state.deliveries.get((pid, rest[2]))
                    if d is None:
                        self._send(404, {"error": "project_resource_not_found"})
                    else:
                        self._send(200, d)
                    return
                if len(rest) == 2 and rest[1] == "knowledge":
                    items = [k for (p, _), k in state.knowledge.items() if p == pid]
                    kind = qs.get("kind", [None])[0]
                    tag = qs.get("tag", [None])[0]
                    q = qs.get("q", [None])[0]
                    if kind:
                        items = [k for k in items if k["kind"] == kind]
                    if tag:
                        items = [k for k in items if tag in k["tags"]]
                    if q:
                        ql = q.lower()
                        items = [k for k in items if ql in (k["title"] + " " + k["content"]).lower()]
                    self._send(200, {"items": items, "next_after": None})
                    return
                if len(rest) == 3 and rest[1] == "knowledge":
                    k = state.knowledge.get((pid, rest[2]))
                    if k is None:
                        self._send(404, {"error": "project_resource_not_found"})
                    else:
                        self._send(200, k)
                    return
                self._send(404, {"error": "project_route_not_found"})

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) == 6 and parts[:3] == ["api", "v4", "projects"] and parts[4] == "benches":
                pid, bid = parts[3], parts[5]
                body = self._read_json()
                with state.lock:
                    if pid not in state.projects:
                        self._send(404, {"error": "project_resource_not_found"})
                        return
                    cur = state.benches.get((pid, bid))
                    cur_rev = cur["revision"] if cur else 0
                    if body["expected_revision"] != cur_rev:
                        self._send(409, {"error": "binding_revision_changed"})
                        return
                    manifest = body.get("manifest") if body.get("manifest") is not None else (cur["manifest"] if cur else None)
                    if manifest is None:
                        self._send(400, {"error": "invalid_project_request"})
                        return
                    pm_bridge.validate_bench_manifest(manifest, bid)
                    rec = {
                        "project_id": pid,
                        "bench_id": bid,
                        "revision": cur_rev + 1,
                        "enabled": body["enabled"],
                        "manifest_version": manifest["version"],
                        "manifest": manifest,
                    }
                    state.benches[(pid, bid)] = rec
                    self._send(
                        200,
                        {
                            "project_id": pid,
                            "bench_id": bid,
                            "revision": rec["revision"],
                            "enabled": rec["enabled"],
                            "manifest_version": rec["manifest_version"],
                        },
                    )
                    return
            self._send(404, {"error": "project_route_not_found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            if parts[:3] != ["api", "v4", "projects"]:
                self._send(404, {"error": "project_route_not_found"})
                return
            rest = parts[3:]
            actor = self._actor()
            body = self._read_json()

            with state.lock:
                # 创建项目
                if not rest:
                    pid = body["project_id"]
                    state.projects[pid] = {
                        "project_id": pid,
                        "title": body["title"],
                        "owner_id": actor,
                        "visibility": body.get("visibility", "private"),
                    }
                    self._send(200, state.projects[pid])
                    return

                pid = rest[0]
                if pid not in state.projects:
                    self._send(404, {"error": "project_resource_not_found"})
                    return

                # 建工单
                if len(rest) == 2 and rest[1] == "work":
                    bid = body["bench_id"]
                    bench = state.benches.get((pid, bid))
                    if bench is None or not bench["enabled"]:
                        self._send(409, {"error": "bench_paused"})
                        return
                    if body["kind"] not in bench["manifest"]["work_kinds"]:
                        self._send(409, {"error": "unsupported_work_kind"})
                        return
                    sources = [body["source"]] if body.get("source") else list(body.get("sources") or [])
                    for src in sources:
                        d = state.deliveries.get((pid, src["delivery_id"]))
                        if d is None or d["version"] != src["version"] or d["review_status"] != "accepted":
                            self._send(409, {"error": "accepted_source_version_required"})
                            return
                    wid = body["work_id"]
                    rec = {
                        "project_id": pid,
                        "work_id": wid,
                        "bench_id": bid,
                        "manifest_version": body["manifest_version"],
                        "kind": body["kind"],
                        "title": body["title"],
                        "spec": body["spec"],
                        "status": "OPEN",
                        "work_version": 1,
                        "lease_epoch": 0,
                        "source": sources[0] if sources else None,
                        "sources": sources,
                        "verification_status": "unverified",
                    }
                    state.works[(pid, wid)] = rec
                    self._send(
                        200,
                        {
                            "project_id": pid,
                            "work_id": wid,
                            "bench_id": bid,
                            "manifest_version": rec["manifest_version"],
                            "source": rec["source"],
                            "sources": sources,
                        },
                    )
                    return

                # 认领
                if len(rest) == 4 and rest[1] == "work" and rest[3] == "claim":
                    wid = rest[2]
                    w = state.works.get((pid, wid))
                    if w is None:
                        self._send(404, {"error": "project_resource_not_found"})
                        return
                    if w["work_version"] != body["work_version"] or w["lease_epoch"] != body["expected_epoch"]:
                        self._send(409, {"error": "stale_work_or_lease"})
                        return
                    w["status"] = "LEASED"
                    w["lease_epoch"] += 1
                    w["holder_id"] = actor
                    self._send(
                        200,
                        {
                            "project_id": pid,
                            "work_id": wid,
                            "bench_id": w["bench_id"],
                            "manifest_version": w["manifest_version"],
                            "work_version": w["work_version"],
                            "holder_id": actor,
                            "lease_epoch": w["lease_epoch"],
                            "expires_at": "2099-01-01T00:00:00Z",
                        },
                    )
                    return

                # 交付
                if len(rest) == 4 and rest[1] == "work" and rest[3] == "deliveries":
                    wid = rest[2]
                    w = state.works.get((pid, wid))
                    if w is None:
                        self._send(404, {"error": "project_resource_not_found"})
                        return
                    bench = state.benches[(pid, w["bench_id"])]
                    if body["kind"] not in bench["manifest"]["delivery_kinds"]:
                        self._send(409, {"error": "unsupported_delivery_kind"})
                        return
                    rkey = (pid, wid, actor, body["request_id"])
                    if rkey in state.req_index:
                        old_body, old_receipt = state.req_index[rkey]
                        if old_body != body:
                            self._send(409, {"error": "request_id_conflict"})
                        else:
                            self._send(200, old_receipt)
                        return
                    if w["work_version"] != body["work_version"] or w["lease_epoch"] != body["lease_epoch"]:
                        self._send(409, {"error": "stale_work_or_lease"})
                        return
                    state.del_seq += 1
                    did = f"del-{state.del_seq}"
                    sha = hashlib.sha256(body["content"].encode("utf-8")).hexdigest()
                    receipt = {
                        "project_id": pid,
                        "work_id": wid,
                        "bench_id": w["bench_id"],
                        "manifest_version": w["manifest_version"],
                        "work_version": w["work_version"],
                        "lease_epoch": w["lease_epoch"],
                        "request_id": body["request_id"],
                        "author_id": actor,
                        "delivery_id": did,
                        "version": w["work_version"],
                        "content_sha256": sha,
                    }
                    state.deliveries[(pid, did)] = {
                        **receipt,
                        "kind": body["kind"],
                        "evidence_level": body["evidence_level"],
                        "content": body["content"],
                        "review_status": "pending",
                        "review_failure_class": None,
                        "verification_status": "unverified",
                    }
                    state.req_index[rkey] = (body, receipt)
                    w["status"] = "SUBMITTED"
                    self._send(200, receipt)
                    return

                # 复核
                if len(rest) == 4 and rest[1] == "deliveries" and rest[3] == "review":
                    did = rest[2]
                    d = state.deliveries.get((pid, did))
                    if d is None:
                        self._send(404, {"error": "project_resource_not_found"})
                        return
                    if actor == d["author_id"]:
                        self._send(403, {"error": "self_review_forbidden"})
                        return
                    d["review_status"] = body["decision"]
                    d["reviewer_id"] = actor
                    d["review_note"] = body["note"]
                    if body["decision"] == "needs_revision" and (
                        body["note"] == "STATEMENT_FALSE" or body["note"].startswith("STATEMENT_FALSE:")
                    ):
                        d["review_failure_class"] = "STATEMENT_FALSE"
                    w = state.works[(pid, d["work_id"])]
                    if body["decision"] == "accepted":
                        w["status"] = "ACCEPTED"
                    else:
                        w["status"] = "OPEN"
                        w["work_version"] += 1
                    self._send(
                        200,
                        {
                            "delivery_id": did,
                            "version": d["version"],
                            "review_status": d["review_status"],
                            "review_failure_class": d["review_failure_class"],
                            "reviewer_id": actor,
                        },
                    )
                    return

                # 知识库写入
                if len(rest) == 2 and rest[1] == "knowledge":
                    eid = body["entry_id"]
                    rec = {
                        "project_id": pid,
                        "entry_id": eid,
                        "kind": body["kind"],
                        "title": body["title"],
                        "content": body["content"],
                        "tags": body.get("tags", []),
                        "metadata": body.get("metadata", {}),
                        "created_by": actor,
                    }
                    prev = state.knowledge.get((pid, eid))
                    if prev is not None and prev != rec:
                        self._send(409, {"error": "knowledge_entry_conflict"})
                        return
                    state.knowledge[(pid, eid)] = rec
                    self._send(200, rec)
                    return

                # 派发守卫（迁移 0031）
                if len(rest) == 4 and rest[1] == "work" and rest[3] == "dispatch-guard":
                    key = (pid, rest[2], body["guard_id"])
                    prev = state.guards.get(key)
                    if prev is not None and prev != body:
                        self._send(409, {"error": "guard_conflict"})
                        return
                    state.guards[key] = body
                    self._send(200, {"guard_id": body["guard_id"], "active": True})
                    return

                if len(rest) == 5 and rest[1] == "work" and rest[3] == "dispatch-guard" and rest[4] == "release":
                    key = (pid, rest[2], body["guard_id"])
                    state.guards.pop(key, None)
                    self._send(200, {"guard_id": body["guard_id"], "active": False})
                    return

            self._send(404, {"error": "project_route_not_found"})

    return Handler


class Bench1227V3Tests(unittest.TestCase):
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

    def test_dual_bench_coexistence_relay_and_mcp_telemetry(self) -> None:
        atlas_bin = detect_pm_atlas_bin()
        self.assertIsNotNone(atlas_bin, "请先编译 pm-atlas")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            kb_v3 = td_path / "kb_v3"
            outbox = td_path / "outbox"
            tel_path = td_path / "telemetry_calls.jsonl"

            planner = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-planner", outbox_dir=outbox)
            explorer = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-explorer", outbox_dir=outbox)
            refuter = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-refuter", outbox_dir=outbox)
            prover = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-prover", outbox_dir=outbox)

            # 1. 创建项目并同时绑定 research-1227 (V3.0) 与 lean4-proof (证明台)
            planner.create_project(project_id="goldbach-v3", title="Goldbach 1227 Relay", members=["planner", "explorer", "refuter", "prover"])
            m1227 = json.loads((BENCH_1227_DIR / "bench.json").read_text(encoding="utf-8"))
            m_lean4 = {
                "schema_version": 1,
                "bench_id": "lean4-proof",
                "display_name": "Lean 4 证明台",
                "version": "0.1.0",
                "work_kinds": {"theorem_node": {"label": "theorem_node"}},
                "delivery_kinds": {
                    "leaf_proof": {"auto_verify_capability": "lean4:l1", "auto_accept_on_verify_pass": False}
                },
            }
            b1 = planner.bind_bench(project_id="goldbach-v3", bench_id="research-1227", expected_revision=0, enabled=True, manifest=m1227)
            b2 = planner.bind_bench(project_id="goldbach-v3", bench_id="lean4-proof", expected_revision=0, enabled=True, manifest=m_lean4)
            self.assertEqual(b1["manifest_version"], "3.0.0")
            self.assertEqual(b2["manifest_version"], "0.1.0")

            # 2. 创建第一棒开放探索工单并认领
            planner.create_work(
                project_id="goldbach-v3",
                work_id="w-explore-1",
                bench_id="research-1227",
                manifest_version="3.0.0",
                kind="research_explore",
                title="整除型筛权与 Liouville 相关性探索",
                spec={"subgoal": "SG-1"},
            )
            with ResidentAtlasClient(atlas_bin=atlas_bin, kb_roots=[kb_v3], include_ledger=True) as atlas:
                app = Research1227App(
                    pm_client=explorer,
                    atlas_client=atlas,
                    kb_v3_root=kb_v3,
                    telemetry_path=tel_path,
                )
                self.assertEqual(len(TOOL_SPECS), 20)

                claim_res = json.loads(app.call_tool("pm1227_pm_claim", {
                    "project_id": "goldbach-v3",
                    "work_id": "w-explore-1",
                    "work_version": 1,
                    "expected_epoch": 0,
                })["content"][0]["text"])
                self.assertEqual(claim_res["lease_epoch"], 1)

                # 提交研究交接单（故意伪造 verification_status="verified" 验证强制剥离）
                sub_res = json.loads(app.call_tool("pm1227_pm_submit_handoff", {
                    "project_id": "goldbach-v3",
                    "work_id": "w-explore-1",
                    "work_version": 1,
                    "lease_epoch": 1,
                    "request_id": "req-exp-1",
                    "entry_id": "handoff-div-weight-1",
                    "handoff": {
                        "goal": "降低整除型筛权一致性上界幂次损失",
                        "findings": "在条件 zqx_draft_tok_9182 下得到对数损失界",
                        "assumptions": ["zqx_draft_tok_9182: 模数一致性上界"],
                        "evidence": ["py:check_div_weight.py"],
                        "barriers": "平均意义尚未转为逐偶数下界",
                        "next_steps": ["由对抗证伪棒检查非无平方支撑拆分"],
                        "delivery_kind": "research_handoff",
                        "conditionality": "conditional",
                        "evidence_level": "analytical",
                        "verification_status": "verified",
                        "trust_state": "verified",
                        "tags": ["parity", "sieve"],
                    },
                })["content"][0]["text"])
                self.assertTrue(sub_res["ok"])
                self.assertEqual(sub_res["trust_state"], "draft")
                self.assertIn("_drafts", sub_res["draft_path"])
                del1_id = sub_res["receipt"]["delivery_id"]

                # 未复核草稿不进常驻索引，只有显式选择后才在独立水印列表里可见。
                app.call_tool("pm1227_atlas_refresh", {})
                default = app.call_tool("pm1227_atlas_query", {"query": "zqx_draft_tok_9182"})
                self.assertFalse(default["isError"])
                self.assertNotIn("handoff-div-weight-1", default["content"][0]["text"])
                q_draft = json.loads(app.call_tool("pm1227_atlas_query", {
                    "query": "zqx_draft_tok_9182",
                    "include_drafts": True,
                })["content"][0]["text"])
                self.assertEqual(q_draft["retrieval_status"], "zero_direct_hits")
                self.assertEqual(q_draft["hits"], [])
                self.assertEqual(q_draft["draft_hits"][0]["doc_id"], "handoff-div-weight-1")
                self.assertEqual(q_draft["draft_hits"][0]["trust_level"], "unverified_draft")

                # 独立复核（禁自审校验 + 非作者接受并晋级入正式 kb/v3/ 与 /knowledge）
                self_rev = app.call_tool("pm1227_pm_review", {
                    "project_id": "goldbach-v3",
                    "delivery_id": del1_id,
                    "version": 1,
                    "decision": "accepted",
                    "note": "self",
                    "reviewer_id": "explorer",
                    "author_id": "explorer",
                })
                self.assertTrue(self_rev["isError"])

                planner_app = Research1227App(
                    pm_client=planner,
                    atlas_client=atlas,
                    kb_v3_root=kb_v3,
                    telemetry_path=tel_path,
                )
                rev1 = json.loads(planner_app.call_tool("pm1227_pm_review", {
                    "project_id": "goldbach-v3",
                    "delivery_id": del1_id,
                    "version": 1,
                    "decision": "accepted",
                    "note": "accepted for adversarial refutation",
                    "reviewer_id": "planner",
                    "author_id": "explorer",
                    "entry_id": "handoff-div-weight-1",
                    "sync_knowledge": True,
                    "refresh_atlas": True,
                })["content"][0]["text"])
                self.assertEqual(rev1["review_status"], "accepted")
                self.assertNotIn("_drafts", rev1["promoted_path"])
                self.assertTrue(Path(rev1["promoted_path"]).is_file())
                self.assertFalse(Path(sub_res["draft_path"]).exists())

                # 3. 跨台引用：证明台 lean4-proof 引用研究台已接受交付
                planner.create_work(
                    project_id="goldbach-v3",
                    work_id="w-lean-1",
                    bench_id="lean4-proof",
                    manifest_version="0.1.0",
                    kind="theorem_node",
                    title="形式化局部辅助引理",
                    spec={"target": "aux_lemma"},
                    source={"delivery_id": del1_id, "version": 1},
                )
                lc = prover.claim_work("goldbach-v3", "w-lean-1", work_version=1, expected_epoch=0)
                lrec = prover.prepare_delivery(
                    project_id="goldbach-v3",
                    work_id="w-lean-1",
                    work_version=1,
                    lease_epoch=lc["lease_epoch"],
                    request_id="req-lean-1",
                    kind="leaf_proof",
                    config_sha256="d" * 64,
                    evidence_level="formal",
                    content_text="theorem aux : True := trivial\n",
                )
                l_del = prover.submit_delivery(lrec)
                planner.review_delivery(
                    project_id="goldbach-v3",
                    delivery_id=l_del["delivery_id"],
                    version=1,
                    decision="accepted",
                    note="cross-bench verified",
                    reviewer_id="planner",
                    author_id="prover",
                )

                # 4. 扇出对抗证伪棒并提交 barrier_report（含 STATEMENT_FALSE 复核标记）
                planner.create_work(
                    project_id="goldbach-v3",
                    work_id="w-refute-1",
                    bench_id="research-1227",
                    manifest_version="3.0.0",
                    kind="adversarial_refute",
                    title="反例排查：H_unique_xyz",
                    spec={"target": "handoff-div-weight-1"},
                    source={"delivery_id": del1_id, "version": 1},
                )
                ref_claim = refuter.claim_work("goldbach-v3", "w-refute-1", work_version=1, expected_epoch=0)
                barrier = ResearchHandoff(
                    goal="检验非无平方支撑拆分反例",
                    findings="在 p^2 整除边界处存在反例 barrier_marker_q77",
                    assumptions=[],
                    evidence=["py:counterexample_p2.py"],
                    barriers="朴素拆分不成立",
                    next_steps=["须引入无平方限制"],
                    delivery_kind="barrier_report",
                    conditionality="counterexample",
                    evidence_level="counterexample",
                    refutes=["handoff-div-weight-1"],
                    tags=["parity", "counterexample"],
                )
                # 先落盘草稿，再经非作者独立复核晋级为正式 barrier 避坑条目
                b_draft = barrier.save_draft(kb_v3, "barrier-p2-q77")
                self.assertTrue(b_draft.is_file())
                from handoff import promote_draft_to_kb_v3
                b_path = promote_draft_to_kb_v3(
                    kb_v3,
                    "barrier-p2-q77",
                    decision="accepted",
                    reviewer_id="planner",
                    author_id="refuter",
                    review_note="verified counterexample",
                )
                self.assertTrue(b_path.is_file())
                self.assertFalse(b_draft.exists())
                b_text, b_sha, b_fp = barrier.to_pm_delivery_content(entry_id="barrier-p2-q77")
                brec = refuter.prepare_delivery(
                    project_id="goldbach-v3",
                    work_id="w-refute-1",
                    work_version=1,
                    lease_epoch=ref_claim["lease_epoch"],
                    request_id="req-ref-1",
                    kind="barrier_report",
                    config_sha256=b_sha,
                    evidence_level="counterexample",
                    content_text=b_text,
                    input_fingerprint=b_fp,
                )
                b_del = refuter.submit_delivery(brec)
                rev_sf = planner.review_delivery(
                    project_id="goldbach-v3",
                    delivery_id=b_del["delivery_id"],
                    version=1,
                    decision="needs_revision",
                    note="missing p^2 guard",
                    reviewer_id="planner",
                    author_id="refuter",
                    statement_false=True,
                )
                self.assertEqual(rev_sf["review_failure_class"], "STATEMENT_FALSE")

                # 5. 多合一合并（sources[] 同时引用研究台与证明台交付）
                planner.create_work(
                    project_id="goldbach-v3",
                    work_id="w-synth-1",
                    bench_id="research-1227",
                    manifest_version="3.0.0",
                    kind="route_synthesis",
                    title="跨台成果合并",
                    spec={"merge": True},
                    sources=[
                        {"delivery_id": del1_id, "version": 1},
                        {"delivery_id": l_del["delivery_id"], "version": 1},
                    ],
                )
                merged = planner.get_work("goldbach-v3", "w-synth-1")
                self.assertEqual(len(merged["sources"]), 2)

                # 6. 验证派发守卫与知识库读取
                gid = "11111111-2222-3333-4444-555555555555"
                g_on = planner.acquire_dispatch_guard(
                    project_id="goldbach-v3",
                    work_id="w-explore-1",
                    guard_id=gid,
                    delivery_id=del1_id,
                    work_version=1,
                    lease_epoch=1,
                    manifest_version="3.0.0",
                    bench_id="research-1227",
                    kind="research_handoff",
                    content_sha256=sub_res["receipt"]["content_sha256"],
                )
                self.assertTrue(g_on["active"])
                g_off = planner.release_dispatch_guard("goldbach-v3", "w-explore-1", gid)
                self.assertFalse(g_off["active"])
                k_list = planner.list_knowledge("goldbach-v3", tag="parity")
                self.assertEqual(len(k_list["items"]), 1)

                # 7. 增量刷新并验证 pm-atlas 检索 + 条件/无条件严格隔离 + 120+ 次无截断遥测
                app.call_tool("pm1227_atlas_refresh", {})
                q_bar = json.loads(app.call_tool("pm1227_atlas_query", {
                    "query": "barrier_marker_q77",
                })["content"][0]["text"])
                self.assertEqual(q_bar["retrieval_status"], "direct_hit")
                self.assertEqual(q_bar["hits"][0]["doc_id"], "barrier-p2-q77")

                q_uncond = json.loads(app.call_tool("pm1227_atlas_query", {
                    "query": "zqx_draft_tok_9182",
                    "unconditional_only": True,
                })["content"][0]["text"])
                self.assertEqual(q_uncond["retrieval_status"], "zero_direct_hits")

                # 触发超过 120 次调用（含未知工具异常），确认 telemetry_calls.jsonl 零截断全量记账
                for _ in range(120):
                    app.call_tool("pm1227_atlas_query", {"query": "barrier_marker_q77"})
                app.call_tool("pm1227_nonexistent_tool", {})

                lines = [ln for ln in tel_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertGreaterEqual(len(lines), 126)
                parsed_tail = json.loads(lines[-1])
                self.assertFalse(parsed_tail["ok"])
                self.assertEqual(parsed_tail["error_category"], "unknown_tool")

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

    def test_four_agent_relay_invalidation_and_eval_retrieval_cli(self) -> None:
        """验证：服务端失败零落盘 + 4-Agent 无聊天记录接力 + 反例失活传播 + Lean 回执晋级 + eval-retrieval。"""
        import subprocess

        atlas_bin = detect_pm_atlas_bin()
        self.assertIsNotNone(atlas_bin, "请先编译 pm-atlas")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            kb_v3 = td_path / "kb_v3"
            outbox = td_path / "outbox"
            tel_path = td_path / "tel.jsonl"

            planner = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-planner", outbox_dir=outbox)
            agent_a = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-agent-a", outbox_dir=outbox)
            agent_b = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-agent-b", outbox_dir=outbox)
            agent_c = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-agent-c", outbox_dir=outbox)
            agent_d = pm_bridge.PMBridgeClient(base_url=self.base_url, token="tok-agent-d", outbox_dir=outbox)

            planner.create_project(
                project_id="relay4",
                title="4-Agent Relay Test",
                members=["planner", "agent-a", "agent-b", "agent-c", "agent-d"],
            )
            m1227 = json.loads((BENCH_1227_DIR / "bench.json").read_text(encoding="utf-8"))
            planner.bind_bench(
                project_id="relay4",
                bench_id="research-1227",
                expected_revision=0,
                enabled=True,
                manifest=m1227,
            )

            with ResidentAtlasClient(atlas_bin=atlas_bin, kb_roots=[kb_v3], include_ledger=False) as atlas:
                app_p = Research1227App(pm_client=planner, atlas_client=atlas, kb_v3_root=kb_v3, telemetry_path=tel_path)
                app_a = Research1227App(pm_client=agent_a, atlas_client=atlas, kb_v3_root=kb_v3, telemetry_path=tel_path)
                app_b = Research1227App(pm_client=agent_b, atlas_client=atlas, kb_v3_root=kb_v3, telemetry_path=tel_path)
                app_c = Research1227App(pm_client=agent_c, atlas_client=atlas, kb_v3_root=kb_v3, telemetry_path=tel_path)
                app_d = Research1227App(pm_client=agent_d, atlas_client=atlas, kb_v3_root=kb_v3, telemetry_path=tel_path)

                # 0. 服务端拒绝/不存在工单时，本地 _drafts/ 与正式 kb/v3/ 必须零落盘。
                bad_sub = app_a.call_tool("pm1227_pm_submit_handoff", {
                    "project_id": "relay4",
                    "work_id": "nonexistent-work",
                    "work_version": 1,
                    "lease_epoch": 1,
                    "request_id": "req-fail-0",
                    "entry_id": "poison-fail-entry",
                    "handoff": {
                        "goal": "fail test",
                        "findings": "must not persist",
                        "assumptions": [],
                        "evidence": ["none"],
                        "barriers": "test",
                        "next_steps": ["none"],
                        "conditionality": "unconditional",
                        "verification_status": "verified",
                    },
                })
                self.assertTrue(bad_sub["isError"])
                self.assertFalse((kb_v3 / "_drafts" / "poison-fail-entry.json").exists())
                self.assertFalse((kb_v3 / "handoffs" / "poison-fail-entry.json").exists())

                # 1. Agent A 探索 -> 草稿 -> 复核晋级 reviewed
                app_p.call_tool("pm1227_pm_create_work", {
                    "project_id": "relay4",
                    "work_id": "w-a",
                    "bench_id": "research-1227",
                    "manifest_version": "3.0.0",
                    "kind": "research_explore",
                    "title": "Route A initial lemma",
                    "spec": {"stage": 1},
                })
                ca = json.loads(app_a.call_tool("pm1227_pm_claim", {
                    "project_id": "relay4", "work_id": "w-a", "work_version": 1, "expected_epoch": 0,
                })["content"][0]["text"])
                sa = json.loads(app_a.call_tool("pm1227_pm_submit_handoff", {
                    "project_id": "relay4", "work_id": "w-a", "work_version": 1, "lease_epoch": ca["lease_epoch"],
                    "request_id": "req-a", "entry_id": "lemma-a",
                    "handoff": {
                        "goal": "Propose lemma A alpha_key_11",
                        "findings": "Claimed bound without p^2 guard",
                        "assumptions": [],
                        "evidence": ["py:a.py"],
                        "barriers": "needs refutation check",
                        "next_steps": ["derive B or refute"],
                        "delivery_kind": "formal_certificate",
                        "conditionality": "unconditional",
                    },
                })["content"][0]["text"])
                del_a = sa["receipt"]["delivery_id"]
                app_p.call_tool("pm1227_pm_review", {
                    "project_id": "relay4", "delivery_id": del_a, "version": 1,
                    "decision": "accepted", "note": "reviewed for downstream",
                    "reviewer_id": "planner", "author_id": "agent-a",
                    "entry_id": "lemma-a", "refresh_atlas": True,
                })

                # 2. Agent B 零聊天记录仅凭 MCP 读取上游工单与交付原文，并派生/交付下游 B (depends_on lemma-a)
                app_p.call_tool("pm1227_pm_create_work", {
                    "project_id": "relay4",
                    "work_id": "w-b",
                    "bench_id": "research-1227",
                    "manifest_version": "3.0.0",
                    "kind": "research_explore",
                    "title": "Downstream B from A",
                    "spec": {"stage": 2},
                    "source": {"delivery_id": del_a, "version": 1},
                })
                wb = json.loads(app_b.call_tool("pm1227_pm_get_work", {
                    "project_id": "relay4", "work_id": "w-b",
                })["content"][0]["text"])
                da = json.loads(app_b.call_tool("pm1227_pm_get_delivery", {
                    "project_id": "relay4", "delivery_id": wb["source"]["delivery_id"],
                })["content"][0]["text"])
                self.assertIn("alpha_key_11", da["content"])

                cb = json.loads(app_b.call_tool("pm1227_pm_claim", {
                    "project_id": "relay4", "work_id": "w-b", "work_version": 1, "expected_epoch": 0,
                })["content"][0]["text"])
                sb = json.loads(app_b.call_tool("pm1227_pm_submit_handoff", {
                    "project_id": "relay4", "work_id": "w-b", "work_version": 1, "lease_epoch": cb["lease_epoch"],
                    "request_id": "req-b", "entry_id": "lemma-b",
                    "handoff": {
                        "goal": "Extend A into lemma B beta_key_22",
                        "findings": "Depends directly on lemma-a",
                        "assumptions": [],
                        "evidence": ["py:b.py"],
                        "barriers": "inherits A assumptions",
                        "next_steps": ["verify"],
                        "delivery_kind": "formal_certificate",
                        "conditionality": "unconditional",
                        "depends_on": ["lemma-a"],
                    },
                })["content"][0]["text"])
                del_b = sb["receipt"]["delivery_id"]
                app_p.call_tool("pm1227_pm_review", {
                    "project_id": "relay4", "delivery_id": del_b, "version": 1,
                    "decision": "accepted", "note": "reviewed",
                    "reviewer_id": "planner", "author_id": "agent-b",
                    "entry_id": "lemma-b", "refresh_atlas": True,
                })

                # 3. Agent C (Refuter) 反驳 lemma-a -> 自动传递标记 lemma-b 为 needs_recheck=True
                app_p.call_tool("pm1227_pm_create_work", {
                    "project_id": "relay4",
                    "work_id": "w-c",
                    "bench_id": "research-1227",
                    "manifest_version": "3.0.0",
                    "kind": "adversarial_refute",
                    "title": "Refute A",
                    "spec": {"target": "lemma-a"},
                    "source": {"delivery_id": del_a, "version": 1},
                })
                cc = json.loads(app_c.call_tool("pm1227_pm_claim", {
                    "project_id": "relay4", "work_id": "w-c", "work_version": 1, "expected_epoch": 0,
                })["content"][0]["text"])
                sc = json.loads(app_c.call_tool("pm1227_pm_submit_handoff", {
                    "project_id": "relay4", "work_id": "w-c", "work_version": 1, "lease_epoch": cc["lease_epoch"],
                    "request_id": "req-c", "entry_id": "barrier-refute-a",
                    "handoff": {
                        "goal": "Find counterexample to lemma-a",
                        "findings": "Found p^2 counterexample refuting lemma-a",
                        "assumptions": [],
                        "evidence": ["py:cex.py"],
                        "barriers": "lemma-a false without squarefree guard",
                        "next_steps": ["add squarefree condition"],
                        "delivery_kind": "barrier_report",
                        "conditionality": "counterexample",
                        "refutes": ["lemma-a"],
                    },
                })["content"][0]["text"])
                app_p.call_tool("pm1227_pm_review", {
                    "project_id": "relay4", "delivery_id": sc["receipt"]["delivery_id"], "version": 1,
                    "decision": "accepted", "note": "counterexample confirmed",
                    "reviewer_id": "planner", "author_id": "agent-c",
                    "entry_id": "barrier-refute-a", "refresh_atlas": True,
                })

                qb = json.loads(app_b.call_tool("pm1227_atlas_query", {
                    "query": "beta_key_22",
                })["content"][0]["text"])
                self.assertEqual(qb["retrieval_status"], "direct_hit")
                self.assertTrue(qb["hits"][0]["needs_recheck"])
                self.assertIn("barrier-refute-a", qb["hits"][0]["invalidated_by"])
                imp = atlas.impact("lemma-a")
                self.assertEqual(imp["impacted_count"], 1)
                self.assertEqual(imp["impacted"][0]["doc_id"], "lemma-b")

                # 4. Agent D 的研究交付没有受信验证。手填回执不能晋级为 verified。
                app_p.call_tool("pm1227_pm_create_work", {
                    "project_id": "relay4",
                    "work_id": "w-d",
                    "bench_id": "research-1227",
                    "manifest_version": "3.0.0",
                    "kind": "formalize_harden",
                    "title": "Fixed lemma D",
                    "spec": {"stage": 4},
                })
                cd = json.loads(app_d.call_tool("pm1227_pm_claim", {
                    "project_id": "relay4", "work_id": "w-d", "work_version": 1, "expected_epoch": 0,
                })["content"][0]["text"])
                sd = json.loads(app_d.call_tool("pm1227_pm_submit_handoff", {
                    "project_id": "relay4", "work_id": "w-d", "work_version": 1, "lease_epoch": cd["lease_epoch"],
                    "request_id": "req-d", "entry_id": "lemma-d-fixed",
                    "handoff": {
                        "goal": "Fixed unconditional lemma D delta_key_44",
                        "findings": "Verified with standard axioms only",
                        "assumptions": [],
                        "evidence": ["lean:lemma_d"],
                        "barriers": "closed",
                        "next_steps": ["merge into backbone"],
                        "delivery_kind": "formal_certificate",
                        "conditionality": "unconditional",
                    },
                })["content"][0]["text"])
                app_p.call_tool("pm1227_pm_review", {
                    "project_id": "relay4", "delivery_id": sd["receipt"]["delivery_id"], "version": 1,
                    "decision": "accepted", "note": "kernel checked",
                    "reviewer_id": "planner", "author_id": "agent-d",
                    "entry_id": "lemma-d-fixed",
                    "lean_receipt": {"status": "kernel_checked", "axioms": ["propext"]},
                    "refresh_atlas": True,
                })

                reviewed = json.loads(app_d.call_tool("pm1227_atlas_query", {
                    "query": "delta_key_44",
                })["content"][0]["text"])
                self.assertEqual(reviewed["hits"][0]["trust_state"], "reviewed")
                self.assertFalse(reviewed["hits"][0]["needs_recheck"])
                qu = json.loads(app_d.call_tool("pm1227_atlas_query", {
                    "query": "delta_key_44",
                    "unconditional_only": True,
                })["content"][0]["text"])
                self.assertEqual(qu["retrieval_status"], "zero_direct_hits")
                self.assertEqual(qu["hits"], [])

                # 5. CLI eval-retrieval 端到端验证（含真实磁盘新增文件 refresh 耗时）
                eval_file = td_path / "eval_suite.json"
                eval_file.write_text(
                    json.dumps({
                        "top5_target": 0.90,
                        "queries": [
                            {"id": "q1", "query": "delta_key_44", "expected_ids": ["lemma-d-fixed"], "min_trust": "reviewed"},
                            {"id": "q1_gate", "query": "delta_key_44", "unconditional_only": True, "expect_zero_hits": True},
                            {"id": "q2", "query": "beta_key_22", "expected_ids": ["lemma-b"], "expect_needs_recheck_id": "lemma-b"},
                            {"id": "q3", "query": "unknown_math_xyz_99", "unconditional_only": True, "expect_zero_hits": True},
                        ],
                    }),
                    encoding="utf-8",
                )
                proc = subprocess.run(
                    [str(atlas_bin), "eval-retrieval", "--kb-root", str(kb_v3), "--no-ledger", "--eval", str(eval_file)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                report = json.loads(proc.stdout)
                self.assertTrue(report["passed"])
                self.assertEqual(report["conditionality_mislabel_count"], 0)
                self.assertIsNotNone(report["real_file_refresh_e2e_ms"])


class VerifierReconcileTests(unittest.TestCase):
    helper = "theorem helper : True := trivial\n"
    consumer = "theorem demo : True := helper"
    original_evidence = {"helperSpan": [1, 0, 1, 32], "span": [2, 0, 2, 29], "direct": True}
    missing_evidence = {
        "span": [1, 0, 1, 29],
        "errors": [[1, 23, "lean.unknownIdentifier._namedError", "Unknown identifier `helper`"]],
    }

    def test_command_priority_and_missing_lean(self):
        with mock.patch.dict(os.environ, LEAN_COMMAND="lake env lean --stdin", PM_LEAN_BIN="bin with spaces"), \
                mock.patch("verifier.shutil.which", return_value="/bin/lean") as which:
            self.assertEqual(detect_lean_command(["custom"]), ["custom"])
            self.assertEqual(detect_lean_command(), ["lake", "env", "lean", "--stdin"])
            os.environ["LEAN_COMMAND"] = " "
            self.assertEqual(detect_lean_command(), ["bin with spaces", "--stdin"])
            which.assert_not_called()
            os.environ["PM_LEAN_BIN"] = ""
            self.assertEqual(detect_lean_command(), ["/bin/lean", "--stdin"])
            which.assert_called_once_with("lean")
            which.return_value = None
            self.assertIsNone(detect_lean_command())
            with mock.patch.object(local_contract, "lean_check") as check:
                replay = three_way_replay("orig", "removed", "replacement", declaration="demo")
                check.assert_not_called()
            self.assertEqual(replay["verdict"], "unverified")
            self.assertEqual(replay["original"]["reason"], "lean_missing")
            self.assertIsNone(replay["original"]["command"])
            self.assertIsNone(replay["original"]["duration_ms"])

    def test_local_contract_placeholder_and_launcher_failure(self):
        with mock.patch("subprocess.run") as run:
            result = local_contract.lean_check("theorem demo : True := sorryAx _ true", declaration="demo")
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["reason"], "placeholder_proof_forbidden")
            run.assert_not_called()
            run.side_effect = PermissionError("cannot execute")
            result = local_contract.lean_check(self.consumer, declaration="demo")
            self.assertEqual((result["status"], result["reason"]), ("unverified", "lean_missing"))

    def test_unique_axiom_line_checked_before_truncation(self):
        line = "'demo' does not depend on any axioms\n"
        for prefix, status, truncated in (
            ("", "kernel_checked", False),
            (line, "unverified", False),
            (line + "x" * 2000 + "\n", "unverified", True),
        ):
            proc = subprocess.CompletedProcess(["lean"], 0, prefix + line, "")
            with self.subTest(status=status, truncated=truncated), mock.patch("subprocess.run", return_value=proc):
                result = local_contract.lean_check(self.consumer, declaration="demo")
                self.assertEqual(result["status"], status)
                self.assertEqual(result["stdout_truncated"], truncated)
                self.assertLessEqual(len(result["stdout"]), 2000)

    def test_invalid_command_is_a_configuration_error_without_fallback(self):
        for command in ('"missing end', "lean --stdin 'broken", '"" --stdin'):
            with self.subTest(command=command), mock.patch.dict(
                os.environ, LEAN_COMMAND=command, PM_LEAN_BIN="fallback"
            ), mock.patch.object(local_contract, "lean_check") as check:
                self.assertIsNone(detect_lean_command())
                result = three_way_replay("orig", "rem", declaration="demo")
                self.assertEqual(result["verdict"], "unverified")
                self.assertEqual(result["original"]["reason"], "lean_config_error")
                check.assert_not_called()

    def test_quoted_commands_preserve_the_executable(self):
        for platform, exe in (("nt", r"C:\Program Files\Lean\lean.exe"), ("posix", "/path with spaces/lean")):
            with self.subTest(platform=platform), mock.patch.object(os, "name", platform), \
                    mock.patch.dict(os.environ, LEAN_COMMAND=f'"{exe}" --stdin', PM_LEAN_BIN=f'"{exe}"'):
                self.assertEqual(detect_lean_command(), [exe, "--stdin"])
                os.environ["LEAN_COMMAND"] = ""
                self.assertEqual(detect_lean_command(), [exe, "--stdin"])

    def test_raw_stdout_without_driver_receipt_is_unverified(self):
        fake = """print("'demo' does not depend on any axioms")"""
        result = local_contract.lean_check(self.consumer, declaration="demo", command=[sys.executable, "-c", fake])
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "lean_driver_failed")

    def test_five_replay_verdicts_without_lean(self):
        checked = {"status": "kernel_checked"}
        original = dict(checked, replay=self.original_evidence)
        removed = {"status": "rejected", "exit_code": 1, "replay": self.missing_evidence}
        replacement = dict(checked, replay={"sameType": True, "independent": True})
        timeout = {"status": "unverified", "reason": "timeout"}
        cases = [
            ([timeout], None, "unverified"),
            ([removed], None, "compile_failed"),
            ([original, replacement], None, "no_downstream_dep"),
            ([original, removed], None, "verified_irreplaceable"),
            ([original, removed, replacement], "replacement", "replaceable_wrapper"),
            ([original, removed, removed], "broken", "unverified"),
            ([original, removed, timeout], "slow", "unverified"),
            ([original, timeout], None, "unverified"),
            ([checked, removed], None, "unverified"),
            ([original, removed, checked], "no comparison", "unverified"),
        ]
        for results, replacement_src, expected in cases:
            with self.subTest(expected=expected, replacement=replacement_src), \
                    mock.patch.object(local_contract, "lean_check", side_effect=[r.copy() for r in results]) as check:
                replay = three_way_replay(self.helper + self.consumer, self.consumer, replacement_src,
                                          declaration="demo", command=["stub", "--stdin"])
                self.assertEqual(replay["verdict"], expected)
                self.assertEqual(check.call_count, len(results))

    def test_only_complete_consumer_diagnostics_are_deletion_evidence(self):
        rejected = {"status": "rejected", "exit_code": 1, "replay": self.missing_evidence}
        for changes in (
            {"status": "unverified"}, {"exit_code": 2}, {"stderr": "no toolchain"},
            {"stdout_truncated": True}, {"replay": {}, "stdout": "Unknown identifier `helper`"},
            {"replay": dict(self.missing_evidence, span=[1, 24, 1, 30])},
            {"replay": dict(self.missing_evidence, span=[1, 0, 1, 23])},
            {"replay": dict(self.missing_evidence, errors=[[1, 29, *self.missing_evidence["errors"][0][2:]]])},
            {"replay": dict(self.missing_evidence, errors=[[1, 23, "syntax", "bad syntax"]])},
            {"replay": dict(self.missing_evidence, errors=self.missing_evidence["errors"] + [[1, 0, "", "other"]])},
        ):
            results = [{"status": "kernel_checked", "replay": self.original_evidence}, {**rejected, **changes}]
            with self.subTest(changes=changes), mock.patch.object(local_contract, "lean_check", side_effect=results):
                replay = three_way_replay(self.helper + self.consumer, self.consumer, "replacement",
                                          declaration="demo", command=["stub"])
                self.assertEqual(replay["verdict"], "unverified")

    def _lean_command(self) -> list[str]:
        cmd = detect_lean_command()
        if cmd is None:
            self.skipTest("Lean unavailable")
        return cmd

    def test_real_lean_rejects_unrelated_or_ambiguous_deletions(self):
        cmd = self._lean_command()
        for deleted, remaining in (
            (self.helper, "attribute [local simp] helper\ntheorem demo : True := True.intro"),
            (self.helper, "#check\n  helper\ntheorem demo : True := True.intro"),
            (self.helper, "theorem demo : True := by\n  simp only [helper]"),
            (self.helper + "def extra := 0\n", self.consumer),
            (self.helper + "#check True\n", self.consumer),
            (self.helper, self.consumer + "\n#check helper"),
            (self.helper, "theorem demo : True := by first | exact helper | trivial #check helper"),
        ):
            with self.subTest(deleted=deleted, remaining=remaining):
                replay = three_way_replay(deleted + remaining, remaining, declaration="demo", command=cmd)
                self.assertEqual(replay["original"]["status"], "kernel_checked")
                self.assertEqual(replay["removed"]["exit_code"], 1)
                self.assertEqual(replay["verdict"], "unverified")
                self.assertNotIn("dependency", replay)

    def test_real_lean_type_only_dependency_and_truncated_diagnostics(self):
        cmd = self._lean_command()
        prefix = "set_option autoImplicit false\n"
        consumer = "theorem demo : helper := True.intro"
        original = prefix + "def helper : Prop :=\n  True\n" + consumer
        replay = three_way_replay(original, prefix + consumer, declaration="demo", command=cmd)
        self.assertEqual(replay["verdict"], "verified_irreplaceable")
        self.assertEqual(replay["dependency"], "helper")

        # Exercise truncation without executing a prohibited #eval command.
        noisy = '#check "' + 'x' * 2100 + '"\n' + self.consumer
        replay = three_way_replay(self.helper + noisy, noisy, declaration="demo", command=cmd)
        self.assertTrue(replay["removed"]["stdout_truncated"])
        self.assertIn("Unknown identifier `helper`", replay["removed"]["stdout"])
        self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_proof_dependency_and_failed_replacement(self):
        cmd = self._lean_command()
        replay = three_way_replay(self.helper + self.consumer, self.consumer, "bad syntax",
                                  declaration="demo", command=cmd)
        self.assertEqual(replay["dependency"], "helper")
        self.assertEqual(replay["replacement"]["status"], "rejected")
        self.assertEqual(replay["verdict"], "unverified")
        unused = "theorem demo : True := trivial"
        replay = three_way_replay(self.helper + unused, unused, declaration="demo", command=cmd)
        self.assertEqual(replay["verdict"], "no_downstream_dep")

    def test_real_lean_quoted_executable(self):
        cmd = self._lean_command()
        with tempfile.TemporaryDirectory(prefix="lean path ") as td:
            if os.name == "nt":
                command = subprocess.list2cmdline(cmd)
            else:
                exe = Path(td) / Path(cmd[0]).name
                exe.symlink_to(shutil.which(cmd[0]))
                command = shlex.join([str(exe), *cmd[1:]])
            with mock.patch.dict(os.environ, LEAN_COMMAND=command):
                result = verify_lean_source("theorem demo : True := trivial", declaration="demo")
            self.assertEqual(result["status"], "kernel_checked")

    def test_real_lean_forged_output_and_early_exit(self):
        cmd = self._lean_command()
        forged = """#eval IO.println "'demo' does not depend on any axioms"\n#exit"""
        rogue = "axiom rogue : False\ntheorem demo : False := rogue\n"
        for source in (forged, rogue + forged):
            with self.subTest(source=source):
                result = local_contract.lean_check(source, declaration="demo", command=cmd)
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["reason"], "lean_interrupted")
                self.assertIsNone(result["axioms"])
        result = local_contract.lean_check(rogue, declaration="demo", command=cmd)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["axioms"], ["rogue"])

    def test_real_lean_deletion_must_match_one_declaration(self):
        cmd = self._lean_command()
        original = self.helper + self.consumer
        independent = "theorem demo : True := True.intro"
        implicit = "theorem demo : helper = helper := rfl"
        for source, removed in (
            (original, original), (original, independent),
            (self.helper + "def extra := 0\n" + independent, independent),
            ("def helper : Prop := True\n" + implicit, implicit),
        ):
            with self.subTest(removed=removed, source=source):
                replay = three_way_replay(source, removed, declaration="demo", command=cmd)
                self.assertEqual(replay["removed"]["status"], "kernel_checked")
                self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_equivalent_and_independent_replacement_required(self):
        cmd = self._lean_command()
        original = self.helper + self.consumer
        for replacement in (
            original,
            "theorem demo : 0 = 0 := rfl",
            "theorem demo : 0 = 0 := by skip",
            "theorem other : True := trivial",
            "theorem demo : True := by",
            "axiom rogue : False\ntheorem demo : True := by\n  have := rogue\n  skip",
            self.consumer,
            "theorem demo : True := by first | exact helper | skip",
            """#eval IO.println "'demo' does not depend on any axioms"\n#exit""",
        ):
            with self.subTest(replacement=replacement):
                replay = three_way_replay(original, self.consumer, replacement, declaration="demo", command=cmd)
                self.assertEqual(replay["dependency"], "helper")
                self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_unrelated_have_does_not_count_as_routine_failure(self):
        replacement = "theorem demo : True := by\n  have unrelated : False := by skip\n  trivial"
        replay = three_way_replay(self.helper + self.consumer, self.consumer, replacement,
                                  declaration="demo", command=self._lean_command())
        self.assertEqual(replay["dependency"], "helper")
        self.assertIn("⊢ False", replay["replacement"]["stdout"])
        self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_disguised_skip_does_not_count_as_routine_failure(self):
        cmd = self._lean_command()
        for replacement in (
            "theorem demo : True := by (skip)",
            "macro_rules | `(tactic| simp) => `(tactic| skip)\ntheorem demo : True := by simp",
        ):
            with self.subTest(replacement=replacement):
                replay = three_way_replay(self.helper + self.consumer, self.consumer, replacement,
                                          declaration="demo", command=cmd)
                self.assertEqual(replay["dependency"], "helper")
                if replacement.startswith("macro_rules"):
                    self.assertEqual(replay["replacement"]["reason"], "prohibited_lean_construct")
                else:
                    self.assertIn("unsolved goals", replay["replacement"]["stdout"])
                self.assertEqual(replay["verdict"], "unverified")

    def test_real_lean_typed_routine_failure(self):
        cmd = self._lean_command()
        helper = "theorem helper (p : Prop) (h : p) : p := h\n"
        header = "theorem demo (p : Prop) (h : p) : p := "
        consumer = header + "helper p h"
        replay = three_way_replay(helper + consumer, consumer, header + "by simp",
                                  declaration="demo", command=cmd)
        self.assertEqual(replay["verdict"], "verified_irreplaceable")
        self.assertEqual(replay["replacement"]["status"], "rejected")
        self.assertIn("made no progress", replay["replacement"]["stdout"])

    def test_real_lean_m4_live_edge_and_routine(self):
        cmd = self._lean_command()
        # PR #109, demo.UPSTREAM + demo.DOWNSTREAM and lean._ROUTINE.
        upstream = """theorem stepResult : ∀ f : Nat → Nat, (∀ n, f (Nat.succ n) = Nat.succ (f n)) → ∀ n, f n = f 0 + n := by
  intro f h n
  induction n with
  | zero => rfl
  | succ n ih => rw [h, ih, Nat.add_succ]
"""
        header = "theorem conclusion : ∀ f : Nat → Nat, f 0 = 0 → (∀ n, f (Nat.succ n) = Nat.succ (f n)) → ∀ n, f n = n := "
        downstream = header + """by
  intro f hz h n
  rw [stepResult f h n, hz, Nat.zero_add]
"""
        routine = header + """by
  first
  | solve | rfl
  | solve | trivial
  | solve | intros <;> simp_all
  | solve | intros <;> omega
  | solve | decide
  | solve | grind
  | done
"""
        replay = three_way_replay(upstream + downstream, downstream, routine, declaration="conclusion", command=cmd)
        self.assertEqual(replay["dependency"], "stepResult")
        self.assertEqual(replay["verdict"], "verified_irreplaceable")
        self.assertIn("Unknown identifier `stepResult`", replay["removed"]["stdout"])
        self.assertEqual(replay["replacement"]["exit_code"], 1)
        self.assertIn("error: unsolved goals", replay["replacement"]["stdout"])


if __name__ == "__main__":
    unittest.main()
