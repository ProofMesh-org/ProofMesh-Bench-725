"""P0-2 annotations, report gate and live checks against the default Atlas index."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if os.environ.get("PM1227_KB_V3_ROOT", "").strip():
    KB = Path(os.environ["PM1227_KB_V3_ROOT"])
elif os.environ.get("PM1227_KB_REPO_DIR", "").strip():
    KB = Path(os.environ["PM1227_KB_REPO_DIR"]) / "kb" / "v3"
elif (ROOT / "external_kb" / "kb" / "v3").is_dir():
    KB = ROOT / "external_kb" / "kb" / "v3"
else:
    KB = ROOT / "kb" / "v3"
SUITE = ROOT / "benchmarks" / "retrieval_v3_eval.json"
sys.path.insert(0, str(ROOT / "contracts" / "bench-1227"))

from atlas_client import ResidentAtlasClient, detect_pm_atlas_bin  # noqa: E402

DOMAINS = {"pointwise": "every-even-integer", "average": "average-over-even"}
DOWNSTREAM = {"tool-window-coverage", "exp-short-window-dominance"}
FORBIDDEN = re.compile(
    r"atg|openai[\s./_\\-]*math|family[\s./_#-]*38[2-6](?!\d)|fuzeyam", re.IGNORECASE
)


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def check_report(report: dict) -> None:
    """Also used by v3-core. Do not trust the CLI exit status or vacuous 0/0 rates."""
    cases = read(SUITE)["queries"]
    zeros = sum(q.get("expect_zero_hits", False) for q in cases)
    hits = len(cases) - zeros
    rechecks = sum("expect_needs_recheck_id" in q for q in cases)
    if min(hits, zeros, rechecks) <= 0:
        raise AssertionError("empty retrieval evaluation group")
    expected = {
        "passed": True, "top5_target": 0.90, "total_cases": len(cases),
        "hit_cases": hits, "conditionality_mislabel_count": 0,
        "zero_hit_cases": zeros, "zero_hit_passed": zeros, "zero_hit_accuracy": 1.0,
        "recheck_propagation_cases": rechecks, "recheck_propagation_passed": rechecks,
    }
    for field, value in expected.items():
        actual = report.get(field)
        if type(actual) is not type(value) or actual != value:
            raise AssertionError(f"{field} expected {value!r}, got {actual!r}")
    passed, rate = report.get("hit_passed"), report.get("top5_hit_rate")
    if type(passed) is not int or not 0.90 <= passed / hits <= 1:
        raise AssertionError(f"hit_passed out of range: {passed!r}/{hits}")
    # Atlas rounds the displayed rate to four decimal places.
    if type(rate) is not float or not 0.90 <= rate <= 1 or not math.isclose(rate, passed / hits, abs_tol=5.01e-5):
        raise AssertionError(f"top5_hit_rate inconsistent with {passed}/{hits}: {rate!r}")
    elapsed = report.get("real_file_refresh_e2e_ms")
    if type(elapsed) is not int or not 0 <= elapsed <= 60_000:
        raise AssertionError(f"real_file_refresh_e2e_ms missing or out of range: {elapsed!r}")


class RetrievalAnnotations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suite = read(SUITE)
        cls.cases = cls.suite["queries"]
        cls.docs = {p.stem: read(p) for p in KB.glob("*/*.json")}

    def test_schema_and_research_coverage(self):
        self.assertEqual(set(self.suite), {"top5_target", "queries"})
        self.assertEqual(self.suite["top5_target"], 0.90)
        self.assertIsInstance(self.cases, list)
        self.assertTrue(35 <= len(self.cases) <= 42)
        self.assertEqual(len({q["id"] for q in self.cases}), len(self.cases))
        groups = Counter()
        stale = set()
        for case in self.cases:
            with self.subTest(case=case["id"]):
                group = case["id"].rsplit("-", 1)[0]
                groups[group] += 1
                fields = {"id", "query"}
                if group == "strict":
                    fields.add("unconditional_only")
                    self.assertIs(case["unconditional_only"], True)
                if group == "outside" or (group == "strict" and "expect_zero_hits" in case):
                    fields.add("expect_zero_hits")
                    self.assertIs(case["expect_zero_hits"], True)
                else:
                    fields.add("expected_ids")
                    self.assertIsInstance(case["expected_ids"], list)
                    self.assertEqual(len(case["expected_ids"]), 1)
                    target = case["expected_ids"][0]
                    self.assertIn(target, self.docs)
                    doc = self.docs[target]
                    self.assertEqual(doc["id"], target)
                    if group in DOMAINS:
                        self.assertEqual(doc["quantifier_domain"], DOMAINS[group])
                    if group == "strict":
                        self.assertEqual((doc["conditionality"], doc["trust_state"], doc["assumptions"]),
                                         ("unconditional", "verified", []))
                    if group == "recheck":
                        fields.add("expect_needs_recheck_id")
                        self.assertEqual(case["expect_needs_recheck_id"], target)
                        stale.add(target)
                # No unscored questions, alternate spellings of flags or hidden filters.
                self.assertEqual(set(case), fields)
        self.assertEqual(set(groups), {"sieve", "dead-end", "strict", "recheck", "outside", *DOMAINS})
        self.assertTrue(8 <= groups["sieve"] <= 10)
        self.assertTrue(6 <= groups["average"] + groups["pointwise"] <= 7)
        self.assertTrue(6 <= groups["strict"] <= 7)
        self.assertTrue(6 <= groups["dead-end"] <= 7)
        self.assertTrue(4 <= groups["recheck"] <= 5)
        self.assertTrue(6 <= groups["outside"] <= 8)
        self.assertEqual(stale, DOWNSTREAM)

    def test_no_leaks_duplicate_queries_ids_or_titles(self):
        for text in (SUITE.read_text(encoding="utf-8"), json.dumps(self.suite, ensure_ascii=False)):
            self.assertNotRegex(unicodedata.normalize("NFKC", text), FORBIDDEN)
        labels = [s for doc in self.docs.values() for s in (doc["id"], doc["title"])]
        seen = set()
        for case in self.cases:
            with self.subTest(case=case["id"]):
                q = unicodedata.normalize("NFKC", case["query"]).casefold().strip()
                self.assertTrue(q)
                self.assertNotIn(q, seen)
                seen.add(q)
                for label in labels:
                    self.assertNotIn(unicodedata.normalize("NFKC", label).casefold(), q)
        self.assertTrue(any(re.search(r"[一-鿿]", q) and re.search("[a-z]", q) for q in seen))
        self.assertTrue(any(q.isascii() for q in seen))

    def test_report_rejects_failed_or_skipped_checks_even_with_success_status(self):
        zero = sum(q.get("expect_zero_hits", False) for q in self.cases)
        hits = len(self.cases) - zero
        stale = sum("expect_needs_recheck_id" in q for q in self.cases)
        good = {
            "total_cases": len(self.cases), "hit_cases": hits, "hit_passed": hits,
            "top5_target": 0.90, "top5_hit_rate": 1.0, "conditionality_mislabel_count": 0,
            "zero_hit_cases": zero, "zero_hit_passed": zero, "zero_hit_accuracy": 1.0,
            "recheck_propagation_cases": stale, "recheck_propagation_passed": stale,
            "real_file_refresh_e2e_ms": 60_000, "passed": True,
        }
        check_report(good)
        for change in (
            {"top5_hit_rate": 0.8999}, {"top5_target": 0.50}, {"hit_passed": 0},
            {"conditionality_mislabel_count": 1}, {"zero_hit_accuracy": 0.99},
            {"zero_hit_cases": 0, "zero_hit_passed": 0},
            {"recheck_propagation_passed": stale - 1},
            {"recheck_propagation_cases": 0, "recheck_propagation_passed": 0},
            {"real_file_refresh_e2e_ms": None}, {"real_file_refresh_e2e_ms": 60_001},
            {"real_file_refresh_e2e_ms": False}, {"passed": False},
        ):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                check_report({**good, **change})


class LiveRetrieval(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = detect_pm_atlas_bin()
        if not cls.binary:
            raise unittest.SkipTest("pm-atlas unavailable (set PM_ATLAS_BIN or PATH)")
        cls.cases = read(SUITE)["queries"]

    def evaluate(self, path):
        return subprocess.run(
            [str(self.binary), "eval-retrieval", "--kb-root", str(KB), "--eval", str(path)],
            cwd=ROOT, text=True, encoding="utf-8", capture_output=True, timeout=90,
        )

    def test_live_gate(self):
        proc = self.evaluate(SUITE.relative_to(ROOT))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        check_report(json.loads(proc.stdout))

    def test_short_queries_and_paraphrases(self):
        positive = {
            "Selberg 筛法": "ref-selberg-linear-sieve",
            "Selberg seive": "ref-selberg-linear-sieve",
            "Selberg siev": "ref-selberg-linear-sieve",
            "Chen swtiching": "bar-chen-switching",
            "Parseval 公式": "lemma-parseval-four",
            "小弧上的Parseval": "bar-minor-arc-l2",
            "筛权法": "lemma-mobius-sieve-bounds",
            "Which reference bounds the Goldbach exceptional set by saving a power of X?":
                "ref-goldbach-exceptions",
            "If a symmetry preserves the weight but changes the factor count by one, "
            "why must the two weighted moments agree?": "lemma-liouville-paired-moments",
        }
        with ResidentAtlasClient(atlas_bin=self.binary, kb_roots=[KB]) as atlas:
            for query, target in positive.items():
                with self.subTest(query=query):
                    hits = atlas.query(query, limit=5)["hits"]
                    self.assertIn(target, [h["doc_id"] for h in hits])
            for query in ("Hodge conjecture", "BSD rank parity for elliptic curves", "Navier–Stokes",
                          "quantum parity check", "How do I check quantum parity?",
                          "What is the parity of elliptic curves?", "What is the parity of knots?", "∯"):
                with self.subTest(query=query):
                    result = atlas.query(query)
                    self.assertEqual(result["retrieval_status"], "zero_direct_hits")
                    self.assertEqual(result["hits"], [])

    def test_math_formatting_preserves_rankings(self):
        with ResidentAtlasClient(atlas_bin=self.binary, kb_roots=[KB]) as atlas:
            def top(query):
                return [h["doc_id"] for h in atlas.query(query, limit=5)["hits"]]

            for canonical, variants in (
                ("M_2", ("M_2<2", "M₂ < 2", "$M_{2}<2$", "M _ 2")),
                ("f(2)=0", ("f(2) = 0", "$f(2)= 0$")),
                ("L²", ("$L^2$", "L^{2}", "(L^2)")),
                ("Λ(1±λ)", ("Λ(1 ± λ)",)),
                ("1+2", ("1 + 2",)),
            ):
                expected = top(canonical)
                self.assertTrue(expected)
                for variant in variants:
                    with self.subTest(query=variant):
                        self.assertEqual(top(variant), expected)

    def test_refresh_rechecks_same_size_same_timestamp_edits(self):
        source = KB / "lemmas" / "lemma-parseval-four.json"
        original = source.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / source.name
            pinned_ns = 1_700_000_000_100_000_000

            def write(data, stamp):
                self.assertEqual(len(data), len(original))
                path.write_bytes(data)
                os.utime(path, ns=(stamp, stamp))
                return hashlib.sha256(data).hexdigest()

            old_hash = write(original, pinned_ns)
            with ResidentAtlasClient(atlas_bin=self.binary, kb_roots=[tmp], include_ledger=False) as atlas:
                generation = atlas.stats()["stats"]["generation"]
                strict = atlas.query("Parseval", unconditional_only=True)
                self.assertEqual(strict["hits"][0]["sha256"], old_hash)
                for state, stamp in (("reviewed", pinned_ns), ("refuted", pinned_ns + 800_000_000)):
                    with self.subTest(state=state):
                        replacement = f'"trust_state": "{state}"'.encode()
                        field = b'"trust_state": "verified"'
                        digest = write(original.replace(field, replacement.ljust(len(field))), stamp)
                        self.assertNotEqual(digest, old_hash)
                        generation += 1
                        self.assertEqual(atlas.refresh()["stats"]["generation"], generation)
                        self.assertEqual(atlas.query("Parseval", unconditional_only=True)["hits"], [])
                        hit, = atlas.query("Parseval")["hits"]
                        self.assertEqual((hit["trust_state"], hit["sha256"]), (state, digest))
                        self.assertEqual(hit["needs_recheck"], state == "refuted")
                        self.assertEqual(atlas.refresh()["stats"]["generation"], generation)

    def test_same_stat_refutation_moves_between_verified_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("lemma-a", "lemma-b"):
                (root / f"{name}.json").write_text(json.dumps({
                    "id": name, "kind": "lemma", "title": "Parseval",
                    "conditionality": "unconditional", "trust_state": "verified",
                }), encoding="utf-8")
            path = root / "objection.json"

            def retarget(name):
                path.write_text(json.dumps({
                    "id": "objection", "kind": "barrier", "trust_state": "reviewed", "refutes": [name],
                }), encoding="utf-8")
                os.utime(path, (1700000000, 1700000000))
                return path.stat().st_size

            size = retarget("lemma-a")
            with ResidentAtlasClient(atlas_bin=self.binary, kb_roots=[root], include_ledger=False) as atlas:
                def valid_ids():
                    return [h["doc_id"] for h in atlas.query("Parseval", unconditional_only=True)["hits"]]

                self.assertEqual(valid_ids(), ["lemma-b"])
                self.assertEqual(retarget("lemma-b"), size)
                self.assertTrue(atlas.refresh()["ok"])
                self.assertEqual(valid_ids(), ["lemma-a"])
                self.assertEqual(atlas.impact("lemma-a")["invalidated_by"], [])
                self.assertEqual(atlas.impact("lemma-b")["invalidated_by"], ["objection"])

    def test_standalone_eval_rejects_unscored_input(self):
        row = {"id": "silent", "query": "Goldbach"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid.json"
            for cases, reason in (
                ([], "at least one query"),
                ([row], "unscored"),
                ([self.cases[0], dict(row, expected_ids=[])], "unscored"),
                ([dict(row, expected_ids=[" "])], "blank"),
                ([dict(self.cases[0], expect_zero_hits=True)], "conflicting"),
            ):
                with self.subTest(cases=cases):
                    path.write_text(json.dumps({"queries": cases}), encoding="utf-8")
                    proc = self.evaluate(path)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn(reason, proc.stderr)

    def test_math_tokens_and_top5_boundary(self):
        # Isolate nine short lookups and a deliberate miss from the scored research suite.
        symbols = {
            "f(2)=0": "bar-linear-sieve-endpoint", "Λ(1±λ)": "bar-selberg-parity-switch",
            "1+1": "prob-goldbach-1plus1", "1+2": "route-chen-switching",
            "L^2": "bar-minor-arc-l2", "L²": "bar-minor-arc-l2",
            "M_2": "bar-maynard-tao-m2", "M₂": "bar-maynard-tao-m2",
            "小弧 Parseval": "bar-minor-arc-l2",
        }
        cases = [{"id": f"symbol-{i}", "query": query, "expected_ids": [target]}
                 for i, (query, target) in enumerate(symbols.items())]
        cases.extend([
            {"id": "miss", "query": "Chen switching", "expected_ids": ["lemma-parseval-four"]},
            {"id": "unknown-symbol", "query": "∯", "expect_zero_hits": True},
            {"id": "short-question", "query": "What is the Hodge conjecture?", "expect_zero_hits": True},
            {"id": "weak-overlap", "query": "BSD rank parity for elliptic curves", "expect_zero_hits": True},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "threshold.json"
            for target, expected in ((0.90, True), (0.91, False)):
                with self.subTest(target=target):
                    path.write_text(json.dumps({"queries": cases, "top5_target": target}), encoding="utf-8")
                    proc = self.evaluate(path)
                    report = json.loads(proc.stdout)
                    self.assertEqual(report["top5_hit_rate"], 0.90)
                    self.assertEqual(report["zero_hit_passed"], 3, report)
                    self.assertEqual(proc.returncode == 0, expected, proc.stderr)
                    self.assertIs(report["passed"], expected)
                    self.assertTrue(any(s.startswith("miss:") for s in report["failures"]))

    def test_scope_ranking_and_refutation_sources(self):
        with ResidentAtlasClient(atlas_bin=self.binary, kb_roots=[KB]) as atlas:
            for case in self.cases:
                group = case["id"].rsplit("-", 1)[0]
                if group not in DOMAINS and group != "recheck":
                    continue
                with self.subTest(case=case["id"]):
                    hits = atlas.query(case["query"], limit=5)["hits"]
                    target = case["expected_ids"][0]
                    rank = [h["doc_id"] for h in hits].index(target)
                    if group in DOMAINS:
                        domain = DOMAINS[group]
                        self.assertIn(domain, hits[0]["tags"])
                        for hit in hits[:rank + 1]:
                            self.assertFalse((set(DOMAINS.values()) - {domain}).intersection(hit["tags"]))
                    else:
                        self.assertTrue(hits[rank]["needs_recheck"])
                        self.assertEqual(set(hits[rank]["invalidated_by"]), {
                            "bar-trivial-short-sum", "cex-short-window-minor-arc", "route-naive-short-sum",
                        })

    def test_strict_filter_with_real_competing_hits(self):
        # Expose drafts explicitly and remove the top-five cap for this secondary check.
        with ResidentAtlasClient(atlas_bin=self.binary, kb_roots=[KB]) as atlas:
            for term in ("EH", "GEH", "GRH", "BFI", "短和"):
                with self.subTest(term=term):
                    raw = atlas.query(term, include_drafts=True, limit=50)["hits"]
                    strict = atlas.query(term, include_drafts=True, unconditional_only=True, limit=50)
                    if term == "短和":
                        self.assertTrue(any(h["trust_state"] == "draft" for h in raw))
                        self.assertTrue(any(h["trust_state"] == "refuted" for h in raw))
                        self.assertTrue(DOWNSTREAM <= {h["doc_id"] for h in raw if h["needs_recheck"]})
                        self.assertEqual([h["doc_id"] for h in strict["hits"]], ["lemma-short-window-bound"])
                    else:
                        self.assertTrue(any(h["kind"] == "conjecture" for h in raw))
                        self.assertEqual(strict["retrieval_status"], "zero_direct_hits")
                        self.assertEqual(strict["hits"], [])


if __name__ == "__main__":
    unittest.main()
