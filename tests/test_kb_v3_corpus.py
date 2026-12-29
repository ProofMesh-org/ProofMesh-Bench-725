"""Exercise the scientific seed corpus against the actual V3 readers and tools."""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from collections import Counter
from fractions import Fraction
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
KB_REPO_ROOT = KB.parents[1] if len(KB.parents) >= 2 and (KB.parents[1] / ".git").exists() else ROOT
MANIFEST = KB / "seed-v1.txt"
AUDIT = KB / "tools" / "audit_corpus.py"
sys.path.insert(0, str(ROOT / "contracts" / "bench-1227"))

import handoff  # noqa: E402
import verifier  # noqa: E402
from atlas_client import ResidentAtlasClient, detect_pm_atlas_bin  # noqa: E402

ROUTE = "route-naive-short-sum"
MASK = "tool-window-coverage"
EXPERIMENT = "exp-short-window-dominance"
REFUTERS = {"bar-trivial-short-sum", "cex-short-window-minor-arc"}
STALE = {ROUTE, MASK, EXPERIMENT}
FORBIDDEN = re.compile(
    r"atg|openai[\s./_\\-]*math|family[\s./_#-]*38[2-6](?!\d)|fuzeyam", re.IGNORECASE
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def seed_cards() -> dict[str, dict]:
    paths = [KB / name for name in MANIFEST.read_text(encoding="utf-8").splitlines()]
    return {p.stem: read(p) for p in paths}


def seed_snapshot(root: Path, docs: dict[str, dict]) -> None:
    """Give fixed Atlas expectations a closed graph, independent of relay traffic."""
    paths = [MANIFEST, KB / "README.md"]
    for key, d in docs.items():
        paths.append(KB / d["category"] / (key + ".json"))
        paths.extend(KB_REPO_ROOT / name for name in d.get("artifact_paths", []))
    for path in paths:
        target = root / path.resolve().relative_to(KB)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)


def run_audit(root: Path, *flags: str) -> subprocess.CompletedProcess:
    bootstrap = (
        "import runpy, sys; "
        f"sys.path.insert(0, {str(ROOT / 'contracts' / 'bench-1227')!r}); "
        f"sys.argv = [{str(AUDIT)!r}, '--root', {str(root)!r}, *{list(flags)!r}]; "
        f"runpy.run_path({str(AUDIT)!r}, run_name='__main__')"
    )
    return subprocess.run([sys.executable, "-I", "-B", "-c", bootstrap],
                          capture_output=True, text=True, encoding="utf-8", timeout=20)


def seed_metadata(d: dict) -> dict:
    return d["extra"] if d["kind"] == "handoff" else d


def is_prime(n: int) -> bool:
    return n >= 2 and all(n % d for d in range(2, math.isqrt(n) + 1))


def sieve_control(case: dict) -> tuple[Fraction, list[int], list[int]]:
    """Evaluate the finite lower bound and return every violating index and survivor."""
    n, z = case["N"], case["z"]
    if type(z) is not int or z <= math.isqrt(n):
        raise ValueError("expected a positive integer z > isqrt(N)")
    product = math.prod(p for p in range(2, z) if is_prime(p))
    complements = [n - p for p in range(2, n - 1) if is_prime(p)]
    margin = Fraction(0)
    weights = {}
    for key, value in case["coefficients"].items():
        d = int(key)
        if not 1 <= d <= case["D"] or product % d:
            raise ValueError("invalid sieve divisor")
        weights[d] = Fraction(value)
        main = case["Y"] * Fraction(case["densities"][key])
        error = Fraction(case["errors"][key])
        if abs(sum(m % d == 0 for m in complements) - main) > error:
            raise ValueError("incorrect remainder enclosure")
        margin += weights[d] * main - abs(weights[d]) * error
    violations = []
    for m in range(2, n + 1):
        weight = sum(c for d, c in weights.items() if m % d == 0)
        if weight > int(math.gcd(m, product) == 1):
            violations.append(m)
    return margin, violations, [m for m in complements if math.gcd(m, product) == 1]


def descendants(docs: dict[str, dict], root: str) -> set[str]:
    """Compute the closure independently of the RPC and the bundled audit."""
    seen = {root}
    while True:
        new = {k for k, d in docs.items() if seen.intersection(d["depends_on"] + d["derived_from"])}
        if new <= seen:
            return seen - {root}
        seen.update(new)


class CorpusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = seed_cards()
        cls.controls = cls.docs["prob-parity-wall-dag"]["controls"]

    def test_categories_domains_and_trust(self):
        counts = Counter(d["category"] for d in self.docs.values())
        domains = {seed_metadata(d)["quantifier_domain"] for d in self.docs.values()}
        self.assertEqual(set(counts), set(handoff.KB_CATEGORIES))
        self.assertEqual(len(self.docs), 55)
        self.assertCountEqual(MANIFEST.read_text(encoding="utf-8").splitlines(),
                              [f"{d['category']}/{key}.json" for key, d in self.docs.items()])
        self.assertEqual({d["status"] for d in self.docs.values() if d["kind"] == "route"},
                         {"open", "blocked", "proved", "refuted"})
        self.assertEqual(self.docs["route-chen-switching"]["target_status"],
                         {"1+2": "proved", "1+1": "blocked"})
        for key, d in self.docs.items():
            with self.subTest(entry=key):
                self.assertEqual(d["id"], key)
                self.assertRegex(key, handoff.ENTRY_ID_RE)
                self.assertEqual(d["kind"], d["category"].removesuffix("s"))
                self.assertTrue((KB / d["category"] / (key + ".json")).is_file())
                self.assertTrue(d["title"].strip())
                meta = seed_metadata(d)
                for field in ("summary", "statement", "quantifier_domain"):
                    self.assertTrue(meta[field].strip())
                self.assertEqual(domains.intersection(d["tags"]), {meta["quantifier_domain"]})
                self.assertTrue(d["evidence"])
                for field in ("evidence", "assumptions", "tags", "depends_on", "derived_from",
                              "refutes", "supersedes"):
                    self.assertIsInstance(d[field], list)
                    self.assertTrue(all(isinstance(s, str) and s.strip() for s in d[field]))
                self.assertIn(d["conditionality"], handoff.CONDITIONALITY_VALUES)
                self.assertIn(d["trust_state"], {"verified", "reviewed", "refuted"})
                self.assertEqual(d["verification_status"], d["trust_state"])
                self.assertNotIn("needs_recheck", d)
                self.assertNotIn("invalidated_by", d)
                if d["conditionality"] == "unconditional":
                    self.assertEqual(d["assumptions"], [])
                if d["kind"] == "conjecture":
                    self.assertEqual((d["conditionality"], d["trust_state"]), ("conditional", "reviewed"))
                    self.assertTrue(d["assumptions"])
                if d["kind"] in {"tool", "experiment"}:
                    self.assertEqual(d["conditionality"], "finite_numeric")
                if d["kind"] == "counterexample":
                    self.assertEqual(d["conditionality"], "counterexample")
                    self.assertTrue(d["target_claim"])
                if d["kind"] == "barrier":
                    self.assertTrue(d["assumptions"] and d["barriers"] and d["next_steps"])
                self.assertEqual(d["trust_state"] == "verified", d["kind"] == "lemma")
                self.assertEqual(d["trust_state"] == "refuted", key == ROUTE)

    @unittest.skipUnless((KB_REPO_ROOT / ".git").exists(), "source archive has no Git index")
    def test_no_git_tracked_drafts(self):
        tracked = subprocess.check_output(
            ["git", "ls-files", "-z", "--", "kb/v3/_drafts"], cwd=KB_REPO_ROOT, timeout=20
        )
        self.assertEqual(tracked, b"")

    def test_live_corpus(self):
        result = run_audit(KB)
        self.assertEqual(result.returncode, 0, result.stderr)
        counts = {cat: len(list((KB / cat).glob("*.json"))) for cat in handoff.KB_CATEGORIES}
        self.assertEqual(json.loads(result.stdout)["categories"], counts)

    def test_exclusions_and_utf8_lf(self):
        for path in KB.rglob("*"):
            if handoff.DRAFTS_DIRNAME in path.relative_to(KB).parts:
                continue
            with self.subTest(file=path):
                self.assertFalse(path.is_symlink())
                name = path.relative_to(KB).as_posix()
                self.assertNotRegex(unicodedata.normalize("NFKC", name), FORBIDDEN)
                if path.is_file():
                    data = path.read_bytes()
                    self.assertNotIn(b"\r", data)
                    self.assertNotRegex(unicodedata.normalize("NFKC", data.decode("utf-8")), FORBIDDEN)
                    if path.suffix == ".json":
                        self.assertLessEqual(len(data), handoff.MAX_DELIVERY_CONTENT_BYTES)
                        self.assertNotRegex(json.dumps(read(path), ensure_ascii=False), FORBIDDEN)

    def test_stage_handoffs_round_trip(self):
        parents = []
        for stage in range(3):
            key = f"handoff-stage-{stage}-to-{stage+1}"
            d = self.docs[key]
            extra = d["extra"]
            self.assertEqual((extra["from_stage"], extra["to_stage"]), (stage, stage + 1))
            self.assertEqual(extra["summary"], d["findings"])
            self.assertEqual(extra["statement"], d["goal"])
            self.assertEqual(d["schema"], handoff.HANDOFF_SCHEMA)
            self.assertEqual(d["trust_state"], "reviewed")
            self.assertEqual(d["parent_ids"], parents)
            self.assertEqual(d["derived_from"], parents)
            self.assertEqual(handoff.handoff_from_dict(d).trust_state, "draft")
            restored = handoff.handoff_from_dict(d, allow_trusted_state=True).to_dict(entry_id=key)
            self.assertEqual(restored, d)
            parents = [key]

    def test_audit_rejects_damaged_graph_and_receipts(self):
        # The audit must fail before executing any program from a damaged snapshot.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "v3"
            seed_snapshot(root, self.docs)
            damaged = [
                (MASK, {"derived_from": [EXPERIMENT]}, "cycle"),
                (EXPERIMENT, {"depends_on": ["unknown-id"]}, "invalid depends_on"),
                (EXPERIMENT, {"artifact_hashes": {}}, "hash mismatch"),
                ("lemma-parseval-four", {"depends_on": [ROUTE]}, "stale proof"),
            ]
            for key, changes, message in damaged:
                with self.subTest(entry=key, problem=message):
                    doc = self.docs[key]
                    path = root / doc["category"] / (key + ".json")
                    path.write_text(json.dumps({**doc, **changes}), encoding="utf-8")
                    result = run_audit(root)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr.lower())
                    shutil.copyfile(KB / path.relative_to(root), path)

    def test_bound_lean_receipts_even_without_compiler(self):
        sources = set()
        for key, d in self.docs.items():
            if d["kind"] != "lemma":
                continue
            with self.subTest(entry=key):
                self.assertEqual((d["conditionality"], d["assumptions"]), ("unconditional", []))
                r = d["lean_verification"]
                self.assertEqual(r["lean_version"], "4.36.0")
                self.assertEqual((r["status"], r["exit_code"]), ("kernel_checked", 0))
                self.assertTrue(set(r["axioms"]) <= handoff.STANDARD_LEAN_AXIOMS)
                name = r["source_path"]
                path = KB_REPO_ROOT / name
                self.assertEqual(path.parent, KB / "lemmas" / "lean")
                self.assertNotIn(path, sources)
                sources.add(path)
                self.assertEqual(r["source_sha256"], sha(path.read_bytes()))
                self.assertEqual(d["artifact_paths"], [name])
                self.assertEqual(d["artifact_hashes"], {name: r["source_sha256"]})
                source = path.read_text(encoding="utf-8")
                self.assertNotRegex(source, r"\b(sorry|admit|axiom|native_decide|unsafe)\b")
                self.assertRegex(source, r"\btheorem\s+" + re.escape(r["declaration"].split(".")[-1]) + r"\b")
        self.assertEqual(len(sources), 8)

    def test_real_lean_436_kernel_and_standard_axioms(self):
        cmd = verifier.detect_lean_command()
        if cmd is None or not shutil.which(cmd[0]):
            self.skipTest("Lean executable unavailable")
        cli = [x for x in cmd if x != "--stdin"]
        version = subprocess.check_output([*cli, "--version"], text=True, timeout=20)
        self.assertIn("Lean (version 4.36.0,", version)
        for key, d in self.docs.items():
            if d["trust_state"] != "verified":
                continue
            with self.subTest(entry=key):
                r = d["lean_verification"]
                self.assertIn(r["lean_commit"], version)
                path = KB_REPO_ROOT / r["source_path"]
                direct = subprocess.run([*cli, str(path)], text=True, capture_output=True, timeout=180)
                self.assertEqual(direct.returncode, 0, direct.stdout + direct.stderr)
                result = verifier.verify_lean_source(path.read_text(encoding="utf-8"),
                                                     declaration=r["declaration"], command=cmd)
                self.assertEqual(result["status"], "kernel_checked", result)
                for field in ("exit_code", "axioms", "stdout", "stderr", "declaration"):
                    self.assertEqual(result[field], r[field])

    def test_replay_all_python_artifacts(self):
        sources = set()
        for key, d in self.docs.items():
            if d["kind"] not in {"experiment", "tool"}:
                continue
            with self.subTest(entry=key):
                name, = d["artifact_paths"]
                path = KB_REPO_ROOT / name
                self.assertEqual(path.parent, KB / d["category"])
                self.assertNotIn(path, sources)
                sources.add(path)
                self.assertEqual(d["artifact_hashes"], {name: sha(path.read_bytes())})
                run = d["execution"]
                flags = ["--seed-only"] if path == AUDIT else []
                self.assertEqual(run["command"], ["python3", "-I", "-B", name, *flags])
                result = subprocess.run([sys.executable, "-I", "-B", name, *flags], cwd=KB_REPO_ROOT,
                                        capture_output=True, timeout=60)
                self.assertEqual((result.returncode, result.stderr), (0, b""))
                self.assertEqual(run["exit_code"], 0)
                out = result.stdout.replace(b"\r\n", b"\n")
                self.assertEqual(sha(out), run["stdout_sha256"])
                self.assertEqual(out.decode("utf-8"), run["stdout"])
                self.assertTrue(json.loads(out))
        self.assertEqual(len(sources), 8)

    def test_frozen_sieve_rejects_positive_but_invalid_weight(self):
        dag = self.docs["prob-parity-wall-dag"]
        self.assertEqual(dag["root_problem"], "prob-goldbach-1plus1")
        self.assertEqual(dag["subgoals"], dag["depends_on"])
        self.assertCountEqual(self.controls, dag["subgoals"])
        self.assertTrue(all(self.docs[k]["status"] == "frozen" for k in self.controls))
        key = "prob-sieve-weight-positivity-boundary"
        for card in (dag, self.docs[key]):
            self.assertIn("positive integer z > isqrt(N)", card["statement"])
            self.assertIn("positive integer z > isqrt(N)", card["acceptance_test"])
        case = self.controls[key]
        self.assertEqual((case["N"], case["z"], case["D"]), (10, 4, 1))
        self.assertEqual(case["rejected_z"], -4)
        for z in (case["rejected_z"], 0, math.isqrt(case["N"]), 4.0):
            with self.subTest(z=z), self.assertRaisesRegex(ValueError, "positive integer"):
                sieve_control({**case, "z": z})
        margin, violations, _ = sieve_control(case)
        self.assertEqual(margin, case["expected_margin"])
        self.assertGreater(margin, 0)
        self.assertEqual(violations, [2, 3, 4, 6, 8, 9, 10])
        self.assertIn(case["violating_complement"], violations)

    def test_mobius_positive_control(self):
        case = self.controls["prob-sieve-weight-positivity-boundary"]["positive_control"]
        self.assertEqual((case["N"], case["z"], case["D"]), (10, 4, 6))
        self.assertEqual(case["coefficients"], {"1": 1, "2": -1, "3": -1, "6": 1})
        margin, violations, survivors = sieve_control(case)
        self.assertEqual((margin, violations, survivors), (2, [], [7, 5]))
        self.assertEqual((case["expected_margin"], case["survivors"]), (margin, survivors))
        self.assertTrue(all(map(is_prime, survivors)))

    def test_linear_route_restricted_support_and_endpoint(self):
        route = self.docs["route-linear-selberg"]
        self.assertIn("z>√(3N/4)", route["statement"])
        self.assertIn("θ=1", route["barriers"])
        product = math.prod(p for p in range(2, 9) if is_prime(p))
        complements = [100 - p for p in range(25, 51) if is_prime(p)]
        self.assertEqual([m for m in complements if math.gcd(m, product) == 1], [71, 59, 53])

        def lower(s):
            self.assertLessEqual(s, 4)
            return 0 if s <= 2 else 2 * math.exp(0.5772156649015329) * math.log(s - 1) / s

        # At z=0.9√N the endpoint coefficient decreases towards zero from above.
        ratios = []
        for n, z in ((100, 9), (10000, 90), (1000000, 900)):
            self.assertLess(3 * n // 4, z*z)
            self.assertLess(z*z, n)
            ratios.append(math.log(n) / math.log(z))
        self.assertAlmostEqual(lower(ratios[0]), 0.155645, places=6)
        self.assertTrue(lower(ratios[0]) > lower(ratios[1]) > lower(ratios[2]) > 0)
        self.assertGreater(lower(0.98 * ratios[0]), 0)
        self.assertEqual(lower(0.98 * ratios[-1]), 0)

    def test_exact_controls_and_sieve_enclosures(self):
        def output(key):
            return json.loads(self.docs[key]["execution"]["stdout"])

        probe = output("exp-selberg-parity-moments")
        case = self.controls["prob-bilinear-type-i-ii-parity-break"]
        self.assertEqual(probe["level"], case["level"])
        self.assertEqual(probe["tested_coordinates"], case["expected_matches"])
        self.assertEqual(case["expected_matches"], case["level"] + (case["level"] - 1) * case["modulus"])
        self.assertEqual(probe["plus_prime_log_bases"], [])
        self.assertEqual(probe["minus_prime_log_bases"], [13, 19, 31])
        n = math.prod(case["separating_pair"])
        self.assertEqual(n, case["log_prime"] ** 2)
        self.assertIn(n, probe["plus_support"])
        self.assertNotIn(n, probe["minus_support"])
        self.assertEqual(probe["separating_log3_coefficients"], [case["expected_difference"], 0])
        grid = output("exp-linear-sieve-enclosures")
        scale = grid["denominator"]
        for row in grid["intervals"]:
            s = row["s_times_two"] / 2
            c = 2 * math.exp(0.5772156649015329) / s
            if s <= 3:
                self.assertTrue(row["F"][0] <= c * scale <= row["F"][1])
            if s <= 2:
                self.assertEqual(row["f"], [0, 0])
            elif s <= 4:
                self.assertTrue(row["f"][0] <= c * math.log(s - 1) * scale <= row["f"][1])
        self.assertIn(4, [r["s_times_two"] for r in grid["intervals"]])
        self.assertEqual(output(MASK)[-1]["uncovered"], 998197)
        self.assertEqual(output(EXPERIMENT)[-1]["interval"], [100, 1000])
        # Independently exhaust the four-mode box in the frozen problem tree.
        four = self.controls["prob-minor-arc-l2-obstruction"]
        lo, hi = four["box"]
        self.assertEqual((hi - lo + 1)**4, four["tuples"])
        self.assertEqual(four["modes"], [1, 3])
        saturated = []
        for a, b, c, d in itertools.product(range(lo, hi + 1), repeat=4):
            z = a + 1j*b - c - 1j*d
            energy = 2 * (z * z.conjugate()).real
            contribution = 2 * (z * z).real
            self.assertLessEqual(abs(contribution), energy * four["expected_max_ratio"])
            if energy > 0 and contribution == energy:
                saturated.append([a, b, c, d])
        self.assertEqual(four["expected_max_ratio"], 1)
        self.assertIn(four["equality_witness"], saturated)

    def test_independent_goldbach_enumeration(self):
        record = json.loads(self.docs["exp-goldbach-counts"]["execution"]["stdout"])
        limit = record["cutoff"]
        self.assertEqual(limit, 20000)
        case = self.controls["prob-pointwise-vs-average-gap"]
        self.assertEqual(case["even_range"], [4, limit])
        # Trial division and pair enumeration are independent of the sieve/half-range code.
        primes = [n for n in range(2, limit) if is_prime(n)]
        counts = [0] * (limit + 1)
        for p in primes:
            for q in primes:
                if p + q > limit:
                    break
                counts[p + q] += 1
        evens = counts[4::2]
        self.assertEqual((len(evens), evens.count(0)), (case["expected_targets"], case["expected_failures"]))
        self.assertEqual((len(evens), evens.count(0), sum(evens)), (9999, 0, 2874433))
        self.assertEqual((record["even_targets"], record["missing"], record["ordered_total"]),
                         (len(evens), evens.count(0), sum(evens)))
        for row in record["sample"]:
            self.assertEqual(counts[row["N"]], row["R"])


class AtlasCorpusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = seed_cards()
        cls.binary = detect_pm_atlas_bin()
        if not cls.binary:
            raise FileNotFoundError("Set PM_ATLAS_BIN to the PR #106 pm-atlas binary")
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.seed_root = Path(tmp.name) / "v3"
        seed_snapshot(cls.seed_root, cls.docs)

    def test_stdio_status_refresh_and_query_all_entries(self):
        kinds = {d["kind"] for d in self.docs.values()}
        queries = [{"op": "status"}, {"op": "stats"}, {"op": "refresh"}]
        # The resident caps each response at 50. Query by kind to include the whole corpus.
        queries.extend({"op": "query", "params": {"kind": k, "slot": "kb-v3", "limit": 50}}
                       for k in sorted(kinds))
        raw = "".join(json.dumps(q) + "\n" for q in queries)
        proc = subprocess.run([str(self.binary), "serve", "--kb-root", str(self.seed_root), "--stdio"],
                              input=raw, capture_output=True, text=True, encoding="utf-8",
                              timeout=60, check=True)
        responses = [json.loads(s) for s in proc.stdout.splitlines()]
        self.assertEqual(len(responses), len(queries))
        status, stats, refresh, *results = responses
        # PR #106 calls this RPC "stats". Fail on any other error from "status".
        if not status["ok"]:
            self.assertEqual(status["error"], "unknown op: status")
        for response in [stats, refresh, *results]:
            self.assertTrue(response["ok"], response)
        self.assertEqual(stats["stats"]["kb_doc_count"], len(self.docs) + 1)  # README.md
        self.assertEqual(refresh["stats"]["generation"], stats["stats"]["generation"])
        self.assertLess(refresh["stats"]["last_refresh_ms"], 60000)
        hits = [hit for r in results for hit in r["hits"]]
        self.assertCountEqual([h["doc_id"] for h in hits], list(self.docs))
        for hit in hits:
            key = hit["doc_id"]
            with self.subTest(entry=key):
                d = self.docs[key]
                self.assertEqual(hit["summary"], seed_metadata(d)["summary"])
                for field in ("kind", "title", "trust_state", "verification_status",
                              "conditionality", "assumptions", "tags"):
                    self.assertEqual(hit[field], d[field])
                self.assertEqual(hit["source_path"], f"{d['category']}/{key}.json")
                self.assertEqual(hit["sha256"], sha((KB / hit["source_path"]).read_bytes()))
                self.assertEqual(hit["needs_recheck"], key in STALE)
                self.assertFalse(hit["has_sorry"])
                self.assertEqual(set(hit["invalidated_by"]), REFUTERS | {ROUTE} if key in STALE else set())
                neighbors = {(n["relation"], n["doc_id"]) for n in hit["neighbors"]}
                for relation in ("depends_on", "derived_from", "refutes", "supersedes"):
                    for parent in d[relation]:
                        self.assertIn((relation, parent), neighbors)

    def test_impact_whole_graph_and_strict_retrieval(self):
        with ResidentAtlasClient(atlas_bin=self.binary, kb_roots=[self.seed_root], include_ledger=False) as atlas:
            self.assertTrue(atlas.ping()["ok"])
            actual = atlas.query("", unconditional_only=True, limit=50)
            self.assertEqual({h["doc_id"] for h in actual["hits"]},
                             {key for key, d in self.docs.items() if d["kind"] == "lemma"})
            self.assertFalse(any(h["needs_recheck"] or h["assumptions"] for h in actual["hits"]))
            self.assertEqual(atlas.query("小弧 Parseval", kind="barrier")["hits"][0]["doc_id"],
                             "bar-minor-arc-l2")
            for scope in ("average-over-even", "every-even-integer", "finite-even-range"):
                expected_scope = {k for k, d in self.docs.items() if seed_metadata(d)["quantifier_domain"] == scope}
                self.assertTrue(expected_scope)
                hits = atlas.query("", tag=scope, limit=50)["hits"]
                self.assertEqual({h["doc_id"] for h in hits}, expected_scope)
            self.assertEqual({k for k, d in self.docs.items() if ROUTE in d["refutes"]}, REFUTERS)
            self.assertEqual(descendants(self.docs, ROUTE), {MASK, EXPERIMENT})
            for key in self.docs:
                with self.subTest(entry=key):
                    result = atlas.impact(key)
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["needs_recheck"], key in STALE)
                    expected = descendants(self.docs, key)
                    self.assertEqual(result["impacted_count"], len(expected))
                    self.assertEqual({r["doc_id"] for r in result["impacted"]}, expected)
                    for row in result["impacted"]:
                        self.assertEqual(row["needs_recheck"], row["doc_id"] in STALE)
                        if row["needs_recheck"]:
                            self.assertEqual(set(row["invalidated_by"]), REFUTERS | {ROUTE})

    def test_draft_to_non_author_promotion_preserves_seed_replay(self):
        key = "Relay_4.1"
        parent = "exp-goldbach-counts"
        item = handoff.ResearchHandoff(
            goal="Check the ordered count at 10", findings="R(10)=3", assumptions=[],
            evidence=["3+7, 5+5, 7+3"], barriers="Finite example only",
            next_steps=["Check 12."], depends_on=[parent], tags=["relay-count"],
            conditionality="finite_numeric", author_id="explorer",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "v3"
            shutil.copytree(self.seed_root, root)
            draft = item.save_draft(root, key)
            self.assertEqual(read(draft)["trust_state"], "draft")
            # A partially written draft and unpublished code must also be invisible.
            (draft.parent / "partial.json").write_text("{", encoding="utf-8")
            (draft.parent / "probe.py").write_text("raise RuntimeError", encoding="utf-8")
            baseline = run_audit(root)
            self.assertEqual(baseline.returncode, 0, baseline.stderr)
            receipt = self.docs["tool-corpus-audit"]["execution"]
            self.assertEqual(sha(baseline.stdout.encode()), receipt["stdout_sha256"])
            with ResidentAtlasClient(atlas_bin=self.binary, kb_roots=[root], include_ledger=False) as atlas:
                self.assertEqual(atlas.query("", tag="relay-count", include_drafts=True)["hits"], [])
                with self.assertRaises(ValueError):
                    handoff.promote_draft_to_kb_v3(root, key, decision="accepted",
                                                   author_id="explorer", reviewer_id="explorer")
                promoted = handoff.promote_draft_to_kb_v3(
                    root, key, decision="accepted", reviewer_id="refuter", author_id="explorer"
                )
                self.assertFalse(draft.exists())
                doc = read(promoted)
                self.assertNotIn("quantifier_domain", doc)
                self.assertNotIn("extra", doc)
                self.assertTrue(atlas.refresh()["ok"])
                hit, = atlas.query("", tag="relay-count")["hits"]
                self.assertEqual((hit["doc_id"], hit["summary"], hit["trust_state"]),
                                 (key, item.findings, "reviewed"))
                self.assertEqual(hit["sha256"], sha(promoted.read_bytes()))
                self.assertIn(key, {row["doc_id"] for row in atlas.impact(parent)["impacted"]})

            live = run_audit(root)
            self.assertEqual(live.returncode, 0, live.stderr)
            before, after = json.loads(baseline.stdout), json.loads(live.stdout)
            self.assertEqual(after["documents"], before["documents"] + 1)
            self.assertEqual(after["edges"], before["edges"] + 1)
            seed = run_audit(root, "--seed-only")
            self.assertEqual(seed.returncode, 0, seed.stderr)
            self.assertEqual(seed.stdout, receipt["stdout"])
            for changes in ({"goal": ""}, {"schema": "wrong"},
                            {"review": {**doc["review"], "reviewer_id": "explorer"}}):
                with self.subTest(changes=changes):
                    promoted.write_text(json.dumps({**doc, **changes}), encoding="utf-8")
                    self.assertNotEqual(run_audit(root).returncode, 0)

    def test_refresh_each_refutation_without_a_refuted_seed(self):
        # In a disposable copy only, neutralize the route's own seed. Rely on each
        # incoming edge separately, so a broken refutes implementation cannot hide
        # behind the route's explicit trust state. Also check removal of stale flags.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "v3"
            shutil.copytree(self.seed_root, root)

            def write_copy(key, **changes):
                doc = {**self.docs[key], **changes}
                path = root / doc["category"] / (key + ".json")
                path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

            write_copy(ROUTE, trust_state="reviewed", verification_status="reviewed",
                       conditionality="conditional", status="open", route_status="open")
            for key in REFUTERS:
                write_copy(key, refutes=[])
            with ResidentAtlasClient(atlas_bin=self.binary, kb_roots=[root], include_ledger=False) as atlas:
                self.assertFalse(atlas.impact(ROUTE)["needs_recheck"])
                generation = atlas.stats()["stats"]["generation"]
                for refuter in sorted(REFUTERS):
                    for enabled in (True, False):
                        write_copy(refuter, refutes=[ROUTE] if enabled else [])
                        start = time.monotonic()
                        response = atlas.refresh()
                        self.assertLess(time.monotonic() - start, 60)
                        self.assertTrue(response["ok"])
                        self.assertLess(response["stats"]["last_refresh_ms"], 60000)
                        self.assertGreater(response["stats"]["generation"], generation)
                        generation = response["stats"]["generation"]
                        result = atlas.impact(ROUTE)
                        self.assertEqual({r["doc_id"] for r in result["impacted"]}, {MASK, EXPERIMENT})
                        for row in [result, *result["impacted"]]:
                            self.assertEqual(row["needs_recheck"], enabled)
                            self.assertEqual(row["invalidated_by"], [refuter] if enabled else [])


if __name__ == "__main__":
    unittest.main()
