"""Dual-bench coexistence and MCP telemetry."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from .support import (
    BENCH_1227_DIR, TOOL_SPECS, Research1227App, ResearchHandoff, ResidentAtlasClient,
    detect_pm_atlas_bin, pm_bridge,
)


class DualBenchCases:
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
                self.assertEqual(len(TOOL_SPECS), 27)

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
