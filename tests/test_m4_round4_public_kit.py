"""Offline checks for the public Round 4 documents against the frozen runner."""

import hashlib
import json
import re
import unittest
from copy import deepcopy
from pathlib import Path

from benchmarks.m4_relay.blinding import PACKETS
from benchmarks.m4_relay.leakcheck import scan_text
from benchmarks.m4_relay.reviews import resolve
from benchmarks.m4_relay.schema import ARMS, FRONTIER, TARGETS

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL, RUBRIC, DESIGN = DOCS = tuple(
    ROOT / "docs" / f"M4_ROUND4_{name}.md"
    for name in ("PUBLIC_RECRUITMENT_AND_PROTOCOL", "BLIND_REVIEW_RUBRIC", "FRONTIER_TASK_DESIGN")
)


def read(path):
    return path.read_text(encoding="utf-8")


class M4Round4PublicKitTests(unittest.TestCase):
    def test_public_documents_and_links(self):
        for path in DOCS:
            with self.subTest(doc=path.name):
                raw = path.read_bytes()
                self.assertNotIn(b"\r", raw)
                body = raw.decode("utf-8")
                self.assertTrue(body.strip().startswith("# Round 4"))
                links = set(re.findall(r"\]\(([^)]+)\)", body))
                self.assertLessEqual({doc.name for doc in DOCS if doc != path}, links)
                for link in links:
                    target = (path.parent / link).resolve()
                    self.assertTrue(target.is_relative_to(ROOT) and target.is_file(), link)

    def test_only_explicit_exclusion_clause_is_exempt(self):
        for path in DOCS:
            with self.subTest(doc=path.name):
                body = read(path)
                if path == PROTOCOL:
                    # Exempt exactly the runner guide's four exclusions, once.
                    guide = read(path.with_name("M4_EXPERIMENT_RUNNER_GUIDE.md"))
                    terms = guide.split("It rejects ", 1)[1].split(", blind-answer", 1)[0]
                    first, repo, family, regression = terms.split(", ")
                    clause = f"**明确排除**：{first}、{repo} {family}、{regression} LP 回归基准。"
                    self.assertIn("## 5. 反污染红线\n\n" + clause, body)
                    body = body.replace(clause, "", 1)
                scan_text(body, [])
                self.assertNotRegex(body, r"file://|/home/|/Users/|[A-Za-z]:\\|\x00")

    def test_metric_names_operators_and_thresholds(self):
        rows = re.findall(r"^\| `(\w+)` \| `(<=|>=|==) ([0-9.]+)`", read(PROTOCOL), re.M)
        self.assertEqual(len(rows), 7)
        self.assertEqual({key: (op, float(value)) for key, op, value in rows}, TARGETS)

    def test_depth_scale_and_protocol(self):
        rows = re.findall(r"^\| (\d+) \| (\d+|—) \|", read(RUBRIC), re.M)
        self.assertEqual(rows, [("0", "—")] + [(str(i + 1), str(i)) for i in range(len(FRONTIER))])
        for term in ("PROOFMESH_RUST_MCP_LEASE_TTL_SECS=3000", "--history-messages 0",
                     "truncated=true", "max_token_ratio = 1.25", "No-Go"):
            self.assertIn(term, read(PROTOCOL))
        for term in ("25%–70%", "known_deadend_repeat_reduction_vs_B", "needs_recheck",
                     "0.7815×", "F1 ·", "F2 ·", "F3 ·", *(f"Stage {i}" for i in range(5))):
            self.assertIn(term, read(DESIGN))

    def test_review_examples_resolve_a_simulated_dispute(self):
        card, third = map(json.loads, re.findall(r"^```json\n(.*?)^```$", read(RUBRIC), re.M | re.S))
        plan = {"created_at": "2026-12-28T07:00:00Z", "subgoals": {"goal-01": {}, "goal-02": {}, "goal-03": {}},
                "artifact_hashes": {"calibration.json": card["calibration"]["item_sha256"]}}
        key = {"blinded_at": "2026-12-28T07:30:00Z", "mapping": dict(zip(PACKETS, ARMS, strict=True)),
               "artifact_hashes": {f"{p}/submission.json": card["packets"][p]["sha256"] for p in PACKETS}}
        for digest in [*key["artifact_hashes"].values(), *plan["artifact_hashes"].values()]:
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
        second = deepcopy(card)
        second["reviewer_id"] = "reviewer-02"
        second["packets"]["PACKET-02"]["score"] += 1
        cards = [card, second]
        self.assertEqual(resolve(plan, key, cards, None, set())["unresolved"], ["PACKET-02"])
        result = resolve(plan, key, cards, third, set())
        self.assertEqual(result["unresolved"], [])
        self.assertEqual(result["resolved"]["B"], third["packets"]["PACKET-02"])

    def test_root_manifest_pin(self):
        self.assertEqual(hashlib.sha256((ROOT / "bench.json").read_bytes()).hexdigest(),
                         "83a88e4efb9beff87cf95e81f02116edd6c0e79c30c6b7c9b9293247d71c3a05")


if __name__ == "__main__":
    unittest.main()
