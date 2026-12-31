"""Authenticated calibration, durable lockout and frozen finite checks (#126)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "contracts/bench-1227"
sys.path[:0] = [str(BENCH), str(ROOT / "tests")]

import calibration
import variant_matrix as matrix
from atlas_client import ResidentAtlasClient
from blackboard import BlackboardStore, resolve_kb_repo_dir
from gateway import BlackboardGatewayServer, GatewayAuth
from mcp_server import Research1227App
from test_gateway_and_review import _http_json, _make_kb_repo

GET = calibration.GET_CHALLENGE
SUBMIT = calibration.SUBMIT_REVIEW


def _server_review(state):
    # Test oracle requires the private token-store record, never just the public challenge.
    case = calibration._assigned(state["seed"])
    explanation = {
        "cutoff": "The square survives because its factor is excluded.",
        "overlap": "Multiples of six were subtracted twice.",
        "endpoint": "The upper endpoint is exclusive.",
        "cancellation": "Each pair contributes one.",
    }[case.tag]
    return dict(challenge_id=state["challenge_id"], verdict=case.verdict, defect_tags=[case.tag],
                model_id="gpt-example", verification_method="direct enumeration",
                evidence_summary=f"{explanation} check={case.check}.")


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "tokens.json"
        self.log = root / "calls.jsonl"
        self.bb = BlackboardStore(_make_kb_repo(root / "kb"))
        self.app = Research1227App(blackboard=self.bb, telemetry_path=self.log)
        auth = GatewayAuth({"chief": {"agent_id": "hq-editor", "can_curate": True, "can_review": False}},
                           token_file=self.path)
        self.server = BlackboardGatewayServer(self.app, port=0, auth=auth, registration_passkey="invite")
        self.server.start_background()
        self.addCleanup(self.server.shutdown)
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"
        self.token = self.register("candidate-a")

    def register(self, agent):
        status, data = _http_json(self.base + "/register", method="POST",
                                  body={"agent_id": agent, "passkey": "invite"})
        self.assertEqual(status, 201)
        self.assertFalse(data["can_review"] or data["can_curate"])
        return data["token"]

    def rpc(self, name, args=None, token=None, status=200):
        code, data = _http_json(self.base + "/mcp", method="POST",
                                headers={"Authorization": "Bearer " + (token or self.token)},
                                body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args or {}}})
        self.assertEqual(code, status)
        if status == 200:
            return json.loads(data["result"]["content"][0]["text"])

    def identity(self):
        return self.server.auth.authenticate("Bearer " + self.token)

    def submission(self, token=None):
        return _server_review(json.loads(self.path.read_text())[token or self.token]["calibration"])

    def events(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_gateway_only_promotion_and_real_review(self):
        self.rpc(GET, token="bad", status=401)
        self.rpc("pm1227_blackboard_review", status=403)
        self.assertTrue(self.app.call_tool(GET, {"identity": self.identity()})["isError"])
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        public = self.app.handle_jsonrpc(msg)["result"]["tools"]
        self.assertNotIn(GET, {t["name"] for t in public})
        _, listed = _http_json(self.base + "/mcp", method="POST", body=msg,
                               headers={"Authorization": "Bearer " + self.token})
        self.assertTrue({GET, SUBMIT} <= {t["name"] for t in listed["result"]["tools"]})
        challenge = self.rpc(GET)
        self.assertEqual(set(challenge), {"ok", "challenge_id", "issued_at", "draft", "instructions",
                                          "attempts_remaining"})
        self.assertEqual(challenge, self.rpc(GET))
        private = json.loads(self.path.read_text())[self.token]["calibration"]
        self.assertNotIn(private["seed"], json.dumps([challenge, listed, self.identity()]))
        self.assertEqual(self.bb.list_drafts()["drafts"], [])
        fields = self.submission()
        self.assertEqual(self.rpc(SUBMIT, dict(fields, verdict="accepted"))["attempts_remaining"], 2)
        self.assertEqual(self.rpc(SUBMIT, dict(fields, evidence_summary="LGTM"))["attempts_remaining"], 1)
        self.assertFalse(self.identity()["can_review"])
        self.assertEqual(self.rpc(SUBMIT, fields), {"ok": True, "can_review": True, "can_curate": False})
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.server.auth = GatewayAuth.from_json_file(self.path)
        identity = self.identity()
        self.assertTrue(identity["can_review"])
        self.assertEqual(identity["scope"], "reviewer")
        self.assertFalse(identity["can_curate"])
        self.assertIsNone(identity["model_family"])
        self.assertIsNone(identity["model_id"])
        self.rpc("pm1227_blackboard_curate", status=403)
        self.rpc("pm1227_pm_create_work", status=403)
        self.bb.post_card(entry_id="review-me", author_id="writer", category="routes",
                          goal="bound", findings="finite", barriers="endpoint")
        response = self.rpc("pm1227_blackboard_review", dict(entry_id="review-me", decision="needs_revision",
                            note="State endpoints", model_id="new-model", verification_method="boundary test",
                            evidence_summary="n=0 is undefined"))
        self.assertNotIn("error", response)
        for tool in (GET, SUBMIT):
            self.assertEqual(self.rpc(tool, fields)["error"], "already_privileged")
            self.assertEqual(self.rpc(tool, token="chief")["error"], "already_privileged")
        audit = [e["extra"] for e in self.events() if e.get("extra", {}).get("event") == "reviewer_promoted"]
        self.assertEqual(audit, [{"event": "reviewer_promoted", "source": "calibration",
                                  "target_agent_id": "candidate-a"}])
        for secret in (self.token, private["seed"], challenge["challenge_id"], fields["evidence_summary"],
                       challenge["draft"]):
            self.assertNotIn(secret, self.log.read_text())

    def test_copied_draft_charges_attempt_without_promotion(self):
        challenge = self.rpc(GET)
        fields = self.submission()
        copied = "Placeholder " + challenge["instructions"] + " " + challenge["draft"]
        result = self.rpc(SUBMIT, dict(fields, evidence_summary=copied + " " + fields["evidence_summary"]))
        self.assertEqual(
            result,
            {
                "ok": False,
                "error": "calibration_failed",
                "failure_reason": "prompt_copied_or_placeholder",
                "attempts_remaining": 2,
            },
        )
        self.server.auth = GatewayAuth.from_json_file(self.path)
        self.assertFalse(self.identity()["can_review"])
        self.assertEqual(self.rpc(GET)["attempts_remaining"], 2)
        self.assertNotIn("reviewer_promoted", self.log.read_text())
        self.assertTrue(self.rpc(SUBMIT, fields)["can_review"])

    def test_foreign_replay_lockout_restart_and_hq_override(self):
        self.assertEqual(self.rpc(SUBMIT, {"challenge_id": "invented"})["error"], "challenge_required")
        own = self.rpc(GET)
        token = self.register("candidate-b")
        other = self.rpc(GET, token=token)
        self.assertNotEqual(own["challenge_id"], other["challenge_id"])
        for remaining, args in enumerate((dict(self.submission(), defect_tags=[]),
                                          dict(self.submission(), agent_id="candidate-b"), self.submission(token))):
            self.assertEqual(self.rpc(SUBMIT, args)["attempts_remaining"], 2 - remaining)
            self.server.auth = GatewayAuth.from_json_file(self.path)
            self.assertFalse(self.identity()["can_review"])
        self.assertEqual(self.rpc(GET)["error"], "calibration_locked")
        self.assertEqual(self.rpc(SUBMIT, self.submission())["error"], "calibration_locked")
        status, data = _http_json(self.base + "/admin/promote-reviewer", method="POST",
                                  headers={"Authorization": "Bearer chief"},
                                  body={"agent_id": "candidate-a", "model_family": "google"})
        self.assertEqual(status, 200)
        self.assertNotIn("calibration", data)
        self.assertEqual(self.identity()["model_family"], "google")
        self.assertEqual(self.events()[-1]["agent_id"], "hq-editor")
        self.assertEqual(self.events()[-1]["extra"], {"event": "reviewer_promoted", "source": "hq",
                                                     "target_agent_id": "candidate-a"})

    def test_replacement_failure_and_symlink_leave_no_grant(self):
        self.rpc(GET)
        fields = self.submission()
        before = self.path.read_bytes()
        with patch("gateway.os.replace", side_effect=OSError("private path")):
            self.assertEqual(self.rpc(SUBMIT, fields), {"ok": False, "error": "calibration_unavailable"})
        self.assertFalse(self.identity()["can_review"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.rpc(GET)["attempts_remaining"], 3)
        target = self.path.rename(self.path.with_suffix(".original"))
        self.path.symlink_to(target)
        self.assertFalse(self.rpc(SUBMIT, fields)["ok"])
        self.assertFalse(self.identity()["can_review"])
        self.assertEqual(target.read_bytes(), before)
        self.assertNotIn("reviewer_promoted", self.log.read_text())

    def test_parallel_submissions_only_charge_three_attempts(self):
        self.rpc(GET)
        fields = dict(self.submission(), model_id="TODO")
        with ThreadPoolExecutor(max_workers=5) as pool:
            responses = list(pool.map(lambda _: self.rpc(SUBMIT, fields), range(5)))
        self.assertEqual(sorted(r["attempts_remaining"] for r in responses if "attempts_remaining" in r), [0, 1, 2])
        self.assertEqual(json.loads(self.path.read_text())[self.token]["calibration"]["attempts"], 3)
        self.assertFalse(self.identity()["can_review"])

    def test_restart_preserves_assignment_and_rejects_swapped_state(self):
        first = self.rpc(GET)
        self.server.auth = GatewayAuth.from_json_file(self.path)
        self.assertEqual(self.rpc(GET), first)
        other = self.register("candidate-b")
        self.rpc(GET, token=other)
        records = json.loads(self.path.read_text())
        records[self.token]["calibration"] = records[other]["calibration"]
        self.path.write_text(json.dumps(records))
        with self.assertRaises(ValueError):
            GatewayAuth.from_json_file(self.path)

    def test_registered_variant_tools_are_read_only(self):
        before = self.path.read_bytes()
        rows = self.rpc("pm1227_list_variant_subgoals")["variants"]
        self.assertEqual(rows, matrix.list_variant_subgoals())
        for answer, passed in (([], False), (list(matrix.VARIANTS[0]._compute()), True)):
            result = self.rpc("pm1227_verify_variant_submission", {"variant_id": rows[0]["variant_id"],
                                                                  "answer": answer})
            self.assertEqual(result, {"passed": passed})
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(matrix.contains_held_out(self.log.read_text()))


class GateTests(unittest.TestCase):
    def test_all_four_cases_require_substantive_matching_evidence(self):
        seen = set()
        # Independent numerical checks for four fixed test seeds.
        expected = [13**2, sum(math.gcd(i, 6) == 1 for i in range(1, 102)), sum(range(101)),
                    sum((-1)**i * i for i in range(1, 203))]
        for i, value in enumerate(expected):
            state = {"seed": f"{i:064x}", "challenge_id": "opaque", "issued_at": "test", "attempts": 0}
            case = calibration._assigned(state["seed"])
            seen.add(case.tag)
            self.assertEqual(case.check, value)
            fields = _server_review(state)
            self.assertTrue(calibration.passes(state, fields))
            for bad in ({"verification_method": "manual"}, {"model_id": " "}, {"model_id": []},
                        {"verdict": "accepted"}, {"evidence_summary": "placeholder"},
                        {"evidence_summary": f"LGTM check={case.check}"},
                        {"evidence_summary": fields["evidence_summary"].replace(str(case.check), "999999")}, {"defect_tags": [case.tag, "axiom"]},
                        {"defect_tags": ["axiom"]}, {"model_family": "openai"},
                        {"evidence_summary": fields["evidence_summary"] + " check=1"}):
                self.assertFalse(calibration.passes(state, fields | bad))
        self.assertEqual(len(seen), 4)

    def test_copied_or_placeholder_reason_cannot_earn_credit_for_a_correct_integer(self):
        for i in range(4):
            state = {"seed": f"{i:064x}", "challenge_id": "opaque", "issued_at": "test", "attempts": 0}
            challenge = calibration.challenge_view(state)
            case = calibration._assigned(state["seed"])
            review = _server_review(state)
            witness = f"check={case.check}"
            draft = challenge["draft"]
            copied = " ".join([challenge["instructions"], draft])
            for evidence in (
                f"Placeholder {draft} {witness}",
                f"LGTM: {copied} {witness}",
                f"{draft} {case.tag} {witness}",
                f"{case.tag} {case.tag} {witness}",
                f"{copied.upper()} {witness}",
                f"{draft.split('. Check')[0]} {review['evidence_summary']}",
                "TODO: " + review["evidence_summary"],
                witness + " Placeholder " + review["evidence_summary"].split("check=")[0],
                f"{('factor', 'twice', 'exclusive', 'pair')[i]} {witness}",
            ):
                with self.subTest(tag=case.tag, evidence=evidence):
                    self.assertFalse(calibration.passes(state, dict(review, evidence_summary=evidence)))
            self.assertTrue(calibration.passes(state, review))

        # A short quotation must not supply the missing mathematical subject,
        # even if most of the submission is original filler.
        state = {"seed": f"{2:064x}", "challenge_id": "opaque"}
        review = _server_review(state)
        case = calibration._assigned(state["seed"])
        quote = case.draft.split(" as ")[0]
        review["evidence_summary"] = (
            f"{quote}. I read the full claim very carefully and did my own computation. "
            f"My only other comment is exclusive. check={case.check}"
        )
        self.assertFalse(calibration.passes(state, review))

    def test_punctuated_placeholder_prefix_rejects_otherwise_valid_review(self):
        state = {"seed": f"{0:064x}", "challenge_id": "opaque"}
        review = _server_review(state)
        review["evidence_summary"] = "L.G.T.M. " + review["evidence_summary"]
        self.assertFalse(calibration.passes(state, review))

    def test_negative_pair_contribution_cannot_match_positive_one(self):
        state = {"seed": f"{3:064x}", "challenge_id": "opaque"}
        review = _server_review(state)
        for value in ("-1", "−1", "- 1", "+1", "1"):
            with self.subTest(value=value):
                review["evidence_summary"] = f"Each pair contributes {value}. check=101."
                self.assertEqual(calibration.passes(state, review), value in ("+1", "1"))

    def test_independent_explanations_may_quote_short_mathematical_terms(self):
        explanations = (
            "The square 13² survives because trial division omits 13.",
            "Multiples of 6 are double counted in the two exclusions.",
            "Finset.range 101 stops at 100, so the draft adds an extra 101.",
            "Consecutive terms pair as -(2k-1)+2k, a net +1.",
        )
        for i, explanation in enumerate(explanations):
            state = {"seed": f"{i:064x}", "challenge_id": "opaque"}
            review = _server_review(state)
            check = calibration._assigned(state["seed"]).check
            with self.subTest(i=i):
                review["evidence_summary"] = f"{explanation} check={check}"
                self.assertTrue(calibration.passes(state, review))

    def test_v1_domains_criteria_and_answer_commitments_are_frozen(self):
        snapshot = [matrix.list_variant_subgoals(), [v.held_out_canary_fingerprints for v in matrix.VARIANTS]]
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        self.assertEqual(digest, "d10750cfe881e8614ad818462723f52ad2dfaad01c3109fa34388a943daeee1d")

    def test_variant_contracts_and_independent_recounts(self):
        rows = matrix.list_variant_subgoals()
        self.assertEqual(len({row["variant_id"] for row in rows}), 4)
        self.assertEqual({row["track"] for row in rows}, {"regression_anchor", "falsification", "open_probe"})
        self.assertFalse(matrix.contains_held_out(json.dumps(rows)))
        answers = [
            [sum(all(i % p for p in (2, 3, 5, 7)) for i in range(1, n + 1)) for n in (64, 128, 256, 512)],
            [sum((2*i)**k - (2*i-1)**k for i in range(1, 33)) for k in range(4)],
            [min(i*j for i in range(2, 151) for j in range(2, 151) if i*j % 30 == a)
             for a in (1, 7, 11, 13, 17)],
            [max(abs(sum(i if i % 2 == 0 else -i for i in range(1, n+1) if i % q))
                 for n in range(1, 257)) for q in (3, 5, 7, 11)],
        ]
        for row, answer in zip(rows, answers):
            self.assertEqual(set(row), {"variant_id", "track", "input_domain", "pass_criterion",
                                        "falsification_criterion"})
            key = row["variant_id"]
            for _ in range(2):
                self.assertEqual(matrix.verify_variant_submission(key, answer), {"passed": True})
            for bad in (None, {}, answer[:-1], answer + [0], [float(i) for i in answer],
                        [False, *answer[1:]], [answer[0]+1, *answer[1:]]):
                self.assertEqual(matrix.verify_variant_submission(key, bad), {"passed": False})
        self.assertEqual(matrix.verify_variant_submission("unknown", []), {"passed": False})

    def test_external_kb_and_default_resident_queries(self):
        root = Path(os.environ.get("PM1227_KB_V3_ROOT") or
                    (resolve_kb_repo_dir(ROOT) or ROOT) / "kb/v3")
        with ResidentAtlasClient(kb_roots=[root]) as atlas:
            result = matrix.check_kb_leakage(root, atlas=atlas)
        self.assertTrue(result["ok"])
        self.assertGreater(result["files_checked"], 0)
        self.assertEqual(result["atlas_queries"], 4)

    def test_injected_markers_answers_and_stale_search_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertFalse(matrix.check_kb_leakage(root)["ok"])
            drafts = root / "_drafts"
            drafts.mkdir()
            path = drafts / "injection.json"
            for variant in matrix.VARIANTS:
                for leak in (*variant.held_out_canary_fingerprints, list(variant._compute())):
                    path.write_text(json.dumps({"evidence": leak}, indent=2).replace("pm725", r"\u0070m725"))
                    result = matrix.check_kb_leakage(root)
                    self.assertFalse(result["ok"])
                    self.assertNotIn(str(leak), json.dumps(result))
            path.write_text("{}")
            self.assertTrue(matrix.check_kb_leakage(root)["ok"])
            atlas = Mock()
            atlas.query.return_value = {"ok": True, "hits": [{"snippet": leak}]}
            self.assertFalse(matrix.check_kb_leakage(root, atlas=atlas)["ok"])
            self.assertFalse(atlas.query.call_args.kwargs["include_drafts"])
            app = Research1227App(atlas_client=atlas, telemetry_path=root / "telemetry.jsonl")
            res = app.call_tool("pm1227_atlas_query", {"query": "parity"})
            self.assertTrue(res["isError"])
            self.assertFalse(matrix.contains_held_out(json.dumps(res)))
            (root / "link").symlink_to(path)
            self.assertFalse(matrix.check_kb_leakage(root)["ok"])

    def test_preflight_checks_decoded_multiline_findings_and_markers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "card.json"
            for variant in matrix.VARIANTS:
                marker, digest = variant.held_out_canary_fingerprints
                for value in (json.dumps(variant._compute(), indent="\t"),
                              marker[:10] + "\r\n" + marker[10:], digest[:15] + "\t" + digest[15:]):
                    with self.subTest(variant=variant.variant_id, value=value):
                        doc = {"history": [{"findings": "Table follows\n" + value + "\nend"}]}
                        path.write_text(json.dumps(doc))
                        self.assertFalse(matrix.check_kb_leakage(root)["ok"])
            path.write_text(json.dumps({"findings": "ordinary\n[1,\t2,\n3]"}))
            self.assertTrue(matrix.check_kb_leakage(root)["ok"])

    def test_atlas_blocks_multiline_strings_in_nested_results(self):
        with tempfile.TemporaryDirectory() as td:
            atlas = Mock()
            app = Research1227App(atlas_client=atlas, telemetry_path=Path(td) / "calls.jsonl")
            for variant in matrix.VARIANTS:
                pretty = json.dumps(variant._compute(), indent=2)
                marker = variant.held_out_canary_fingerprints[0]
                for value in (pretty, marker[:8] + "\n\t" + marker[8:]):
                    with self.subTest(variant=variant.variant_id, value=value):
                        atlas.query.return_value = {"ok": True, "hits": [{"details": [{"findings": value}]}]}
                        res = app.call_tool("pm1227_atlas_query", {"query": "parity"})
                        self.assertTrue(res["isError"])
                        payload = json.loads(res["content"][0]["text"])
                        self.assertEqual(payload["error"], "held_out_content")
                        self.assertNotIn("hits", payload)
            atlas.query.return_value = {"ok": True, "hits": [{"snippet": "ordinary\n[1,\t2,\n3]"}]}
            self.assertFalse(app.call_tool("pm1227_atlas_query", {"query": "parity"})["isError"])

    def test_cli_safe_list_verify_and_failure_exit(self):
        cmd = [sys.executable, str(BENCH / "variant_matrix.py")]
        self.assertEqual(json.loads(subprocess.check_output(cmd + ["list"])), matrix.list_variant_subgoals())
        variant = matrix.VARIANTS[0]
        for raw, code in (("not JSON", 1), ("[]", 1), (json.dumps(variant._compute()), 0)):
            proc = subprocess.run(cmd + ["verify", variant.variant_id], input=raw, capture_output=True, text=True)
            self.assertEqual(proc.returncode, code)
            self.assertEqual(json.loads(proc.stdout), {"passed": code == 0})
