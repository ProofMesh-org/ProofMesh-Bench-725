"""单元测试：候选侧 bridge-v1 格式预检工具与 C 臂真实 725 求解驱动。"""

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

from benchmarks.blind.tools import bridge_lint
from research.blind_three_arm import c_arm_725_driver

DEFAULT_PM_ATLAS = Path(os.environ.get("PM_ATLAS_BIN", ""))
DEFAULT_LEAN = Path(os.environ.get("PM_LEAN_BIN", ""))


def _sample_pack() -> dict:
    return {
        "schema": "pm-blind/public-pack/v1",
        "set_id": "unit-pack",
        "split": "calibration",
        "profile": "calibration",
        "commitment_sha256": "0" * 64,
        "item_count": 2,
        "items": [
            {
                "schema": "pm-blind/public-item/v1",
                "item_id": "item-01",
                "license": "MIT",
                "source_version": "unit",
                "task": {
                    "question_id": "bridge-v1",
                    "question": "q",
                    "goal": "theorem g1 : 0 <= x * x",
                    "context": ["h_sum : sumSqCentered c xs = sumSqList xs - 2 * c * sumList xs + n * (c * c)"],
                },
            },
            {
                "schema": "pm-blind/public-item/v1",
                "item_id": "item-02",
                "license": "MIT",
                "source_version": "unit",
                "task": {
                    "question_id": "bridge-v1",
                    "question": "q",
                    "goal": "theorem g2 : lam = t1 - t2",
                    "context": ["h_ring : mul (sub one x) lam = zero"],
                },
            },
        ],
        "pack_sha256": "1" * 64,
    }


class BridgeLintTests(unittest.TestCase):
    def test_clean_responses_pass_strict(self) -> None:
        pack = _sample_pack()
        resp = {
            "schema": "pm-blind/responses/v1",
            "run_id": "r1",
            "system_id": "arm-a",
            "responses": [
                {
                    "schema": "pm-blind/response/v1",
                    "item_id": "item-01",
                    "status": "answered",
                    "verdict": "derivable",
                    "bridge": {"premises": ["0 < d", "2 * u <= N"], "conclusion": "0 <= x * x"},
                    "reason_code": None,
                    "explanation": "ok",
                    "usage": {"model_id": "m", "tokens_used": 100, "tokens_estimated": None, "duration_ms": 250},
                },
                {
                    "schema": "pm-blind/response/v1",
                    "item_id": "item-02",
                    "status": "answered",
                    "verdict": "not_derivable",
                    "bridge": None,
                    "reason_code": "missing_premise",
                    "explanation": "missing",
                    "usage": {"model_id": "m", "tokens_used": 80, "tokens_estimated": None, "duration_ms": 180},
                },
            ],
        }
        report = bridge_lint.lint_responses(pack, resp)
        self.assertTrue(report["ok"])
        self.assertTrue(report["strict_ok"], report)

    def test_detects_binder_decl_prefix_empty_status_and_null_usage(self) -> None:
        pack = _sample_pack()
        resp = {
            "schema": "pm-blind/responses/v1",
            "run_id": "r2",
            "system_id": "arm-c",
            "responses": [
                {
                    "schema": "pm-blind/response/v1",
                    "item_id": "item-01",
                    "status": "answered",
                    "verdict": "derivable",
                    "bridge": {
                        "premises": ["theorem h_pos : 0 < d", "(h_u : 2 * u <= N)", "h_extra : a = b"],
                        "conclusion": "theorem g1 : 0 <= x * x",
                    },
                    "reason_code": None,
                    "explanation": "wrapped",
                    "usage": {"model_id": "m", "tokens_used": None, "tokens_estimated": 50, "duration_ms": 120},
                },
                {
                    "schema": "pm-blind/response/v1",
                    "item_id": "item-02",
                    "status": "empty",
                    "verdict": None,
                    "bridge": None,
                    "reason_code": None,
                    "explanation": "",
                    "usage": {"model_id": "m", "tokens_used": 0, "wall_time_ms": 10},
                },
            ],
        }
        report = bridge_lint.lint_responses(pack, resp)
        self.assertFalse(report["ok"])
        err_codes = {e["code"] for e in report["errors"]}
        warn_codes = {w["code"] for w in report["warnings"]}
        self.assertIn("invalid_empty_status", err_codes)
        self.assertIn("unexpected_usage_keys", err_codes)
        self.assertIn("bridge_premise_decl_prefix", warn_codes)
        self.assertIn("bridge_premise_explicit_binder", warn_codes)
        self.assertIn("bridge_premise_label_prefix", warn_codes)
        self.assertIn("bridge_conclusion_decl_prefix", warn_codes)
        self.assertIn("tokens_used_null", warn_codes)


class CArmDriverTests(unittest.TestCase):
    @unittest.skipUnless(str(DEFAULT_PM_ATLAS) and DEFAULT_PM_ATLAS.is_file(), "pm-atlas binary not available")
    def test_real_pm_atlas_end_to_end(self) -> None:
        kb_root = ROOT / "kb" / "entries" / "lean_kits.d" / "v4.36.0_mathlib-fc4f59e5"
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            pack_path = Path(td) / "pack.json"
            pack_path.write_text(json.dumps(_sample_pack(), ensure_ascii=False), encoding="utf-8")
            ev = c_arm_725_driver.run_driver(
                pack_path=pack_path,
                kb_root=kb_root,
                pm_atlas_bin=DEFAULT_PM_ATLAS,
                out_dir=out_dir,
                slot_id="v4.36.0_mathlib-fc4f59e5",
                lean_bin=DEFAULT_LEAN if (str(DEFAULT_LEAN) and DEFAULT_LEAN.is_file()) else None,
                repo_root=ROOT,
                limit=5,
            )
            self.assertTrue((out_dir / "kb_atlas.json").is_file())
            self.assertTrue((out_dir / "c_arm_725_evidence.json").is_file())
            self.assertTrue((out_dir / "c_arm_725_summary.md").is_file())
            self.assertGreater(ev["atlas_entries_count"], 0)
            self.assertGreater(ev["total_tool_duration_ms"], 0)
            self.assertEqual(len(ev["items"]), 2)
            for row in ev["items"]:
                self.assertGreater(len(row["atlas_hits"]), 0)
                self.assertGreater(row["tool_duration_ms"], 0)
                self.assertGreater(len(row["parsed_context_props"]), 0)

    def test_strip_prop_preserves_top_level_colon_with_binders(self) -> None:
        g1 = "goal_gb04 (r_alg r_an : Int) {G : Type} : r_alg = r_an ∧ sha_p_corank = 0"
        self.assertEqual(c_arm_725_driver._strip_prop(g1), "r_alg = r_an ∧ sha_p_corank = 0")
        g2 = "h_nt_nondeg : 0 < nt_reg_det → ind_pts ≤ r_alg"
        self.assertEqual(c_arm_725_driver._strip_prop(g2), "0 < nt_reg_det → ind_pts ≤ r_alg")
        g3 = "theorem t_ex (x : Int) : 0 ≤ x"
        self.assertEqual(c_arm_725_driver._strip_prop(g3), "0 ≤ x")


if __name__ == "__main__":
    unittest.main()
