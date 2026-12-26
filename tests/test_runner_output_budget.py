"""Offline checks for the Runner v1 combined result and artifact budget."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "contracts" / "runner-v1"
SPEC = importlib.util.spec_from_file_location("_budget_adapter", RUNNER / "adapter.py")
assert SPEC and SPEC.loader
adapter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adapter)


class RunnerOutputBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.job = json.loads((RUNNER / "examples" / "parity725-job.json").read_bytes())
        self.report = json.dumps({
            "candidate_id": "合成样本",
            "decision_summary": {"worst_reflection_separation": 0},
        }, ensure_ascii=False).encode("utf-8").ljust(1100) + b"\r\n"

    def run_adapter(
        self, limit: int, *, artifacts: bool = True, dry_run: bool = False
    ) -> tuple[int, bytes, dict[str, bytes]]:
        def fake_run(cmd, **kwargs):
            Path(cmd[cmd.index("--out") + 1]).write_bytes(self.report)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self.job["resource_limits"]["max_output_bytes"] = limit
        with tempfile.TemporaryDirectory() as td:
            job, out, directory = (Path(td) / name for name in ("job.json", "result.json", "files"))
            job.write_bytes(json.dumps(self.job).encode("utf-8"))
            with (
                patch.dict(sys.modules, {adapter.__name__: adapter}),
                patch.object(adapter.time, "monotonic", return_value=1.0),
                patch.object(adapter.subprocess, "run", side_effect=fake_run),
            ):
                code = adapter.run_job(
                    job, out, directory if artifacts else None, dry_run, sys.executable, ROOT,
                    math_core_bin=sys.executable,
                )
            data = out.read_bytes()
            result = json.loads(data)
            self.assertEqual(adapter.validate_result(result), [])
            files = {f.name: f.read_bytes() for f in directory.glob("*")}
            self.assertLessEqual(len(data) + sum(map(len, files.values())), limit)
            if code == 3:
                self.assertEqual(result["failure_class"], "resource_limit")
                self.assertEqual(result["artifacts"], [])
                self.assertFalse(directory.exists())
            return code, data, files

    def test_budget_uses_final_utf8_result_and_normalized_artifacts(self) -> None:
        for artifacts in (True, False):
            with self.subTest(artifacts=artifacts):
                code, data, files = self.run_adapter(1 << 20, artifacts=artifacts)
                self.assertEqual(code, 0)
                result = json.loads(data)
                self.assertEqual(result["verdict"], "passed")
                self.assertIn("合成样本".encode("utf-8"), data)
                self.assertTrue(data.endswith(b"\n"))
                report = self.report.replace(b"\r\n", b"\n")
                self.assertEqual(files, {"parity-report.json": report} if artifacts else {})
                self.assertEqual([item["name"] for item in result["artifacts"]], sorted(files))
                for item in result["artifacts"]:
                    self.assertEqual(item["bytes"], len(files[item["name"]]))
                    self.assertEqual(item["sha256"], adapter.sha256_bytes(files[item["name"]]))
                total = len(data) + sum(map(len, files.values()))
                for offset in (0, 1):
                    self.assertEqual(self.run_adapter(total + offset, artifacts=artifacts), (0, data, files))
                self.assertEqual(self.run_adapter(total - 1, artifacts=artifacts)[0], 3)

    def test_other_dispatchers_reject_report_only_budget(self) -> None:
        for name in ("mathcore-parity", "front2-tensor-sandbox", "swarm"):
            with self.subTest(name=name):
                if name == "swarm":
                    self.job["runner_kind"] = "swarm_check"
                    self.job["params"] = {"candidate_path": "candidate.json", "witness_path": "witness.json"}
                else:
                    self.job = json.loads((RUNNER / "examples" / f"{name}-job.json").read_bytes())
                code, _, files = self.run_adapter(1 << 20)
                self.assertEqual(code, 0)
                self.assertEqual(len(files), 1)
                self.assertEqual(self.run_adapter(len(self.report))[0], 3)

    def test_minimum_budget_bounds_dry_run_and_oversized_report_errors(self) -> None:
        self.job.update(job_id="j" * 128, work_id="w" * 128, request_id="r" * 128, project_id="p" * 128)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                code, data, _ = self.run_adapter(1024, dry_run=dry_run)
                result = json.loads(data)
                self.assertEqual(code, 3)
                self.assertEqual(result["job_id"], self.job["job_id"])
                self.assertEqual(result["config_sha256"], adapter.compute_config_sha256(self.job))
                self.assertEqual(result["trusted_execution"], not dry_run)

    def test_overlong_invalid_input_diagnostic_keeps_its_classification(self) -> None:
        self.job["x" * 2000] = True
        code, data, files = self.run_adapter(1024)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(data)["failure_class"], "invalid_input")
        self.assertEqual(files, {})

    def test_multiple_reports_are_all_counted_before_writing(self) -> None:
        reports = {"b.json": b"{}\n", "a.json": self.report}
        result = adapter.build_result(
            job=self.job, raw_input_sha="0" * 64, verdict="passed",
            failure_class=None, trusted_execution=True, duration_ms=123, diagnostics="",
            artifacts=[
                {"name": name, "bytes": len(data), "sha256": adapter.sha256_bytes(data),
                 "media_type": "application/json"}
                for name, data in reports.items()
            ],
        )
        result_bytes = (json.dumps(result, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        total = len(result_bytes) + sum(map(len, reports.values()))
        with tempfile.TemporaryDirectory() as td:
            for offset in (-1, 0, 1):
                with self.subTest(offset=offset):
                    directory = Path(td) / str(offset)
                    out = Path(td) / "result.json"
                    self.job["resource_limits"]["max_output_bytes"] = total + offset
                    pending = {directory / name: data for name, data in reports.items()}
                    code = adapter.write_job_result(out, self.job, result, pending)
                    emitted = json.loads(out.read_bytes())
                    self.assertEqual(adapter.validate_result(emitted), [])
                    if offset == -1:
                        self.assertEqual(code, 3)
                        self.assertFalse(directory.exists())
                        self.assertEqual(emitted["artifacts"], [])
                        self.assertEqual(emitted["failure_class"], "resource_limit")
                        self.assertLessEqual(out.stat().st_size, total - 1)
                    else:
                        self.assertEqual(code, 0)
                        self.assertEqual(out.read_bytes(), result_bytes)
                        for name, payload in reports.items():
                            self.assertEqual((directory / name).read_bytes(), payload)
