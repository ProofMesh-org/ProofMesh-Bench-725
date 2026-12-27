"""单元测试：语义图谱多前提桥接发现引擎（#91，含真 pm-atlas + 真 Lean 4.36 自主遮蔽破零验证）。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.amplifier import multi_premise_discovery as mpd
from research.relation_evidence import free_statement as fs

DEFAULT_PM_ATLAS = Path(os.environ.get("PM_ATLAS_BIN", ""))
DEFAULT_LEAN = Path(os.environ.get("PM_LEAN_BIN", ""))
SLOT = ROOT / "research" / "relation_evidence" / "slot.json"

try:
    fs.resolve_lean_cmd(
        slot=json.loads(SLOT.read_text(encoding="utf-8")),
        explicit_bin=DEFAULT_LEAN if (str(DEFAULT_LEAN) and DEFAULT_LEAN.is_file()) else None,
    )
    LEAN_MISSING = ""
except fs.FreeLeanUnavailable as exc:
    LEAN_MISSING = str(exc)


class MultiPremiseOfflineTests(unittest.TestCase):
    def test_discovers_multi_premise_subset_and_drops_distractor(self) -> None:
        res = mpd.discover_multi_premise_bridges(
            goal="(4 : Int) ≤ (N : Int)",
            available_facts=[
                "2 ≤ p",
                "2 ≤ q",
                "N = p + q",
                "99 ≤ z_unrelated_noise",
            ],
            masked_declarations=["Secret.hidden_goldbach_bridge"],
            max_bridge_premises=3,
        )
        self.assertTrue(res["trajectory_ok"], res["trajectory_audit"])
        self.assertGreaterEqual(len(res["candidates"]), 1)
        top = res["candidates"][0]
        self.assertEqual(top["premise_count"], 3)
        self.assertEqual(set(top["premises"]), {"2 ≤ p", "2 ≤ q", "N = p + q"})
        self.assertNotIn("99 ≤ z_unrelated_noise", top["premises"])

    def test_backward_rule_gap_synthesizes_multi_premise_bridge_and_masks_secret(self) -> None:
        sem_doc = {
            "schema": "pm-atlas/semantic-index/v1",
            "records": [
                {
                    "qualified_name": "Demo.secret_masked_rule",
                    "slot_id": "s1",
                    "rel_path": "Demo.lean",
                    "line_no": 10,
                    "kind": "theorem",
                    "status": "parsed",
                    "relation": "explicit_implication",
                    "premises": [{"text": "4 ≤ N"}],
                    "conclusion": {"text": "(4 : Int) ≤ (N : Int)"},
                },
                {
                    "qualified_name": "Demo.visible_consumer",
                    "slot_id": "s1",
                    "rel_path": "Demo.lean",
                    "line_no": 20,
                    "kind": "theorem",
                    "status": "parsed",
                    "relation": "explicit_implication",
                    "premises": [{"text": "4 ≤ N"}, {"text": "N = p + q"}],
                    "conclusion": {"text": "(4 : Int) ≤ (N : Int)"},
                },
            ],
        }
        res = mpd.discover_multi_premise_bridges(
            goal="(4 : Int) ≤ (N : Int)",
            available_facts=["2 ≤ p", "2 ≤ q", "N = p + q", "1 < w_noise"],
            semantic_doc=sem_doc,
            masked_declarations=["Demo.secret_masked_rule"],
            slot_id="s1",
            max_bridge_premises=3,
        )
        self.assertEqual(res["masked_excluded_count"], 1)
        self.assertEqual(res["visible_rules_count"], 1)
        self.assertTrue(res["trajectory_ok"])
        gap_cands = [c for c in res["candidates"] if c["strategy"] == "backward_rule_gap"]
        self.assertTrue(gap_cands, res["candidates"])
        self.assertEqual(gap_cands[0]["conclusion"], "4 ≤ N")
        self.assertEqual(set(gap_cands[0]["premises"]), {"2 ≤ p", "2 ≤ q", "N = p + q"})
        self.assertEqual(gap_cands[0]["rule_decl"], "Demo.visible_consumer")


class MultiPremiseRealCorpusTests(unittest.TestCase):
    @unittest.skipUnless(str(DEFAULT_PM_ATLAS) and DEFAULT_PM_ATLAS.is_file() and not LEAN_MISSING, "pm-atlas or Lean 4.36 unavailable")
    def test_real_corpus_masked_autonomous_positive_with_lean_kernel(self) -> None:
        """在 v4.36.0_mathlib-fc4f59e5 真实语料上严格遮蔽真实多前提声明，
        1) 自主筛选出 3 条必要前提（排除干扰项）合成自由多前提桥接，并经真 Lean 4.36 核验 `goal_check` + `bridge_self_proof` 全过；
        2) 验证当候选间接偷渡调用被遮蔽声明时，依赖闭包审计精确拦下 `conflict / hidden_dependency`。
        """
        kb_root = ROOT / "kb" / "entries" / "lean_kits.d" / "v4.36.0_mathlib-fc4f59e5"
        with tempfile.TemporaryDirectory(prefix="pm725-mp-real-") as td:
            out_dir = Path(td)
            _, sem_doc = mpd.index_kb_with_semantic(
                pm_atlas_bin=DEFAULT_PM_ATLAS,
                kb_root=kb_root,
                slot_id="v4.36.0_mathlib-fc4f59e5",
                out_dir=out_dir,
            )
            # 1) 正例：严格遮蔽真实 3 前提声明 harman_decomposition_lower_bound，含 1 条孤立干扰前提
            masked_pos = ["Parity725.CircleMethodSieveKit.harman_decomposition_lower_bound"]
            res = mpd.discover_and_verify_with_lean(
                goal="main - 2 * uncovered ≤ target",
                available_facts=[
                    "0 ≤ recovered",
                    "recovered ≤ uncovered",
                    "main - 2 * (uncovered - recovered) ≤ target",
                    "99 ≤ z_unrelated_distractor",
                ],
                context_decls=[
                    {"name": "hrec_nn", "type": "0 ≤ recovered"},
                    {"name": "hrec_le", "type": "recovered ≤ uncovered"},
                    {"name": "htarget", "type": "main - 2 * (uncovered - recovered) ≤ target"},
                    {"name": "hnoise", "type": "99 ≤ z_unrelated_distractor"},
                ],
                var_binders=[
                    {"name": "main", "type": "Int"},
                    {"name": "uncovered", "type": "Int"},
                    {"name": "recovered", "type": "Int"},
                    {"name": "target", "type": "Int"},
                    {"name": "z_unrelated_distractor", "type": "Int"},
                ],
                semantic_doc=sem_doc,
                masked_declarations=masked_pos,
                mode="slot",
                slot_id="v4.36.0_mathlib-fc4f59e5",
                lean_bin=DEFAULT_LEAN if (str(DEFAULT_LEAN) and DEFAULT_LEAN.is_file()) else None,
                repo_root=ROOT,
                olean_cache_dir=out_dir / "oleans",
                max_bridge_premises=3,
                allow_full_context=False,
                verify_bridge_self_proof=True,
                proof_hints_by_goal={
                    "bridge_proof": "intro h1 h2 h3; omega",
                    "goal_proof": "exact h_bridge hrec_nn hrec_le htarget",
                },
            )
            self.assertGreaterEqual(res["masked_excluded_count"], 1)
            self.assertTrue(res["trajectory_ok"], res["trajectory_audit"])
            self.assertTrue(res["has_verified_autonomous_bridge"], res)
            supported = [c for c in res["candidates"] if c["kernel_verification"]["verdict"] == "supported"]
            self.assertTrue(supported, res["candidates"])
            self.assertEqual(supported[0]["premise_count"], 3)
            self.assertNotIn("99 ≤ z_unrelated_distractor", supported[0]["premises"])
            self.assertEqual(supported[0]["kernel_verification"]["hidden_hits"], [])

            # 2) 负例：遮蔽 eq_of_sub_eq_zero，即使表面只引用 eq_from_add_neg_eq_zero，依赖闭包仍须拦住
            res_neg = mpd.discover_and_verify_with_lean(
                goal="a = b",
                available_facts=[
                    "Parity725.HeathBrownKit.sub D a b = D.zero",
                    "D.add a D.zero = a",
                ],
                context_decls=[
                    {"name": "h_zero", "type": "Parity725.HeathBrownKit.sub D a b = D.zero"},
                    {"name": "h_aux", "type": "D.add a D.zero = a"},
                ],
                var_binders=[
                    {"name": "R", "type": "Type"},
                    {"name": "D", "type": "Parity725.HeathBrownKit.DirichletRing R"},
                    {"name": "a", "type": "R"},
                    {"name": "b", "type": "R"},
                ],
                semantic_doc=sem_doc,
                masked_declarations=["Parity725.HeathBrownKit.eq_of_sub_eq_zero"],
                mode="slot",
                slot_id="v4.36.0_mathlib-fc4f59e5",
                lean_bin=DEFAULT_LEAN if (str(DEFAULT_LEAN) and DEFAULT_LEAN.is_file()) else None,
                repo_root=ROOT,
                olean_cache_dir=out_dir / "oleans",
                max_bridge_premises=2,
                allow_full_context=False,
                verify_bridge_self_proof=False,
            )
            self.assertFalse(res_neg["has_verified_autonomous_bridge"], res_neg)
            blocked = [c for c in res_neg["candidates"] if c["kernel_verification"]["reason"] == "hidden_dependency"]
            self.assertTrue(blocked, res_neg["candidates"])

            # 3) Path A 正例（零手喂 proof_hints）：严格遮蔽 eq_from_add_neg_eq_zero，
            #    自主通过可见规则 eq_of_sub_eq_zero 合成 backward_rule_gap 桥接并真 Lean 4.36 全自证通过
            res_path_a = mpd.discover_and_verify_with_lean(
                goal="a = b",
                available_facts=[
                    "D.add a (D.neg b) = D.zero",
                    "D.add a D.zero = a",
                ],
                context_decls=[
                    {"name": "h_add_neg", "type": "D.add a (D.neg b) = D.zero"},
                    {"name": "h_aux", "type": "D.add a D.zero = a"},
                ],
                var_binders=[
                    {"name": "R", "type": "Type"},
                    {"name": "D", "type": "Parity725.HeathBrownKit.DirichletRing R"},
                    {"name": "a", "type": "R"},
                    {"name": "b", "type": "R"},
                ],
                semantic_doc=sem_doc,
                masked_declarations=["Parity725.HeathBrownKit.eq_from_add_neg_eq_zero"],
                mode="slot",
                slot_id="v4.36.0_mathlib-fc4f59e5",
                lean_bin=DEFAULT_LEAN if (str(DEFAULT_LEAN) and DEFAULT_LEAN.is_file()) else None,
                repo_root=ROOT,
                olean_cache_dir=out_dir / "oleans",
                max_bridge_premises=2,
                allow_full_context=False,
                verify_bridge_self_proof=True,
            )
            self.assertGreaterEqual(res_path_a["masked_excluded_count"], 1)
            self.assertTrue(res_path_a["trajectory_ok"], res_path_a["trajectory_audit"])
            path_a_ok = [
                c for c in res_path_a["candidates"]
                if c["strategy"] == "backward_rule_gap"
                and c["rule_decl"] == "Parity725.HeathBrownKit.eq_of_sub_eq_zero"
                and c["kernel_verification"]["verdict"] == "supported"
            ]
            self.assertTrue(path_a_ok, res_path_a["candidates"])
            self.assertEqual(path_a_ok[0]["kernel_verification"]["reason"], "kernel_checked")
            self.assertEqual(path_a_ok[0]["kernel_verification"]["hidden_hits"], [])

    def test_long_chain_sub_bridges_and_structural_diagnostics(self) -> None:
        """覆盖 11 前提双链 + 11 干扰项长链发现、合取子桥分解、缺前件蕴含门与单侧界诊断。"""
        bsd_facts = [
            "selmer_corank = r_alg + sha_p_corank",
            "0 ≤ sha_p_corank",
            "selmer_corank ≤ char_ord_p",
            "char_ord_p ≤ padic_L_ord",
            "padic_L_ord ≤ r_an + extra_zero_defect",
            "extra_zero_defect = 0",
            "0 < nt_reg_det → ind_pts ≤ r_alg",
            "deriv_L_norm * omega_scale ≤ nt_reg_det * c_tamagawa",
            "0 < deriv_L_norm * omega_scale",
            "0 < c_tamagawa",
            "r_an ≤ ind_pts",
            # distractors
            "torsion_order ≤ 16",
            "11 ≤ conductor_N",
            "a_p * a_p ≤ 4 * p_good",
            "0 < real_period_lo",
            "root_num * root_num = 1",
        ]
        res_bsd = mpd.discover_multi_premise_bridges(
            goal="goal_gb04 (r_alg r_an sha_p_corank : Int) : r_alg = r_an ∧ sha_p_corank = 0",
            available_facts=bsd_facts,
            max_bridge_premises=12,
            top_k=5,
        )
        self.assertTrue(res_bsd["trajectory_ok"])
        self.assertEqual(res_bsd["goal"], "r_alg = r_an ∧ sha_p_corank = 0")
        self.assertGreaterEqual(len(res_bsd["sub_bridges"]), 2)
        focused = [c for c in res_bsd["candidates"] if c["strategy"] == "focused_multi_premise_subset"]
        self.assertTrue(focused)
        self.assertEqual(focused[0]["premise_count"], 11)
        self.assertNotIn("torsion_order ≤ 16", focused[0]["premises"])

        # 未触发蕴含门诊断（模拟 RH 缺失 2 * beta_num ≤ beta_den）
        res_gate = mpd.discover_multi_premise_bridges(
            goal="goal_gb03 (x : Int) : 8 * pi_lo * psi_err ≤ sqrt_x * log_sq",
            available_facts=[
                "732 ≤ x10",
                "x10 ≤ 300000 → 8 * pi_lo * psi_err ≤ sqrt_x * log_sq",
                "2 * beta_num ≤ beta_den → x_pow_beta ≤ sqrt_x",
            ],
        )
        gates = res_gate["structural_diagnostics"]["untriggered_implication_gates"]
        self.assertEqual(len(gates), 2)

        # 单侧界目标诊断（模拟奇偶墙只有上界/弱非负界，无严格正下界）
        res_parity = mpd.discover_multi_premise_bridges(
            goal="goal_gb05 (goldbach_pairs mass_odd : Int) : 0 < goldbach_pairs",
            available_facts=[
                "0 ≤ goldbach_pairs",
                "goldbach_pairs ≤ mass_odd",
                "0 < sieve_total",
            ],
        )
        one_sided = res_parity["structural_diagnostics"]["one_sided_bound_targets"]
        self.assertEqual(len(one_sided), 1)
        self.assertEqual(one_sided[0]["variable"], "goldbach_pairs")

    def test_r2_gb04_22_facts_keeps_strict_sign_condition_and_marks_unverified(self) -> None:
        """二测真实回归：pm725-gb04 全 22 条上下文（含 0 ≤ r_alg / 0 ≤ r_an 弱干扰），
        max_bridge_premises=12 时首选候选必须包含 `0 < c_tamagawa` 全部 11 条最小前提，
        且未核验候选须显式标 `sufficiency_verified=False` 与 `unverified_heuristic_hint`。
        """
        full_22_facts = [
            "selmer_corank = r_alg + sha_p_corank",
            "0 ≤ sha_p_corank",
            "selmer_corank ≤ char_ord_p",
            "char_ord_p ≤ padic_L_ord",
            "padic_L_ord ≤ r_an + extra_zero_defect",
            "extra_zero_defect = 0",
            "0 < nt_reg_det → ind_pts ≤ r_alg",
            "deriv_L_norm * omega_scale ≤ nt_reg_det * c_tamagawa",
            "0 < deriv_L_norm * omega_scale",
            "0 < c_tamagawa",
            "r_an ≤ ind_pts",
            "torsion_order ≤ 16",
            "1 ≤ torsion_order",
            "11 ≤ conductor_N",
            "a_p * a_p ≤ 4 * p_good",
            "2 ≤ p_good",
            "0 < real_period_lo",
            "1 ≤ tamagawa_2",
            "root_num * root_num = 1",
            "1 ≤ heegner_disc",
            "0 ≤ r_alg",
            "0 ≤ r_an",
        ]
        res = mpd.discover_multi_premise_bridges(
            goal="goal_gb04 (selmer_corank r_alg sha_p_corank char_ord_p padic_L_ord r_an extra_zero_defect nt_reg_det ind_pts deriv_L_norm omega_scale c_tamagawa : Int) : r_alg = r_an ∧ sha_p_corank = 0",
            available_facts=full_22_facts,
            max_bridge_premises=12,
            top_k=5,
        )
        self.assertEqual(res["tool_version"], "multi-premise-discovery/v1.2")
        self.assertIn("parameters", res)
        top = res["candidates"][0]
        self.assertEqual(top["strategy"], "focused_multi_premise_subset")
        self.assertIn("0 < c_tamagawa", top["premises"])
        self.assertIn("0 ≤ sha_p_corank", top["premises"])
        for req_p in full_22_facts[:11]:
            self.assertIn(req_p, top["premises"], f"missing required premise: {req_p}")
        self.assertFalse(top["sufficiency_verified"])
        self.assertEqual(top["verification_status"], "unverified_heuristic_hint")

        # 负例：删掉 `0 < c_tamagawa` 时，结构诊断必须提示乘积因子缺少严格正性侧条件
        without_tam = [f for f in full_22_facts if f != "0 < c_tamagawa"]
        res_miss = mpd.discover_multi_premise_bridges(
            goal="r_alg = r_an ∧ sha_p_corank = 0",
            available_facts=without_tam,
            max_bridge_premises=12,
            top_k=3,
        )
        mul_miss = res_miss["structural_diagnostics"]["missing_multiplicative_side_conditions"]
        self.assertTrue(
            any("c_tamagawa" in m["unconstrained_factors"] for m in mul_miss),
            mul_miss,
        )

        # 截断告警：限制 max_bridge_premises=5 时必须标 truncated=True 且给出 omitted_coupled_facts
        res_trunc = mpd.discover_multi_premise_bridges(
            goal="r_alg = r_an ∧ sha_p_corank = 0",
            available_facts=full_22_facts[:11],
            max_bridge_premises=5,
            top_k=3,
        )
        self.assertTrue(res_trunc["candidates"][0]["truncated"])
        self.assertTrue(res_trunc["candidates"][0]["omitted_coupled_facts"])


if __name__ == "__main__":
    unittest.main()
