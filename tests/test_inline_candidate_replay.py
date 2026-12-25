"""Offline E6 -> runner-v1 candidate replay, including legacy job inputs."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "contracts" / "pm-bridge"))
sys.path.insert(0, str(ROOT / "contracts" / "runner-v1"))
import adapter  # noqa: E402
import e6_handoff  # noqa: E402

JOB = ROOT / "contracts" / "runner-v1" / "examples" / "parity725-job.json"
CANDIDATE = ROOT / json.loads(JOB.read_bytes())["params"]["candidate_path"]


def report_for(raw: bytes) -> dict:
    report = {
        "candidate_id": json.loads(raw)["id"],
        "config_sha256": hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest(),
        "control_precondition_match": {},
        "deduction": "fixture",
        "missing_inputs": [],
        "proof_status": "numerical",
        "rough_control_verdict": "negative_finding",
        "samples": [1000, 1002, 1004, 1006],
        "source_sha256": "0" * 64,
        "split": "explore",
    }
    report["report_sha256"] = hashlib.sha256(adapter.canonical_json_bytes(report)).hexdigest()
    return report


def inline_job(content: str) -> dict:
    # The Engine only forwards content[content_param_key], not the other excerpt fields.
    job = json.loads(JOB.read_bytes())
    del job["params"]["candidate_path"]
    job["params"]["candidate"] = json.loads(content)["candidate"]
    return json.loads(json.dumps(job, sort_keys=True))


class InlineCandidateReplayTests(unittest.TestCase):
    def test_preserves_source_bytes_across_single_key_handoff(self) -> None:
        raw = CANDIDATE.read_bytes()
        compact = adapter.canonical_json_bytes(json.loads(raw))
        self.assertNotEqual(raw, compact)
        for source in (
            raw,
            raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"),
            compact,
            '{"z":0.0000100, "id":"utf8", "x":"测试\\u0041"}\n'.encode(),
        ):
            with self.subTest(length=len(source)), tempfile.TemporaryDirectory() as td:
                candidate = Path(td) / "candidate.json"
                candidate.write_bytes(source)
                report = Path(td) / "report.json"
                report.write_bytes(json.dumps(report_for(source)).encode())
                result = e6_handoff.run_handoff(
                    stage="dry-run", report_path=report, candidate_path=candidate,
                    project_id="demo", work_id="work-1", request_id="req-1",
                )
                content = result["response"]["body"]["content"]
                self.assertEqual(result["content_sha256"], hashlib.sha256(content.encode()).hexdigest())
                self.assertEqual(result["excerpt_keys"], [*e6_handoff.EXCERPT_KEYS, "candidate"])
                job = inline_job(content)
                original_config = adapter.compute_config_sha256(job)
                self.assertEqual(adapter.validate_job(job), [])
                attached = job["params"]["candidate"]
                self.assertEqual(attached["id"], json.loads(source)["id"])
                self.assertEqual(adapter.inline_candidate_bytes(attached), source)
                self.assertEqual(adapter.compute_config_sha256(job), original_config)

    def test_legacy_object_still_uses_compact_json(self) -> None:
        obj = json.loads(CANDIDATE.read_bytes())
        expected = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(adapter.inline_candidate_bytes(obj), expected)

    def test_rejects_inconsistent_sources_before_execution(self) -> None:
        raw = b'{"id":"fixture", "n":1}\n'
        report = report_for(raw)
        with self.assertRaisesRegex(ValueError, "candidate SHA-256 mismatch"):
            e6_handoff.build_probe_report_excerpt(report, candidate_bytes=raw.strip())
        duplicate = b'{"id":"fixture","id":"duplicate"}'
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            e6_handoff.build_probe_report_excerpt(report_for(duplicate), candidate_bytes=duplicate)
        reserved = b'{"id":"fixture","_pm_e6_source":{}}'
        with self.assertRaisesRegex(ValueError, "reserved"):
            e6_handoff.build_probe_report_excerpt(report_for(reserved), candidate_bytes=reserved)
        text, _ = e6_handoff.build_probe_report_excerpt(report, candidate_bytes=raw)
        for key, value in (("id", "different"), ("n", True), ("_pm_e6_source", None)):
            with self.subTest(key=key):
                job = inline_job(text)
                job["params"]["candidate"][key] = value
                self.assertTrue(adapter.validate_job(job))
        for raw_text in ('{"id":"fixture","n":1,"n":1}', '[]', '{"n":NaN}', "{"):
            with self.subTest(raw_text=raw_text):
                job = inline_job(text)
                source = job["params"]["candidate"]["_pm_e6_source"]
                source["utf8"] = raw_text
                source["config_sha256"] = hashlib.sha256(raw_text.encode()).hexdigest()
                self.assertTrue(adapter.validate_job(job))
        job = inline_job(text)
        job["params"]["candidate"]["_pm_e6_source"]["utf8"] += " "
        self.assertTrue(adapter.validate_job(job))

    def test_real_lab_matches_static_report(self) -> None:
        lab_bin = os.environ.get("PM_PARITY_LAB_BIN")
        if not lab_bin or not Path(lab_bin).is_file():
            self.skipTest("requires a built pm-parity-lab binary")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            original = root / "original"
            replay = root / "replay"
            self.assertEqual(adapter.run_job(JOB, root / "first.json", original, False, lab_bin, ROOT), 0)
            report = original / "parity-report.json"
            response = e6_handoff.run_handoff(
                stage="dry-run", report_path=report, candidate_path=CANDIDATE,
                project_id="demo", work_id="work-1", request_id="req-2",
            )
            job_path = root / "inline.json"
            job_path.write_bytes(json.dumps(inline_job(response["response"]["body"]["content"])).encode())
            self.assertEqual(adapter.run_job(job_path, root / "second.json", replay, False, lab_bin, ROOT), 0)
            self.assertEqual((replay / "parity-report.json").read_bytes(), report.read_bytes())
