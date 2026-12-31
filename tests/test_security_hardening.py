"""安全加固回归测试：覆盖 S1（Lean 元编程/import/沙盒）、S1b、S2、S3 及次级防御项。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
PM_BRIDGE_DIR = REPO_ROOT / "contracts" / "pm-bridge"
for p in (str(REPO_ROOT), str(BENCH_DIR), str(PM_BRIDGE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import local_contract  # noqa: E402
from benchmarks.m4_relay import lean as m4_lean  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402
from verifier import _prohibited_reason, verify_lean_source  # noqa: E402


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    hdrs = {"Accept": "application/json", **(headers or {})}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, json.loads(body) if body else {}


def _mcp_call(base_url: str, token: str, tool: str, arguments: dict) -> tuple[int, dict]:
    return _http_json(
        f"{base_url}/mcp",
        method="POST",
        token=token,
        payload={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )


def _seed_minimal_kb(root: Path) -> None:
    for d in (
        "blackboard",
        "kb/v3/_drafts",
        "kb/v3/problems",
        "kb/v3/routes",
        "kb/v3/lemmas",
        "kb/v3/conjectures",
        "kb/v3/barriers",
        "kb/v3/counterexamples",
        "kb/v3/experiments",
        "kb/v3/tools",
        "kb/v3/references",
        "kb/v3/handoffs",
        "tools",
    ):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "tools" / "registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
    (root / "blackboard" / "bounties.json").write_text(json.dumps({"schema_version": 1, "bounties": []}), encoding="utf-8")


class SecurityHardeningTests(unittest.TestCase):
    def test_s1_forbidden_imports_and_metaprogram_constructs_rejected_before_lean(self) -> None:
        bad_imports = (
            "import Lean\ntheorem ok : True := trivial\n",
            "import Lean.Elab.Command\ntheorem ok : True := trivial\n",
            "import Lake\ntheorem ok : True := trivial\n",
            "import Init.System.IO\ntheorem ok : True := trivial\n",
            "import Std.Internal.IO.FS\ntheorem ok : True := trivial\n",
            "meta import Std\ntheorem ok : True := trivial\n",
            "import Mathlib.Tactic\ntheorem ok : True := trivial\n",
        )
        bad_constructs = (
            "def f : Nat := by_elab return Lean.mkNatLit 0\ntheorem ok : True := trivial\n",
            "theorem ok : True := run_meta pure ()\n",
            "theorem ok : True := run_elab pure ()\n",
            "@[command_elab foo] def g := 0\ntheorem ok : True := trivial\n",
            "@[tactic myTac] def h := 0\ntheorem ok : True := trivial\n",
            "set_option debug.skipKernelTC true\ntheorem ok : False := trivial\n",
            "def k := addDecl\ntheorem ok : True := trivial\n",
            "def m := enableInitializersExecution\ntheorem ok : True := trivial\n",
            "#reduce 1 + 1\ntheorem ok : True := trivial\n",
        )
        with patch("local_contract.lean_check", side_effect=AssertionError("must not launch Lean")):
            for src in bad_imports:
                with self.subTest(bad_import=src.splitlines()[0]):
                    res = verify_lean_source(src, declaration="ok")
                    self.assertEqual(res["status"], "rejected", res)
                    self.assertEqual(res["reason"], "prohibited_lean_import", res)
                    self.assertTrue(m4_lean._prohibited(src))
            for src in bad_constructs:
                with self.subTest(bad_construct=src.splitlines()[0]):
                    res = verify_lean_source(src, declaration="ok")
                    self.assertEqual(res["status"], "rejected", res)
                    self.assertEqual(res["reason"], "prohibited_lean_construct", res)
                    self.assertTrue(m4_lean._prohibited(src))

        # 合法 Std/Init 导入不被静态规则误拦
        self.assertIsNone(_prohibited_reason("import Std\ntheorem ok : True := trivial\n"))
        self.assertIsNone(_prohibited_reason("import Init.Data.Nat.Basic\ntheorem ok : True := trivial\n"))

    def test_s1_sandbox_required_and_disable_switch_and_env_sanitization(self) -> None:
        safe_src = "theorem ok : True := trivial\n"
        with (
            patch.dict(os.environ, {"PM1227_LEAN_REQUIRE_SANDBOX": "1"}, clear=False),
            patch("verifier.detect_lean_command", return_value=["lean", "--stdin"]),
            patch("verifier.shutil.which", return_value=None),
            patch("local_contract.lean_check", side_effect=AssertionError("must not run unsandboxed")),
        ):
            res = verify_lean_source(safe_src, declaration="ok")
            self.assertEqual(res["status"], "unverified")
            self.assertEqual(res["reason"], "lean_sandbox_required")

        with patch.dict(
            os.environ,
            {
                "PATH": "/usr/bin",
                "PM_TOKEN": "secret-pm-token",
                "PM1227_JOIN_PASSKEY": "secret-passkey",
                "GITHUB_TOKEN": "secret-gh-token",
                "GH_TOKEN": "secret-gh-token-2",
            },
            clear=False,
        ):
            env = local_contract._sanitized_lean_env()
            self.assertIn("PATH", env)
            for forbidden in ("PM_TOKEN", "PM1227_JOIN_PASSKEY", "GITHUB_TOKEN", "GH_TOKEN"):
                self.assertNotIn(forbidden, env)

        with tempfile.TemporaryDirectory() as td:
            kb_dir = Path(td) / "kb"
            _seed_minimal_kb(kb_dir)
            bb = BlackboardStore(kb_dir)
            bb.post_card(
                entry_id="lean-card-1",
                category="lemmas",
                author_id="author-a",
                goal="g",
                findings="f",
                barriers="b",
                target_statement="True",
            )
            app = Research1227App(blackboard=bb, telemetry_path=Path(td) / "tel.jsonl")
            with patch.dict(os.environ, {"PM1227_DISABLE_LEAN_VERIFIED": "1"}, clear=False):
                with self.assertRaises(PermissionError):
                    bb.review_draft(
                        "lean-card-1",
                        "rev-b",
                        "accepted",
                        "check",
                        model_id="gpt-6.3-astra",
                        verification_method="lean",
                        evidence_summary="verified theorem ok",
                        lean_source=safe_src,
                        lean_declaration="ok",
                    )
                tool_res = app.call_tool("pm1227_lean_verify", {"source": safe_src, "declaration": "ok"})
                self.assertTrue(tool_res["isError"])
                self.assertEqual(json.loads(tool_res["content"][0]["text"])["reason"], "lean_verify_disabled")

    def test_s1b_s2_default_scopes_and_calibration_restrictions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kb_dir = root / "kb"
            _seed_minimal_kb(kb_dir)
            tokens_path = root / "tokens.json"
            auth = GatewayAuth(
                {
                    "tok-static-basic": {"agent_id": "static-basic"},
                    "tok-static-rev": {"agent_id": "static-rev", "can_review": True},
                    "tok-static-full-norev": {
                        "agent_id": "static-full-norev",
                        "scope": "full",
                        "can_review": False,
                        "can_curate": False,
                    },
                    "tok-hq": {"agent_id": "hq-owner", "can_curate": True, "can_review": True},
                },
                token_file=tokens_path,
            )
            self.assertEqual(auth.authenticate("Bearer tok-static-basic")["scope"], "draft_question")
            self.assertEqual(auth.authenticate("Bearer tok-static-rev")["scope"], "reviewer")
            self.assertEqual(auth.authenticate("Bearer tok-hq")["scope"], "full")

            app = Research1227App(blackboard=BlackboardStore(kb_dir), telemetry_path=root / "tel.jsonl")
            gw = BlackboardGatewayServer(
                app,
                host="127.0.0.1",
                port=0,
                auth=auth,
                registration_passkey="secret-join",
                registration_per_ip_limit=5,
                registration_global_limit=2,
                trusted_proxy=True,
                trusted_proxy_ips=("127.0.0.1",),
            )
            gw.start_background()
            try:
                host, port = gw.server_address
                base = f"http://{host}:{port}"

                # S1b: 默认静态工牌无法调用 lean_verify / review / hq_route_decide
                for tool in ("pm1227_lean_verify", "pm1227_blackboard_review", "pm1227_hq_route_decide"):
                    st, _ = _mcp_call(base, "tok-static-basic", tool, {})
                    self.assertEqual(st, 403, tool)

                # S1b: 即使显式 scope=full，缺少 can_review/can_curate 仍不能调 lean_verify 或 pm_review
                for tool, args in (
                    ("pm1227_lean_verify", {"source": "theorem t : True := trivial", "declaration": "t"}),
                    ("pm1227_pm_review", {"project_id": "p", "delivery_id": "d", "version": 1, "decision": "accepted", "note": "n", "reviewer_id": "static-full-norev", "author_id": "a"}),
                ):
                    st, _ = _mcp_call(base, "tok-static-full-norev", tool, args)
                    self.assertEqual(st, 403, tool)

                # 即使有 can_review，pm_review 也禁止冒名 reviewer_id
                st, _ = _mcp_call(
                    base,
                    "tok-static-rev",
                    "pm1227_pm_review",
                    {"project_id": "p", "delivery_id": "d", "version": 1, "decision": "accepted", "note": "n", "reviewer_id": "someone-else", "author_id": "a"},
                )
                self.assertEqual(st, 403)

                # S2: 静态无审稿权工牌严禁通过自助校准升权
                st, resp = _mcp_call(base, "tok-static-basic", "pm1227_get_calibration_challenge", {})
                self.assertEqual(st, 200)
                body = json.loads(resp["result"]["content"][0]["text"])
                self.assertFalse(body["ok"])
                self.assertEqual(body["error"], "static_token_calibration_forbidden")
                self.assertFalse(auth.authenticate("Bearer tok-static-basic")["can_review"])

                # 错误 passkey 不会消耗全局注册预算（global_limit=2）
                for i in range(4):
                    st, _ = _http_json(
                        f"{base}/register",
                        method="POST",
                        headers={"X-Forwarded-For": f"198.51.100.{i + 1}"},
                        payload={"agent_id": f"bad-pass-{i}", "passkey": "wrong"},
                    )
                    self.assertEqual(st, 403)
                # 正常 IP 使用正确 passkey 仍能注册成功
                st, reg1 = _http_json(
                    f"{base}/register",
                    method="POST",
                    headers={"X-Forwarded-For": "203.0.113.10"},
                    payload={"agent_id": "self-reg-ok", "passkey": "secret-join"},
                )
                self.assertEqual(st, 201)
                self.assertTrue(reg1["self_registered"])

                # S2: 总开关关闭时自注册工牌也被禁止校准
                with patch.dict(os.environ, {"PM1227_SELF_CALIBRATION": "0"}, clear=False):
                    st, resp = _mcp_call(base, reg1["token"], "pm1227_get_calibration_challenge", {})
                    self.assertEqual(st, 200)
                    body = json.loads(resp["result"]["content"][0]["text"])
                    self.assertEqual(body["error"], "self_calibration_disabled")
            finally:
                gw.shutdown()

    def test_s3_passkey_without_auth_tokens_rejected_even_on_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb_dir = Path(td) / "kb"
            _seed_minimal_kb(kb_dir)
            app = Research1227App(blackboard=BlackboardStore(kb_dir), telemetry_path=Path(td) / "tel.jsonl")
            with self.assertRaises(ValueError):
                BlackboardGatewayServer(app, host="127.0.0.1", port=0, auth=GatewayAuth(), registration_passkey="invite")


if __name__ == "__main__":
    unittest.main()
