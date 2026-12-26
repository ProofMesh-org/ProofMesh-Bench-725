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


if __name__ == "__main__":
    unittest.main()
