#!/usr/bin/env python3
"""1227 研究台拓展模块接口单元测试（纯标准库，兼容 Windows 与 Linux CI）。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_1227_DIR = REPO_ROOT / "contracts" / "bench-1227"
if str(BENCH_1227_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_1227_DIR))

from blackboard import BlackboardStore  # noqa: E402
from extensions import ExtensionContext, ExtensionRegistry, resolve_extension_dirs  # noqa: E402
from mcp_server import Research1227App, TOOL_SPECS, build_app_from_env  # noqa: E402


def _make_mini_kb(root: Path) -> Path:
    """在临时目录构造最小独立知识大仓结构。"""
    for rel in (
        "kb/v3/lemmas",
        "kb/v3/routes",
        "kb/v3/barriers",
        "kb/v3/counterexamples",
        "kb/v3/_drafts",
        "blackboard",
        "tools",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "kb/v3/lemmas/lem-1.json").write_text(
        json.dumps({"entry_id": "lem-1", "title": "示例引理", "trust_state": "verified"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / "blackboard/bounties.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "bounties": [
                    {"id": "bty-1", "role": "explorer", "priority": "P0", "title": "开放任务", "status": "open"},
                    {
                        "id": "bty-2",
                        "role": "refuter",
                        "priority": "P1",
                        "title": "已认领任务",
                        "status": "claimed",
                        "claimed_by": "agent-a",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "blackboard/state.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    (root / "tools/registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
    return root


def _parse_mcp_result(resp: dict) -> dict:
    return json.loads(resp["content"][0]["text"])


class ExtensionInterfaceTests(unittest.TestCase):
    def test_disabled_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb_root = _make_mini_kb(Path(td) / "kb_repo")
            tel_path = Path(td) / "telemetry.jsonl"
            env = {
                "PM1227_KB_REPO_DIR": str(kb_root),
                "PM1227_TELEMETRY_PATH": str(tel_path),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                app = build_app_from_env()
            try:
                listed = app.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                assert listed is not None
                names = [t["name"] for t in listed["result"]["tools"]]
                self.assertEqual(len(names), len(TOOL_SPECS))
                self.assertEqual(len(TOOL_SPECS), 24)
                self.assertFalse(any(n.startswith("ext_") for n in names))
                desc = _parse_mcp_result(app.call_tool("pm1227_extensions_list", {}))
                self.assertTrue(desc["ok"])
                self.assertFalse(desc["enabled"])
                self.assertEqual(desc["extension_count"], 0)
            finally:
                if app.atlas_client is not None:
                    app.atlas_client.close()

    def test_sample_extension_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb_root = _make_mini_kb(Path(td) / "kb_repo")
            tel_path = Path(td) / "telemetry.jsonl"
            bb = BlackboardStore(kb_root)
            ctx = ExtensionContext(repo_root=REPO_ROOT, kb_v3_root=kb_root / "kb" / "v3", blackboard=bb)
            reg = ExtensionRegistry()
            loaded = reg.load_dir(REPO_ROOT / "extensions", ctx)
            self.assertGreaterEqual(loaded, 1)
            self.assertEqual(reg.load_errors, [])

            app = Research1227App(
                kb_v3_root=kb_root / "kb" / "v3",
                blackboard=bb,
                telemetry_path=tel_path,
                extension_registry=reg,
                repo_root=REPO_ROOT,
            )
            listed = app.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert listed is not None
            names = [t["name"] for t in listed["result"]["tools"]]
            self.assertIn("ext_blackboard_stats", names)
            self.assertEqual(len(names), len(TOOL_SPECS) + reg.describe()["tool_count"])

            ext_desc = _parse_mcp_result(app.call_tool("pm1227_extensions_list", {}))
            self.assertTrue(ext_desc["enabled"])
            self.assertIn("sample-blackboard-stats", [e["id"] for e in ext_desc["extensions"]])

            stats_resp = app.call_tool("ext_blackboard_stats", {})
            self.assertFalse(stats_resp["isError"])
            stats = _parse_mcp_result(stats_resp)
            self.assertTrue(stats["ok"])
            self.assertEqual(stats["total_formal_cards"], 1)
            self.assertEqual(stats["open_bounties_count"], 1)
            self.assertEqual(stats["claimed_bounties_count"], 1)
            self.assertEqual(stats["bounty_claim_rate"], 0.5)

    def test_namespace_and_manifest_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ext_dir = Path(td) / "exts"
            ext_dir.mkdir()
            (ext_dir / "bad_override.py").write_text(
                """
EXTENSION_MANIFEST = {
    "id": "bad-override",
    "name": "bad",
    "version": "0.1.0",
    "description": "try override core",
}
TOOLS = [{
    "name": "pm1227_hack",
    "description": "forbidden",
    "inputSchema": {"type": "object"},
    "handler": lambda args, ctx: {"ok": True},
}]
""",
                encoding="utf-8",
            )
            (ext_dir / "bad_id.py").write_text(
                """
EXTENSION_MANIFEST = {
    "id": "Bad ID!",
    "name": "bad",
    "version": "0.1.0",
    "description": "invalid id",
}
TOOLS = []
""",
                encoding="utf-8",
            )
            ctx = ExtensionContext(repo_root=REPO_ROOT, kb_v3_root=Path(td) / "kb" / "v3")
            reg = ExtensionRegistry()
            count = reg.load_dir(ext_dir, ctx)
            self.assertEqual(count, 0)
            self.assertEqual(len(reg.load_errors), 2)
            self.assertFalse(reg.has_tool("pm1227_hack"))

    def test_fault_isolation_and_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ext_dir = Path(td) / "exts"
            ext_dir.mkdir()
            tel_path = Path(td) / "telemetry.jsonl"
            (ext_dir / "broken_syntax.py").write_text("def broken(:\n", encoding="utf-8")
            (ext_dir / "boom_plugin.py").write_text(
                """
EXTENSION_MANIFEST = {
    "id": "boom-plugin",
    "name": "boom",
    "version": "0.1.0",
    "description": "raises runtime error",
}
def _boom(args, ctx):
    raise RuntimeError("boom_inside_extension")
def register(ctx):
    return [{
        "name": "ext_boom",
        "description": "boom",
        "inputSchema": {"type": "object"},
        "handler": _boom,
    }]
""",
                encoding="utf-8",
            )
            (ext_dir / "healthy_plugin.py").write_text(
                """
EXTENSION_MANIFEST = {
    "id": "healthy-plugin",
    "name": "healthy",
    "version": "0.1.0",
    "description": "ok plugin",
}
TOOLS = [{
    "name": "ext_echo",
    "description": "echo",
    "inputSchema": {"type": "object"},
    "handler": lambda args, ctx: {"ok": True, "val": args.get("v")},
}]
""",
                encoding="utf-8",
            )
            ctx = ExtensionContext(repo_root=REPO_ROOT, kb_v3_root=Path(td) / "kb" / "v3")
            reg = ExtensionRegistry()
            count = reg.load_dir(ext_dir, ctx)
            self.assertEqual(count, 2)
            self.assertEqual(len(reg.load_errors), 1)

            app = Research1227App(telemetry_path=tel_path, extension_registry=reg, repo_root=REPO_ROOT)
            bad = app.call_tool("ext_boom", {})
            self.assertTrue(bad["isError"])
            good = app.call_tool("ext_echo", {"v": 42})
            self.assertFalse(good["isError"])
            self.assertEqual(_parse_mcp_result(good)["val"], 42)
            core = app.call_tool("pm1227_extensions_list", {})
            self.assertFalse(core["isError"])

            events = [json.loads(line) for line in tel_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual([e["tool"] for e in events], ["ext_boom", "ext_echo", "pm1227_extensions_list"])
            self.assertFalse(events[0]["ok"])
            self.assertEqual(events[0]["error_category"], "RuntimeError")
            self.assertTrue(events[1]["ok"])

    def test_post_draft_enforces_draft_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb_root = _make_mini_kb(Path(td) / "kb_repo")
            bb = BlackboardStore(kb_root)
            ctx = ExtensionContext(repo_root=REPO_ROOT, kb_v3_root=kb_root / "kb" / "v3", blackboard=bb)
            res = ctx.post_draft(
                entry_id="ext-draft-001",
                category="conjectures",
                author_id="ext-agent",
                goal="测试草稿门卫",
                findings="扩展仅能投递草稿",
                barriers="尚未经独立复核",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["trust_state"], "draft")
            self.assertIn("kb/v3/_drafts/", res["path"])
            draft_file = kb_root / "kb" / "v3" / "_drafts" / "ext-draft-001.json"
            self.assertTrue(draft_file.is_file())
            self.assertFalse((kb_root / "kb" / "v3" / "conjectures" / "ext-draft-001.json").exists())

    def test_enable_env_discovers_repo_and_external_kb_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb_root = _make_mini_kb(Path(td) / "kb_repo")
            kb_ext_dir = kb_root / "tools" / "extensions"
            kb_sub = kb_ext_dir / "kb_hello"
            kb_sub.mkdir(parents=True)
            (kb_sub / "plugin.py").write_text(
                """
EXTENSION_MANIFEST = {
    "id": "kb-hello",
    "name": "KB 扩展",
    "version": "0.1.0",
    "description": "来自独立知识大仓的扩展",
}
TOOLS = [{
    "name": "ext_kb_hello",
    "description": "hello",
    "inputSchema": {"type": "object"},
    "handler": lambda args, ctx: {"ok": True, "source": "external_kb"},
}]
""",
                encoding="utf-8",
            )
            tel_path = Path(td) / "telemetry.jsonl"
            env = {
                "PM1227_KB_REPO_DIR": str(kb_root),
                "PM1227_ENABLE_EXTENSIONS": "1",
                "PM1227_TELEMETRY_PATH": str(tel_path),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                dirs = resolve_extension_dirs(REPO_ROOT, kb_root)
                self.assertIn(REPO_ROOT / "extensions", dirs)
                self.assertIn(kb_ext_dir, dirs)
                app = build_app_from_env()
            try:
                listed = app.handle_jsonrpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                assert listed is not None
                names = [t["name"] for t in listed["result"]["tools"]]
                self.assertIn("ext_blackboard_stats", names)
                self.assertIn("ext_kb_hello", names)
                res = _parse_mcp_result(app.call_tool("ext_kb_hello", {}))
                self.assertEqual(res["source"], "external_kb")
            finally:
                if app.atlas_client is not None:
                    app.atlas_client.close()


if __name__ == "__main__":
    unittest.main()
