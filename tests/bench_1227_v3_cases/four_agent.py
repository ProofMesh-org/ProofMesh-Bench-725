"""Four-agent relay, invalidation and retrieval CLI."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from .support import BENCH_1227_DIR, Research1227App, ResidentAtlasClient, detect_pm_atlas_bin, pm_bridge


class FourAgentCases:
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
