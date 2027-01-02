"""Offline checks against the installed research-1227 contract and role cards."""

import json
import math
import re
import statistics
import sys
import tempfile
import threading
import unicodedata
import unittest
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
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
from mcp_server import Research1227App, TOOL_SPECS
from client import PMBridgeClient
from verifier import DEFAULT_LEAN_TIMEOUT_SECS

if __package__:
    from .test_bench_1227_v3 import _MockPMV4State, _make_v4_handler
else:  # unittest discover -s tests
    from test_bench_1227_v3 import _MockPMV4State, _make_v4_handler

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


def arguments(stage, name):
    return next(c["arguments"] for c in calls(CARDS[stage]) if c["name"] == name)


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
        single = arguments(3, "pm1227_lean_verify")
        self.assertNotIn("removed_source", single)
        self.assertEqual(single["timeout_secs"], DEFAULT_LEAN_TIMEOUT_SECS)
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
            # Offline caller JSON alone is never trusted kernel evidence.
            ("accepted", False, proof, "reviewed", "handoffs"),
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

    def test_lease_and_submission_examples(self):
        for path in (MATRIX, PROTOCOL, CARDS[1]):
            with self.subTest(file=path.name):
                body = read(path)
                for term in ("PROOFMESH_RUST_MCP_LEASE_TTL_SECS=3000", "expires_at",
                             "≥ 2940 秒", "30 分钟", "15 分钟", "t0+2700s", "stale_work_or_lease"):
                    self.assertIn(term, body)
        for stage in (1, 3, 4):
            submit = arguments(stage, "pm1227_pm_submit_handoff")
            handoff = submit["handoff"]
            self.assertTrue(HANDOFF <= handoff.keys())
            self.assertFalse(handoff.keys() - {f.name for f in fields(ResearchHandoff)})
            datetime.strptime(handoff["created_at"], "%Y-%m-%dT%H:%M:%SZ")
            handoff_from_dict(handoff).to_pm_delivery_content(entry_id=submit["entry_id"])

    def test_first_send_during_grace_and_delayed_retry(self):
        # Real bridge, HTTP, persistent outbox and draft. Only the Host and clock are local fixtures.
        state = _MockPMV4State()
        start = datetime(2026, 12, 27, 8, tzinfo=timezone.utc)
        expiry = start + timedelta(seconds=3000)
        now = start

        class LeaseHandler(_make_v4_handler(state)):
            def _send(self, code, payload):
                if self.path.endswith("/claim") and code == 200:
                    payload["expires_at"] = expiry.isoformat()
                super()._send(code, payload)

            def do_POST(self):
                if self.path.endswith("/deliveries") and not state.req_index and now >= expiry:
                    self._send(409, {"error": "stale_work_or_lease"})
                    return
                super().do_POST()

        server = ThreadingHTTPServer(("127.0.0.1", 0), LeaseHandler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pm = PMBridgeClient(f"http://127.0.0.1:{server.server_port}", token="tok-alice",
                                outbox_dir=root / "outbox")
            app = Research1227App(pm_client=pm, kb_v3_root=root / "kb", telemetry_path=root / "log")
            pm.create_project(project_id="relay", title="relay")
            pm.bind_bench(project_id="relay", bench_id="research-1227", expected_revision=0,
                          enabled=True, manifest=json.loads(read(BENCH / "bench.json")))
            pm.create_work(**arguments(0, "pm1227_pm_create_work"))
            claim = pm.claim_work(**arguments(1, "pm1227_pm_claim"))
            deadline = datetime.fromisoformat(claim["expires_at"])
            self.assertGreaterEqual((deadline - now).total_seconds(), 2940)
            submit = arguments(1, "pm1227_pm_submit_handoff")
            self.assertEqual(submit["lease_epoch"], claim["lease_epoch"])
            frozen = json.dumps(submit).encode()
            receipts = []
            with patch("handoff.datetime") as clock:
                for second in (2699, 2711):  # Late replay only reconciles an existing receipt.
                    now = start + timedelta(seconds=second)
                    clock.now.return_value = now
                    result = app.call_tool("pm1227_pm_submit_handoff", json.loads(frozen))
                    self.assertFalse(result["isError"], result)
                    out = json.loads(result["content"][0]["text"])
                    receipts.append(out["receipt"])
                    draft = json.loads(read(Path(out["draft_path"])))
                    self.assertEqual(draft.pop("pm_delivery_receipt"), out["receipt"])
                    self.assertEqual(draft.pop("_pm_draft_format"), 2)
                    record, = (root / "outbox").glob("*.json")
                    content = json.loads(read(record))["payload"]["content"]
                    self.assertEqual(draft, json.loads(content))
                    remote = pm.get_delivery("relay", out["receipt"]["delivery_id"])
                    self.assertEqual(content, remote["content"])
                    self.assertEqual(draft["created_at"], submit["handoff"]["created_at"])
                self.assertEqual(receipts[0], receipts[1])
                self.assertEqual(len(state.deliveries), 1)
                changed = json.loads(frozen)
                changed["handoff"]["created_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
                conflict = app.call_tool("pm1227_pm_submit_handoff", changed)
                self.assertTrue(conflict["isError"])
                self.assertEqual(json.loads(conflict["content"][0]["text"])["error"],
                                 "request_id_conflict")

    def test_atlas_propagates_refutation_through_proof_and_synthesis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def accept(entry, data):
                handoff_from_dict(data).save_draft(root, entry)
                promote_draft_to_kb_v3(root, entry, decision="accepted",
                                       author_id=data["author_id"], reviewer_id="reviewer")

            # Delivery IDs and KB IDs intentionally differ. Only the cards supply the edges.
            base = dict(arguments(1, "pm1227_pm_submit_handoff")["handoff"],
                        delivery_kind="formal_certificate")
            ids = {("up-a", 1): "entry-a", ("proof-b", 2): "lemma-b"}
            for entry in ids.values():
                accept(entry, base)
            for stage in (3, 4):
                work = arguments(stage, "pm1227_pm_create_work")
                submit = arguments(stage, "pm1227_pm_submit_handoff")
                self.assertEqual(submit["work_id"], work["work_id"])
                sources = [work["source"]] if "source" in work else work["sources"]
                data = submit["handoff"]
                mapped = {ids[s["delivery_id"], s["version"]] for s in sources}
                self.assertEqual(set(data["depends_on"]) | set(data["derived_from"]), mapped)
                for src in sources:
                    key = src["delivery_id"], src["version"]
                    self.assertIn(f"{key[0]}@{key[1]} → {ids[key]}", data["evidence"])
                accept(submit["entry_id"], data)
                if stage == 3:
                    ids[("proof-a", 1)] = submit["entry_id"]

            with ResidentAtlasClient(kb_roots=[root], include_ledger=False) as atlas:
                self.assertTrue(atlas.refresh()["ok"])
                before = atlas.impact("entry-a")
                self.assertEqual({d["doc_id"] for d in before["impacted"]},
                                 {"lemma-a", "synthesis-ab"})
                self.assertFalse(any(d["needs_recheck"] for d in before["impacted"]))
                accept("refutation", dict(base, delivery_kind="barrier_report",
                                          conditionality="counterexample", refutes=["entry-a"]))
                self.assertTrue(atlas.refresh()["ok"])
                result = atlas.impact("entry-a")
                self.assertTrue(result["needs_recheck"])
                self.assertEqual({d["doc_id"]: d["relation"] for d in result["impacted"]},
                                 {"lemma-a": "depends_on", "synthesis-ab": "derived_from"})
                for doc in result["impacted"]:
                    self.assertTrue(doc["needs_recheck"])
                    self.assertIn("refutation", doc["invalidated_by"])
                    hits = atlas.query(doc["doc_id"])["hits"]
                    hit = next(h for h in hits if h["doc_id"] == doc["doc_id"])
                    self.assertTrue(hit["needs_recheck"])
                self.assertFalse(atlas.impact("lemma-b")["needs_recheck"])

    def test_matrix_has_frozen_oracles_and_scoring(self):
        body = read(MATRIX)
        tasks = re.findall(r"^### M4-(\d+) .*?\n(.*?)(?=^###? |\Z)", body, re.M | re.S)
        self.assertEqual([n for n, _ in tasks], [f"{i:02}" for i in range(1, 8)])
        for task_id, task in tasks:
            with self.subTest(task=task_id):
                self.assertIn("**域与任务**", task)
                self.assertIn("**接力**", task)
                self.assertIn("**验收** Lean", task)
        self.assertEqual(body.count("## Layer 2 "), 1)
        self.assertEqual(re.findall(r"^\| (\d+) \|", body, re.M), list(map(str, range(1, 11))))
        self.assertEqual(re.findall(r"^### 校准 M4-(\d+)", body, re.M), ["01", "02", "03", "04", "06"])
        self.assertIn("公开冻结前试跑", body)
        self.assertIn("隔离的 30 分钟单棒基线", body)
        self.assertIn("对每条声称必需的依赖逐一做删除、廉价替代与独立重做", body)
        self.assert_scoring_policy(body)

    def assert_screening_ledger(self, body):
        ledger = body.partition("## 单棒预筛记录")[2].partition("\n## ")[0]
        for term in ("公开冻结暂停（HOLD）", "0/7", "2026-12-27/28", "`gpt-6.3-astra`",
                     "`fast`", "`high`", "900 秒", "完整 30 分钟筛选"):
            self.assertIn(term, ledger)
        rows = [line.strip("|").split(" | ") for line in ledger.splitlines()
                if line.startswith("| M4-")]
        times = ["117.6", "265.4", "183.6", "231.2", "317.0", "273.9", "83.1"]
        expected = [
            [f"M4-{i:02}", "Wave 3 pilot only" if i in (5, 6) else "Wave 4 full",
             seconds, "PASS", "`DEMOTE_TO_CALIBRATION`"]
            for i, seconds in enumerate(times, 1)
        ]
        self.assertEqual([[cell.strip() for cell in row] for row in rows], expected)
        full = [float(row[2]) for row in expected if row[1] == "Wave 4 full"]
        self.assertIn(f"完整题面的中位数为 **{statistics.median(full):.1f} 秒**", ledger)
        self.assertIn(f"描述性中位数为 **{statistics.median(map(float, times)):.1f} 秒**", ledger)
        pool = body.partition("## 校准池")[2].partition("\n## ")[0]
        self.assertIn("全部退出计分", pool)
        self.assertEqual(re.findall(r"^### (M4-\d+) ", pool, re.M), [row[0] for row in expected])

    def assert_candidate_registry(self, body):
        registry = body.partition("## 计分题候选")[2].partition("\n## ")[0]
        for term in ("三题均待筛选", "完整 30 分钟隔离单棒基线", "仍需至少四道合格新题",
                     "Lean 4.36.0", "`#print axioms solution`", "`propext`", "`Classical.choice`",
                     "`Quot.sound`", "`native_decide`", "`Lean.ofReduceBool`", "三路重放"):
            self.assertIn(term, registry)
        # Pin public module bytes and the runner statement without its transport newline.
        rows = re.findall(r"^\| (R\d+) \| `(\w+)` \| `([a-f0-9]{64})` \| `([a-f0-9]{64})` \|$",
                          registry, re.M)
        self.assertEqual(rows, [
            ("R1", "selberg_reflected",
             "1c375881f70fbd81baaffdbed4860a4db44eab9693d1b1e2ca530208abcaf930",
             "4fc2d0d1b3694675688ac580232c0e68d883d619bcd14248509e57b8d1705f51"),
            ("R2", "vaughan_reflection",
             "9a0514843efaa5fc1baf8ce08f9b3dd3746fbe6ba1d69665b6d2d71d6803a912",
             "e8e8acaa7e4e1b9bdc8ce46eb6ffd7b5854d96d50554ff86fad03a539f27999f"),
            ("R3", "moment_certificates",
             "753ce3b8637681343e9b41c8d28e8ffdbb5a746f073a2aa84356a8574455baa6",
             "446f46bef2f68336662e4ce42ed42b7f5a7a61369e95eecc90cb9546394b60a6"),
        ])
        components = {
            "R1": "LocalCount Invert Diagonal Minimum Truncation FullSupport PrimeConsumer",
            "R2": "Arithmetic Powers Vaughan Hyperbola GramIdentity Consumer",
            "R3": "Windows Duality OrbitRank Recovery Bridge Extremal Uniform Boundaries Flat Joint",
        }
        domains = {
            "R1": ("向下封闭", "无须对最小公倍数封闭", r"$0<|B_p|<p$", "含空块"),
            "R2": (r"$w,f:\mathbb N\to\mathbb Z$", "$N=0$", r"db\le N", r"$\text{energy}<T^2$"),
            "R3": (r"$J\in\mathbb N$", "质量列 $(1,1,0)$ 容差为零", "$r(n)$ 为整数", "仅在 X 上要求正余量"),
        }
        sections = re.findall(r"^### (R\d+) .*?\n(.*?)(?=^### |\Z)", registry, re.M | re.S)
        self.assertEqual([key for key, _ in sections], list(components))
        for key, section in sections:
            for field in ("**域**", "**接力**", "**消费者**", f"`theorem solution : {key}.Target`"):
                self.assertIn(field, section)
            for term in domains[key]:
                self.assertIn(term, section)
            for component in components[key].split():
                self.assertIn(f"`{component}`", section)

    def test_pre_freeze_screening_and_replacements(self):
        body = read(MATRIX)
        self.assert_screening_ledger(body)
        self.assert_candidate_registry(body)
        for check, original, invalid in [
            (self.assert_screening_ledger, "Wave 3 pilot only", "Wave 4 full"),
            (self.assert_screening_ledger, "117.6", "117.7"),
            (self.assert_screening_ledger, "DEMOTE_TO_CALIBRATION", "PASS_SCREENING"),
            (self.assert_screening_ledger, "公开冻结暂停（HOLD）", "已冻结"),
            (self.assert_candidate_registry, "三题均待筛选", "三题均通过"),
            (self.assert_candidate_registry, "1c375881", "0c375881"),
            (self.assert_candidate_registry, "`GramIdentity`", ""),
            (self.assert_candidate_registry, "无须对最小公倍数封闭", "须对最小公倍数封闭"),
            (self.assert_candidate_registry, "solution : R3.Target", "solution : True"),
        ]:
            with self.subTest(mutation=original):
                mutated = body.replace(original, invalid, 1)
                self.assertNotEqual(mutated, body)
                with self.assertRaises(AssertionError):
                    check(mutated)

    def test_calibration_cancellation_and_overlap_witnesses(self):
        calibration = read(MATRIX).partition("## 校准与回归")[2].partition("## 校准池")[0]
        self.assertIn("$w_2=-2$", calibration)
        weights = {1: 1, 2: -2}
        bucket = [weights[d] * weights[e] for d in weights for e in weights if math.lcm(d, e) == 2]
        self.assertEqual(bucket, [-2, -2, 4])
        self.assertEqual(sum(bucket), 0)
        self.assertIn(r"$a^2\le 4n$", calibration)

        def overlap(n, scale):
            window = {a for a in range(2, math.isqrt(scale * n) + 1) if a**3 >= n}
            return {(a, n - a) for a in window if n - a in window}

        self.assertEqual([n for n in range(4, 4097, 2) if overlap(n, 1)], [4])
        self.assertEqual(overlap(10, 4), {(4, 6), (5, 5), (6, 4)})

    def assert_scoring_policy(self, body):
        rows = re.findall(r"^\| (H\d+ [^|]+?) \| ([^|]+?) \|", body, re.M)
        self.assertEqual(rows, [
            ("H1 接手时间", "≤ 5 分钟"),
            ("H2 已知错误重踩率", "相对 B 降低 ≥ 50%"),
            ("H3 资料 Top-5", "≥ 90%"),
            ("H4 实际复用率", "≥ 50%"),
            ("H5 未复核污染", "0 次"),
            ("H6 版本可追溯率", "100%"),
            ("H7 联合解题", "≥ 1 例"),
        ])
        attribution = body.partition("### 三路重放与工具归因三要素")[2].partition("\n## ")[0]
        self.assertIn("归因为 LAMPAS 增益须同时满足", attribution)
        self.assertIn("**①** 下游数学推导实际依赖可定位的新增成果", attribution)
        self.assertIn("**②** 三路通过且不能低成本替代", attribution)
        self.assertIn("**③** 帮助 C 解决同预算 A、B 都未完成的同一冻结题", attribution)
        review = body.partition("## 双盲双审与 Go / No-Go")[2]
        blind, _, decision = review.partition("**Go**")
        self.assertIn("两位独立非作者数学评审互盲", blind)
        self.assertIn("第三名独立评审盲裁", blind)
        go, _, stop = decision.partition("**No-Go**")
        for clause in ("要求 H1–H7 全过", "至少一个联合案例过三要素",
                       "H1、H2、H4 逐题 C 对 B 分别在更低、更低、更高方向显著占优",
                       "Holm 法控制总水平 0.05", "C 不高于 B 的 1.20 倍",
                       "B 无解或成本缺测则暂不扩大", "通过后才评估 D 与扩大集群"):
            self.assertIn(clause, go)
        self.assertIn("其余情况停扩", stop)
        self.assertIn("不追加决策引擎", stop)

    def test_weakened_scoring_policy_is_rejected(self):
        body = read(MATRIX)
        self.assert_scoring_policy(body)
        for original, weaker in [
            ("≤ 5 分钟", "≤ 15 分钟"), ("相对 B 降低 ≥ 50%", "相对 B 降低 ≥ 5%"),
            ("≥ 90%", "≥ 80%"), ("实际复用率 | ≥ 50%", "实际复用率 | ≥ 20%"),
            ("污染 | 0 次", "污染 | 1 次"), ("追溯率 | 100%", "追溯率 | 90%"),
            ("≥ 1 例", "≥ 0 例"), ("须同时满足", "满足其一"),
            ("实际依赖", "提及"), ("不能低成本替代", "能低成本替代"),
            ("A、B 都未完成", "A 未完成"), ("H1–H7 全过", "仅 H1 通过"),
            ("过三要素", "免归因"), ("显著占优", "持平"), ("1.20 倍", "2 倍"),
            ("其余情况停扩", "其余情况扩大"), ("第三名独立评审盲裁", "作者裁定"),
            (body[body.index("## 双盲双审与 Go / No-Go"):], ""),
        ]:
            with self.subTest(mutation=original[:30]):
                mutated = body.replace(original, weaker)
                self.assertNotEqual(mutated, body)
                with self.assertRaises(AssertionError):
                    self.assert_scoring_policy(mutated)

    def test_issue_plan_guards_every_write(self):
        script = read(PLAN).split("```bash\n", 1)[1].split("```", 1)[0]
        self.assertIn('[85]="CLOSED ', script)
        self.assertIn('--json number,state,updatedAt,title,body', script)
        self.assertIn('> "$backup/$id.json"', script)
        writes = re.findall(r"(?m)^ *(?:gh issue) (close|edit|comment) (\d+) ", script)
        self.assertEqual(writes, [
            ("close", "95"), ("close", "62"), ("close", "59"), ("close", "11"),
            ("edit", "38"), ("edit", "36"), ("edit", "40"), ("comment", "102"),
        ])
        for op, number in writes:
            self.assertRegex(script, rf"check_issue {number}\n *gh issue {op} {number} ")


if __name__ == "__main__":
    unittest.main()
