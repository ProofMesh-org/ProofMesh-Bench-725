"""V3.0 基座防回流架构守护测试（零外部依赖，静态断言边界不腐化）。"""

from __future__ import annotations

import ast
import hashlib
import json
import sys
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PM_BRIDGE_DIR = REPO_ROOT / "contracts" / "pm-bridge"
if str(PM_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(PM_BRIDGE_DIR))

import client as pm_bridge  # noqa: E402

PINNED_BENCH_JSON_SHA256 = "83a88e4efb9beff87cf95e81f02116edd6c0e79c30c6b7c9b9293247d71c3a05"
REQUIRED_KB_V3_DIRS = (
    "problems",
    "routes",
    "lemmas",
    "conjectures",
    "barriers",
    "counterexamples",
    "experiments",
    "tools",
    "references",
    "handoffs",
)
FORBIDDEN_IMPORTS = frozenset({"research", "legacy"})
# 允许的本地内部模块名（仅零依赖薄桥接与 bench-1227 自身模块）。
ALLOWED_LOCAL_MODULES = frozenset(
    {
        "client",
        "_bridge_http",
        "_bridge_validation",
        "_bridge_work",
        "local_contract",
        "e6_handoff",
        "atlas_client",
        "blackboard",
        "calibration",
        "variant_matrix",
        "_blackboard_announcements",
        "_blackboard_bounties",
        "_blackboard_common",
        "_blackboard_drafts",
        "_blackboard_routes",
        "_handoff_drafts",
        "_handoff_payload",
        "_hq_lemma_gap",
        "_mcp_specs",
        "_mcp_telemetry",
        "_mcp_tools",
        "extensions",
        "gateway",
        "_gateway_auth",
        "_gateway_pages",
        "_gateway_probe",
        "_gateway_protocol",
        "_gateway_sync",
        "_model_catalog",
        "_public_board",
        "_public_errors",
        "_public_board_page",
        "_risk_audit",
        "handoff",
        "mcp_server",
        "verifier",
        "workbench_cli",
    }
)


def _iter_top_level_imports(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


class V3BaseHygieneTests(unittest.TestCase):
    def test_pinned_root_bench_json_and_example_request_intact(self) -> None:
        bench_bytes = (REPO_ROOT / "bench.json").read_bytes()
        self.assertEqual(hashlib.sha256(bench_bytes).hexdigest(), PINNED_BENCH_JSON_SHA256)
        bench = json.loads(bench_bytes.decode("utf-8"))
        req = json.loads((REPO_ROOT / "examples" / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(req["schema_version"], bench["schema_version"])
        self.assertEqual(req["bench_id"], bench["bench_id"])
        self.assertEqual(req["manifest_version"], bench["version"])
        caps = {d["auto_verify_capability"] for d in bench["delivery_kinds"].values() if "auto_verify_capability" in d}
        self.assertIn(req["capability"], caps)

    def test_research_1227_manifest_is_valid(self) -> None:
        manifest = json.loads((REPO_ROOT / "contracts" / "bench-1227" / "bench.json").read_text(encoding="utf-8"))
        pm_bridge.validate_bench_manifest(manifest, "research-1227")

    def test_legacy_v2_physically_removed(self) -> None:
        self.assertFalse((REPO_ROOT / "research").exists(), "顶级 research/ 必须已移除")
        self.assertFalse((REPO_ROOT / "contracts" / "runner-v1").exists(), "contracts/runner-v1 必须已移除")
        self.assertFalse((REPO_ROOT / "legacy").exists(), "legacy/ 目录必须已物理删除（归档于 tag archive/v2.2-final）")
        self.assertFalse((REPO_ROOT / "rust" / "crates" / "pm-parity-daemon").exists(), "pm-parity-daemon 必须已移除")
        self.assertFalse((REPO_ROOT / "rust" / "crates" / "pm-success-miner").exists(), "pm-success-miner 必须已移除")

    def test_rust_workspace_is_slimmed_to_core_default_members(self) -> None:
        cargo = tomllib.loads((REPO_ROOT / "rust" / "Cargo.toml").read_text(encoding="utf-8"))
        ws = cargo["workspace"]
        members = ws["members"]
        default_members = ws["default-members"]
        self.assertEqual(default_members, ["crates/pm-atlas", "crates/pm-barrier-ledger"])
        self.assertNotIn("crates/pm-parity-daemon", members)
        self.assertNotIn("crates/pm-success-miner", members)
        self.assertEqual(
            set(members),
            {
                "crates/pm-atlas",
                "crates/pm-barrier-ledger",
                "crates/pm-math-core",
                "crates/pm-parity-lab",
            },
        )

    def test_contracts_only_use_stdlib_and_no_legacy_imports(self) -> None:
        stdlib = sys.stdlib_module_names
        for sub in ("pm-bridge", "bench-1227"):
            for py_file in sorted((REPO_ROOT / "contracts" / sub).glob("*.py")):
                imports = _iter_top_level_imports(py_file)
                self.assertFalse(
                    imports & FORBIDDEN_IMPORTS,
                    f"{py_file} 禁止引用遗留包：{imports & FORBIDDEN_IMPORTS}",
                )
                disallowed = {m for m in imports if m not in stdlib and m not in ALLOWED_LOCAL_MODULES}
                self.assertEqual(
                    disallowed,
                    set(),
                    f"{py_file} 必须保持零第三方依赖，发现：{disallowed}",
                )

    def test_kb_v3_ten_categories_exist(self) -> None:
        import os

        if os.environ.get("PM1227_KB_V3_ROOT", "").strip():
            kb_v3 = Path(os.environ["PM1227_KB_V3_ROOT"])
        elif os.environ.get("PM1227_KB_REPO_DIR", "").strip():
            kb_v3 = Path(os.environ["PM1227_KB_REPO_DIR"]) / "kb" / "v3"
        elif (REPO_ROOT / "external_kb" / "kb" / "v3").is_dir():
            kb_v3 = REPO_ROOT / "external_kb" / "kb" / "v3"
        else:
            kb_v3 = REPO_ROOT / "kb" / "v3"
        self.assertTrue((kb_v3 / "README.md").is_file())
        for name in REQUIRED_KB_V3_DIRS:
            self.assertTrue((kb_v3 / name).is_dir(), f"缺少 kb/v3/{name}/")


if __name__ == "__main__":
    unittest.main()
