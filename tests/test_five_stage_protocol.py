"""Offline checks against the installed research-1227 contract and role cards."""

import json
import re
import sys
import tempfile
import unicodedata
import unittest
from dataclasses import fields
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "contracts/bench-1227"
sys.path.insert(0, str(BENCH))

from atlas_client import ResidentAtlasClient
from handoff import (
    TRUST_STATES,
    ResearchHandoff,
    handoff_from_dict,
    promote_draft_to_kb_v3,
)
from mcp_server import TOOL_SPECS
from verifier import DEFAULT_LEAN_TIMEOUT_SECS

PROMPTS = ROOT / "prompts/bench-1227"
MATRIX = ROOT / "docs/M4_SUBGOAL_MATRIX.md"
PROTOCOL = ROOT / "docs/PARITY_WALL_5_STAGE_RELAY.md"
PLAN = ROOT / "docs/ISSUE_CLEANUP_AND_PR_RECONCILIATION.md"
ROLES = ("planner", "explorer", "refuter", "formalizer", "synthesizer")
CARDS = [PROMPTS / f"stage{i}_{role}.md" for i, role in enumerate(ROLES)]
HANDOFF = {"goal", "findings", "assumptions", "evidence", "barriers", "next_steps"}
STATES = {"draft", "reviewed", "verified", "refuted"}
SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOL_SPECS}
TYPES = {"string": str, "integer": int, "number": (int, float),
         "boolean": bool, "object": dict, "array": list}
FORBIDDEN = re.compile(
    r"atg|fuzeyam|openai[\W_]*math|(?:famil(?:y|ies)|题族)[\W_]*38[2-6](?!\d)"
    r"|(?<!\d)382\s*[-–—~至]\s*386(?!\d)", re.I
)


def read(path):
    return path.read_text(encoding="utf-8")


def calls(path):
    for block in re.findall(r"^```jsonl\n(.*?)^```$", read(path), re.M | re.S):
        for line in block.splitlines():
            if line.strip():
                yield json.loads(line)


class FiveStageProtocolTests(unittest.TestCase):
    def test_required_fields_and_states_per_document(self):
        self.assertEqual({f.name for f in fields(ResearchHandoff)[:6]}, HANDOFF)
        self.assertEqual(set(TRUST_STATES), STATES)
        self.assertEqual(set(PROMPTS.glob("stage*.md")), set(CARDS))
        for path in [*CARDS, PROMPTS / "README.md", MATRIX, PROTOCOL]:
            with self.subTest(file=path.name):
                tokens = set(re.findall(r"`([a-z_]+)`", read(path)))
                self.assertFalse((HANDOFF | STATES | {"trust_state"}) - tokens)

    def test_isolated_material(self):
        for path in [*PROMPTS.rglob("*.md"), MATRIX, PROTOCOL, PLAN]:
            with self.subTest(file=path.name):
                self.assertNotRegex(unicodedata.normalize("NFKC", read(path)), FORBIDDEN)

    def test_tool_names_and_example_arguments(self):
        manifest = json.loads(read(BENCH / "bench.json"))
        for path in [*PROMPTS.rglob("*.md"), MATRIX, PROTOCOL]:
            with self.subTest(file=path.name):
                references = set(re.findall(r"pm1227_[A-Za-z0-9_-]+", read(path), re.I))
                self.assertFalse(references - SCHEMAS.keys())
                examples = list(calls(path))
                if path in CARDS:
                    self.assertTrue(examples)
                for call in examples:
                    self.assertEqual(set(call), {"name", "arguments"})
                    schema = SCHEMAS[call["name"]]
                    args = call["arguments"]
                    props = schema["properties"]
                    self.assertFalse(set(schema.get("required", [])) - args.keys())
                    self.assertFalse(args.keys() - props.keys())
                    for key, value in args.items():
                        spec = props[key]
                        self.assertIsInstance(value, TYPES[spec["type"]])
                        if spec["type"] in ("number", "integer"):
                            self.assertNotIsInstance(value, bool)
                            self.assertLessEqual(spec.get("minimum", value), value)
                            self.assertGreaterEqual(spec.get("maximum", value), value)
                        if "enum" in spec:
                            self.assertIn(value, spec["enum"])
                    if call["name"] == "pm1227_pm_create_work":
                        self.assertEqual(args["bench_id"], manifest["bench_id"])
                        self.assertEqual(args["manifest_version"], manifest["version"])
                        self.assertIn(args["kind"], manifest["work_kinds"])

    def test_stage_contracts(self):
        required = [
            {"pm1227_atlas_query", "pm1227_pm_create_work"},
            {"pm1227_atlas_query", "pm1227_pm_submit_handoff"},
            {"pm1227_pm_review"},
            {"pm1227_lean_verify", "pm1227_pm_review"},
            {"pm1227_pm_create_work", "pm1227_pm_get_delivery"},
        ]
        by_stage = []
        for card, names in zip(CARDS, required, strict=True):
            args = {c["name"]: c["arguments"] for c in calls(card)}
            self.assertFalse(names - args.keys(), card.name)
            by_stage.append(args)
        review = by_stage[2]["pm1227_pm_review"]
        self.assertEqual(review["decision"], "needs_revision")
        self.assertIs(review["statement_false"], True)
        self.assertTrue(review["note"].startswith("STATEMENT_FALSE:"))
        self.assertIs(review["refresh_atlas"], True)
        for i in (2, 3):
            action = by_stage[i]["pm1227_pm_review"]
            self.assertNotEqual(action["reviewer_id"], action["author_id"])
            self.assertTrue(action["entry_id"])
        replay = by_stage[3]["pm1227_lean_verify"]
        self.assertTrue(replay["removed_source"] and replay["replacement_source"])
        self.assertEqual(replay["timeout_secs"], DEFAULT_LEAN_TIMEOUT_SECS)
        join = by_stage[4]["pm1227_pm_create_work"]
        self.assertNotIn("source", join)
        sources = join["sources"]
        self.assertTrue(2 <= len(sources) <= 64)
        self.assertEqual(len({(s["delivery_id"], s["version"]) for s in sources}), len(sources))
        for source in sources:
            self.assertEqual(set(source), {"delivery_id", "version"})
            self.assertIs(type(source["version"]), int)
            self.assertGreater(source["version"], 0)
        rpc = json.loads(re.search(r"```json\n(.*?)\n```", read(CARDS[4]), re.S)[1])
        with patch.object(ResidentAtlasClient, "_rpc", autospec=True) as send:
            client = object.__new__(ResidentAtlasClient)
            client.impact(rpc["doc_id"])
            send.assert_called_once_with(client, rpc)

    def test_example_handoff_lifecycle(self):
        submit = next(c["arguments"] for c in calls(CARDS[1])
                      if c["name"] == "pm1227_pm_submit_handoff")
        data = submit["handoff"]
        self.assertTrue(HANDOFF <= data.keys())
        self.assertFalse(data.keys() - {f.name for f in fields(ResearchHandoff)})
        for key in ("goal", "findings", "barriers"):
            self.assertTrue(data[key].strip())
        for key in ("assumptions", "evidence", "next_steps"):
            self.assertIsInstance(data[key], list)
            self.assertTrue(all(s.strip() for s in data[key]))
        handoff = handoff_from_dict(dict(data, trust_state="verified"))
        self.assertEqual(handoff.trust_state, "draft")
        proof = {"status": "kernel_checked", "axioms": ["propext"]}
        cases = [
            ("needs_revision", False, None, "draft", "_drafts"),
            ("needs_revision", True, None, "refuted", "barriers"),
            ("accepted", False, None, "reviewed", "handoffs"),
            ("accepted", False, dict(proof, axioms=["sorryAx"]), "reviewed", "handoffs"),
            ("accepted", False, proof, "verified", "handoffs"),
        ]
        for decision, false, receipt, state, directory in cases:
            with self.subTest(state=state), tempfile.TemporaryDirectory() as root:
                entry = submit["entry_id"]
                handoff.save_draft(root, entry)
                out = promote_draft_to_kb_v3(
                    root, entry, decision=decision, statement_false=false,
                    reviewer_id="bob", author_id=data["author_id"], lean_receipt=receipt,
                )
                self.assertEqual(out.parent.name, directory)
                self.assertEqual(json.loads(read(out))["trust_state"], state)

    def test_matrix_has_frozen_oracles_and_scoring(self):
        body = read(MATRIX)
        tasks = re.findall(r"^### M4-(\d+) .*?\n(.*?)(?=^###? |\Z)", body, re.M | re.S)
        self.assertEqual([n for n, _ in tasks], [f"{i:02}" for i in range(1, 8)])
        for task_id, task in tasks:
            with self.subTest(task=task_id):
                self.assertIn("**域与任务**", task)
                self.assertIn("**接力**", task)
                self.assertRegex(task, r"\*\*验收\*\* (Lean|Python)")
        self.assertEqual(body.count("## Layer 2 "), 1)
        self.assertEqual(re.findall(r"^\| (\d+) \|", body, re.M), list(map(str, range(1, 11))))
        self.assertEqual(re.findall(r"^\| H(\d+) ", body, re.M), list("1234567"))


if __name__ == "__main__":
    unittest.main()
