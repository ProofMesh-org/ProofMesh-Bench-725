"""Check the standalone entry points without paths or modules from other tests."""

import subprocess
import sys
import unittest
from pathlib import Path

BENCH = Path(__file__).resolve().parents[1] / "contracts" / "bench-1227"


class Bench1227ImportTests(unittest.TestCase):
    def test_file_loader_without_sys_path_or_module_registration(self):
        loader = """
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("isolated_bench", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
for symbol in sys.argv[2:]:
    getattr(module, symbol)
"""
        for name, symbols in (
            ("blackboard", ("BlackboardStore", "_model_family", "validate_review_evidence")),
            ("handoff", ("ResearchHandoff", "handoff_from_dict", "_review_document")),
            ("mcp_server", ("Research1227App", "TOOL_SPECS", "TelemetryLogger", "serve_stdio")),
        ):
            with self.subTest(name=name):
                subprocess.run(
                    [sys.executable, "-I", "-c", loader, str(BENCH / f"{name}.py"), *symbols],
                    check=True,
                )
