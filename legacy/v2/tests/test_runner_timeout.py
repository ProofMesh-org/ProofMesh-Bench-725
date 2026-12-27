"""Timeout admission for parity_725 and the generic runner-v1 envelope."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

RUNNER = Path(__file__).resolve().parents[1] / "contracts" / "runner-v1"
spec = importlib.util.spec_from_file_location("runner_adapter", RUNNER / "adapter.py")
assert spec and spec.loader
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)


class RunnerTimeoutTests(unittest.TestCase):
    def test_parity_timeout_boundaries(self) -> None:
        job = json.loads((RUNNER / "examples/parity725-job.json").read_text(encoding="utf-8"))
        for timeout in (1, 600):
            with self.subTest(timeout=timeout):
                self.assertEqual(adapter.validate_job(dict(job, timeout_secs=timeout)), [])

        for timeout in (0, 601, 86_400, True, 1.5):
            for dry_run in (False, True):
                with (
                    self.subTest(timeout=timeout, dry_run=dry_run),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    src, out = Path(tmp) / "job.json", Path(tmp) / "result.json"
                    src.write_text(json.dumps(dict(job, timeout_secs=timeout)), encoding="utf-8")
                    with patch.object(adapter, "find_lab_binary") as lookup, patch.object(
                        adapter.subprocess, "run"
                    ) as execute:
                        code = adapter.run_job(src, out, None, dry_run, None, adapter.REPO_ROOT)
                    lookup.assert_not_called()
                    execute.assert_not_called()
                    self.assertEqual(code, 2)
                    result = json.loads(out.read_text(encoding="utf-8"))
                    self.assertEqual(adapter.validate_result(result), [])
                    self.assertEqual(result["verdict"], "infra_fault")
                    self.assertEqual(result["failure_class"], "invalid_input")
                    self.assertFalse(result["trusted_execution"])
                    self.assertIn("timeout_secs", result["diagnostics"])
                    self.assertIn("600", result["diagnostics"])

    def test_math_core_keeps_generic_timeout_on_the_same_bench(self) -> None:
        job = json.loads((RUNNER / "examples/mathcore-phase3-job.json").read_text(encoding="utf-8"))
        for timeout in (1, 600, 601, 86_400):
            with self.subTest(timeout=timeout):
                self.assertEqual(adapter.validate_job(dict(job, timeout_secs=timeout)), [])
        for timeout in (0, 86_401):
            with self.subTest(timeout=timeout):
                errors = adapter.validate_job(dict(job, timeout_secs=timeout))
                self.assertIn("timeout_secs must be integer in [1, 86400]", errors)
