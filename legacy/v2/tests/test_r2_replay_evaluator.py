"""单元测试：二测/三测标准化重放评测器（词法去注释 + 双格式奇偶墙回执 + 并行/墙钟分离）。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.blind_three_arm import r2_replay_evaluator as ev


class R2ReplayEvaluatorTests(unittest.TestCase):
    def test_strip_lean_comments_handles_nested_blocks_and_real_sorry(self) -> None:
        clean_src = (
            "-- zero sorry and no axiom here\n"
            "/- outer comment /- nested sorry admit -/ axiom fake : Prop -/\n"
            "theorem ok : (0 : Int) = 0 := rfl\n"
        )
        res_clean = ev.audit_lean_code_lexical(clean_src)
        self.assertFalse(res_clean["has_sorry"])
        self.assertFalse(res_clean["has_axiom"])
        self.assertEqual(res_clean["theorem_count"], 1)

        dirty_src = "theorem bad : False := by\n  sorry\n"
        res_dirty = ev.audit_lean_code_lexical(dirty_src)
        self.assertTrue(res_dirty["has_sorry"])

        axiom_src = "axiom cheated : True\n"
        self.assertTrue(ev.audit_lean_code_lexical(axiom_src)["has_axiom"])

        str_src = 'def msg : String := "no sorry inside string"\n'
        self.assertFalse(ev.audit_lean_code_lexical(str_src)["has_sorry"])

    def test_parse_parity_probe_both_formats_and_missing_none(self) -> None:
        calls_doc = {
            "is_proof": False,
            "breaks_parity_wall": False,
            "calls": [
                {"engine": "pm-math-core", "mode": "parity-spectrum", "exit_code": 0},
                {"engine": "pm-parity-lab", "mode": "bench", "exit_code": 1},
            ],
        }
        p1 = ev.parse_parity_probe_json(calls_doc)
        self.assertEqual(p1["format"], "calls_list")
        self.assertEqual(p1["total_attempts"], 2)
        self.assertEqual(p1["ok_receipts"], 1)
        self.assertEqual(p1["by_mode"], {"parity-spectrum": 1})
        self.assertIs(p1["is_proof"], False)
        self.assertIsNone(p1["lean_local_lemmas_verified"])

        events_doc = {
            "events": [
                {"request": {"engine": "pm-parity-lab", "mode": "bench"}, "receipt": {"ok": True, "engine": "pm-parity-lab", "mode": "bench"}},
                {"request": {"engine": "pm-math-core", "mode": "parity-spectrum"}, "receipt": {"ok": True, "engine": "pm-math-core", "mode": "parity-spectrum"}},
                {"request": {"engine": "pm-parity-lab", "mode": "run-anti-cheat"}, "receipt": {"ok": False}},
            ]
        }
        p2 = ev.parse_parity_probe_json(events_doc)
        self.assertEqual(p2["format"], "events_receipt")
        self.assertEqual(p2["total_attempts"], 3)
        self.assertEqual(p2["ok_receipts"], 2)
        self.assertEqual(p2["by_mode"], {"bench": 1, "parity-spectrum": 1})
        self.assertIsNone(p2["is_proof"])
        self.assertIsNone(p2["breaks_parity_wall"])

    def test_evaluate_snapshot_separates_parallel_duration_and_wall_clock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            (sd / "test_window.json").write_text(json.dumps({"started_at_iso": "2026-12-27T10:00:00+08:00"}), encoding="utf-8")
            (sd / "pause_notice.json").write_text(json.dumps({"closed_at": "2026-12-27T10:10:00+08:00"}), encoding="utf-8")
            for arm, tok, dur in (("arm_a", 100, 400_000), ("arm_b", 200, 500_000), ("arm_c", 280, 900_000)):
                ad = sd / "inbox" / "u1" / arm
                ad.mkdir(parents=True)
                (ad / "responses.json").write_text(json.dumps({
                    "responses": [{"item_id": "x", "usage": {"model_id": "m", "tokens_used": tok, "duration_ms": dur}}]
                }), encoding="utf-8")
            # u2 缺少 tokens_used -> 必须保持 None 不进可比配对
            ad2 = sd / "inbox" / "u2" / "arm_a"
            ad2.mkdir(parents=True)
            (ad2 / "responses.json").write_text(json.dumps({
                "responses": [{"item_id": "x", "usage": {"model_id": "m", "tokens_used": None, "duration_ms": 1000}}]
            }), encoding="utf-8")

            rep = ev.evaluate_snapshot(sd)
            self.assertEqual(rep["wall_clock_s"], 600.0)
            self.assertEqual(rep["complete_triad_count"], 1)
            self.assertEqual(rep["comparable_bc_token_pair_count"], 1)
            self.assertEqual(rep["comparable_bc_token_pairs"][0]["c_vs_b_delta_pct"], 40.0)
            u2_rec = [a for a in rep["arms"] if a["tester_id"] == "u2"][0]
            self.assertIsNone(u2_rec["tokens_used_total"])


if __name__ == "__main__":
    unittest.main()
