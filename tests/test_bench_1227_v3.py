"""1227 数学研究台（V3.0）端到端兼容、接力、MCP 与三路重放测试套件。"""

from __future__ import annotations

import hashlib
import json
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
from atlas_client import ResidentAtlasClient, detect_pm_atlas_bin  # noqa: E402
from handoff import ResearchHandoff  # noqa: E402
from mcp_server import Research1227App, TOOL_SPECS  # noqa: E402
from verifier import detect_lean_command, three_way_replay  # noqa: E402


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
                self.assertEqual(len(TOOL_SPECS), 7)

                claim_res = json.loads(app.call_tool("pm1227_pm_claim", {
                    "project_id": "goldbach-v3",
                    "work_id": "w-explore-1",
                    "work_version": 1,
                    "expected_epoch": 0,
                })["content"][0]["text"])
                self.assertEqual(claim_res["lease_epoch"], 1)

                # 提交研究交接单（条件结果）并同步 /knowledge + 刷新 pm-atlas
                sub_res = json.loads(app.call_tool("pm1227_pm_submit_handoff", {
                    "project_id": "goldbach-v3",
                    "work_id": "w-explore-1",
                    "work_version": 1,
                    "lease_epoch": 1,
                    "request_id": "req-exp-1",
                    "entry_id": "handoff-div-weight-1",
                    "handoff": {
                        "goal": "降低整除型筛权一致性上界幂次损失",
                        "findings": "在条件 H_unique_xyz 下得到对数损失界",
                        "assumptions": ["H_unique_xyz: 模数一致性上界"],
                        "evidence": ["py:check_div_weight.py"],
                        "barriers": "平均意义尚未转为逐偶数下界",
                        "next_steps": ["由对抗证伪棒检查非无平方支撑拆分"],
                        "delivery_kind": "research_handoff",
                        "conditionality": "conditional",
                        "evidence_level": "analytical",
                        "tags": ["parity", "sieve"],
                    },
                    "sync_knowledge": True,
                    "refresh_atlas": True,
                })["content"][0]["text"])
                self.assertTrue(sub_res["ok"])
                del1_id = sub_res["receipt"]["delivery_id"]

                # 独立复核（禁自审校验 + 接受）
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

                rev1 = planner.review_delivery(
                    project_id="goldbach-v3",
                    delivery_id=del1_id,
                    version=1,
                    decision="accepted",
                    note="accepted for adversarial refutation",
                    reviewer_id="planner",
                    author_id="explorer",
                )
                self.assertEqual(rev1["review_status"], "accepted")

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
                b_path = barrier.save_to_kb_v3(kb_v3, "barrier-p2-q77")
                self.assertTrue(b_path.is_file())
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
                    "query": "H_unique_xyz",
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
        if cmd is None:
            self.skipTest("本机未检测到可用 Lean 可执行文件")

        rep_res = three_way_replay(orig, removed, replacement, declaration="demo", command=cmd, timeout=60.0)
        self.assertEqual(rep_res["verdict"], "replaceable_wrapper")

        irr_res = three_way_replay(orig, removed, None, declaration="demo", command=cmd, timeout=60.0)
        self.assertEqual(irr_res["verdict"], "verified_irreplaceable")

    def test_detect_lean_command_and_three_way_replay_stubbed(self) -> None:
        with mock.patch.dict("os.environ", {"LEAN_COMMAND": ""}, clear=False), mock.patch(
            "verifier.shutil.which", return_value=None
        ):
            self.assertIsNone(detect_lean_command())

        with mock.patch.dict("os.environ", {"LEAN_COMMAND": "env-lean --stdin"}, clear=False), mock.patch(
            "verifier.shutil.which", return_value="/usr/bin/lean"
        ):
            self.assertEqual(detect_lean_command(), ["env-lean", "--stdin"])
            self.assertEqual(detect_lean_command(["explicit-lean", "--stdin"]), ["explicit-lean", "--stdin"])

        with mock.patch.dict("os.environ", {"LEAN_COMMAND": ""}, clear=False), mock.patch(
            "verifier.shutil.which", return_value="/usr/bin/lean"
        ):
            self.assertEqual(detect_lean_command(), ["/usr/bin/lean", "--stdin"])

        # 无可用 Lean 时应直接 fail-closed，不触发 local_contract.lean_check 兜底。
        with mock.patch("verifier.detect_lean_command", return_value=None), mock.patch(
            "verifier.local_contract.lean_check"
        ) as mock_check:
            res = three_way_replay("orig", "rem", "rep", declaration="demo")
            self.assertEqual(res["verdict"], "unverified")
            self.assertEqual(res["original"]["reason"], "lean_missing")
            mock_check.assert_not_called()

        # 通过 stub 覆盖 three_way_replay 的全部五态判定分支（无 Lean CI 也可验证）。
        cases = [
            ([{"status": "unverified", "reason": "timeout"}], "rep", "unverified"),
            ([{"status": "failed", "reason": "compile_error"}], "rep", "compile_failed"),
            ([{"status": "kernel_checked"}, {"status": "kernel_checked"}], "rep", "no_downstream_dep"),
            (
                [{"status": "kernel_checked"}, {"status": "failed"}, {"status": "kernel_checked"}],
                "rep",
                "replaceable_wrapper",
            ),
            (
                [{"status": "kernel_checked"}, {"status": "failed"}],
                None,
                "verified_irreplaceable",
            ),
            (
                [{"status": "kernel_checked"}, {"status": "failed"}, {"status": "failed"}],
                "rep",
                "verified_irreplaceable",
            ),
        ]
        for side_effect, replacement_src, expected in cases:
            with self.subTest(expected=expected, replacement=replacement_src is not None):
                with mock.patch("verifier.local_contract.lean_check", side_effect=side_effect):
                    res = three_way_replay(
                        "orig",
                        "rem",
                        replacement_src,
                        declaration="demo",
                        command=["stub-lean", "--stdin"],
                    )
                    self.assertEqual(res["verdict"], expected)


if __name__ == "__main__":
    unittest.main()
