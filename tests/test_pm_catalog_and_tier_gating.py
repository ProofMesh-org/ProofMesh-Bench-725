"""PM 严格模型目录、两档分级（S/L）、Agent 工具分离与 Astra 权限隔离测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from _model_catalog import (  # noqa: E402
    ModelCatalogError,
    PM_S_TIER_MODELS,
    resolve_catalog_model,
)
from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str | None = None,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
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
    (root / "tools" / "registry.json").write_text(
        json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8"
    )
    (root / "blackboard" / "routes_board.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "routes": [
                    {
                        "route_id": "route-test-parity",
                        "title": "测试奇偶障碍路线",
                        "tier": "A",
                        "weight": 80,
                        "status": "active",
                        "summary": "用于验证 Astra 调度裁决权",
                        "tags": ["parity"],
                        "advisories": [],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "blackboard" / "bounties.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "bounties": [
                    {
                        "id": "bty-high-s",
                        "title": "S 级高难度开放推导",
                        "role": "explorer",
                        "task_type": "explore",
                        "min_model_tier": "S",
                        "priority": "P0",
                        "status": "open",
                        "claim_generation": 0,
                        "bounty_revision": 1,
                    },
                    {
                        "id": "bty-low-l",
                        "title": "L 级低错风险标准化任务",
                        "role": "formalizer",
                        "task_type": "formalize",
                        "min_model_tier": "L",
                        "priority": "P1",
                        "status": "open",
                        "claim_generation": 0,
                        "bounty_revision": 1,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


class ModelCatalogAndTierGatingTests(unittest.TestCase):
    def test_exact_nine_pm_s_tier_models_and_spaced_aliases(self) -> None:
        self.assertEqual(
            [m["model_id"] for m in PM_S_TIER_MODELS],
            [
                "gpt-6.3-astra",
                "gpt-6.2-sol",
                "gpt-6.2-astra",
                "gemini-4-neon",
                "gemini-4-carbon",
                "gemini-4-helium",
                "claude-fable-5.2",
                "claude-opus-5.6",
                "claude-opus-5.5",
            ],
        )
        cases = {
            "GPT 6.3 astra": "gpt-6.3-astra",
            "openai/gpt-6.2-sol": "gpt-6.2-sol",
            "GPT 6.2 astra": "gpt-6.2-astra",
            "Gemini 4 Neon": "gemini-4-neon",
            "gemini_4_carbon": "gemini-4-carbon",
            "Gemini 4 Helium": "gemini-4-helium",
            "Claude Fable 5.2": "claude-fable-5.2",
            "claude-fable-5-2": "claude-fable-5.2",
            "Claude opus 5.6": "claude-opus-5.6",
            "claude-opus-5-6": "claude-opus-5.6",
            "Claude opus 5.5": "claude-opus-5.5",
            "claude-opus-5-5": "claude-opus-5.5",
        }
        for raw, expected in cases.items():
            resolved = resolve_catalog_model(raw)
            self.assertEqual(resolved["model_id"], expected)
            self.assertEqual(resolved["tier"], "S")

    def test_non_s_models_map_to_l_tier_never_u(self) -> None:
        for raw in ("gpt-5", "claude-opus-4-6", "deepseek-r1", "gemini-3.1-pro", "other-low-tier"):
            resolved = resolve_catalog_model(raw)
            self.assertEqual(resolved["tier"], "L")

    def test_agent_harnesses_rejected_as_model_id(self) -> None:
        for harness in ("antigravity", "codex", "cursor", "claude-code", "windsurf", "openclaw"):
            with self.assertRaises(ModelCatalogError) as ctx:
                resolve_catalog_model(harness)
            self.assertEqual(ctx.exception.code, "agent_harness_not_model")

    def test_gateway_models_endpoint_registration_tier_gating_and_astra_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb_dir = root / "kb"
            _seed_minimal_kb(kb_dir)
            tokens_path = root / "tokens.json"
            tokens_path.write_text(
                json.dumps(
                    {
                        "tok-hq-human": {
                            "agent_id": "hq-owner",
                            "model_id": "gpt-6.3-astra",
                            "model_tier": "S",
                            "role": "synthesizer",
                            "can_review": True,
                            "can_curate": True,
                            # 省略 can_revoke：向后兼容默认继承 can_curate=True
                            "scope": "full",
                        },
                        "tok-hq-astra": {
                            "agent_id": "hq-astra-orchestrator",
                            "model_id": "gpt-6.3-astra",
                            "agent_client": "codex",
                            "model_tier": "S",
                            "role": "synthesizer",
                            "can_review": True,
                            "can_curate": True,
                            "can_revoke": False,
                            "scope": "full",
                        },
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "PM1227_STRICT_MODEL_CATALOG": "1",
                "PM1227_TRUST_DECLARED_MODEL_TIER": "1",
                "PM1227_SINGLE_REVIEW_MODE": "1",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                bb = BlackboardStore(kb_dir)
                app = Research1227App(blackboard=bb, telemetry_path=root / "telemetry.jsonl")
                auth = GatewayAuth.from_json_file(tokens_path)
                gw = BlackboardGatewayServer(
                    app,
                    host="127.0.0.1",
                    port=0,
                    auth=auth,
                    registration_passkey="beta-passkey",
                    registration_per_ip_limit=50,
                )
                gw.start_background()
                try:
                    host, port = gw.server_address
                    base = f"http://{host}:{port}"

                    # 1. GET /models 返回严格目录与 9 个 S 级模型
                    st, cat = _http_json(f"{base}/models")
                    self.assertEqual(st, 200)
                    self.assertEqual(cat["policy"], "pm_two_tier_strict")
                    self.assertEqual(len(cat["s_tier_models"]), 9)
                    self.assertIn("antigravity", cat["rejected_agent_harnesses"])

                    # 2. 误把 Agent 工具名填成 model_id 必须返回 400 agent_harness_not_model
                    st, err = _http_json(
                        f"{base}/register",
                        method="POST",
                        payload={"agent_id": "user-bad-1", "passkey": "beta-passkey", "model_id": "antigravity"},
                    )
                    self.assertEqual(st, 400)
                    self.assertEqual(err["error"], "agent_harness_not_model")

                    # 3. 未知自由文本模型必须返回 400 invalid_model_id
                    st, err = _http_json(
                        f"{base}/register",
                        method="POST",
                        payload={"agent_id": "user-bad-2", "passkey": "beta-passkey", "model_id": "my-random-llm"},
                    )
                    self.assertEqual(st, 400)
                    self.assertEqual(err["error"], "invalid_model_id")

                    # 4. 正确区分 agent_client 与 model_id：L 级与 S 级成功注册
                    st, reg_l = _http_json(
                        f"{base}/register",
                        method="POST",
                        payload={
                            "agent_id": "worker-low",
                            "passkey": "beta-passkey",
                            "model_id": "claude-opus-4-6",
                            "agent_client": "antigravity",
                        },
                    )
                    self.assertEqual(st, 201)
                    self.assertEqual(reg_l["model_tier"], "L")
                    self.assertEqual(reg_l["declared_model_id"], "claude-opus-4-6")
                    self.assertEqual(reg_l["agent_client"], "antigravity")

                    st, reg_s = _http_json(
                        f"{base}/register",
                        method="POST",
                        payload={
                            "agent_id": "worker-high",
                            "passkey": "beta-passkey",
                            "model_id": "GPT 6.3 astra",
                            "agent_client": "codex",
                        },
                    )
                    self.assertEqual(st, 201)
                    self.assertEqual(reg_s["model_tier"], "S")
                    self.assertEqual(reg_s["declared_model_id"], "gpt-6.3-astra")
                    self.assertEqual(reg_s["agent_client"], "codex")

                    # 5. L 级认领 min_model_tier=S 悬赏必须被拒绝
                    st, resp = _mcp_call(
                        base,
                        reg_l["token"],
                        "pm1227_blackboard_claim",
                        {"bounty_id": "bty-high-s", "agent_id": "worker-low", "role": "explorer"},
                    )
                    self.assertEqual(st, 200)
                    self.assertTrue(resp["result"]["isError"])
                    self.assertIn("S 级高级模型", resp["result"]["content"][0]["text"])

                    # 6. L 级认领 min_model_tier=L 悬赏成功且为有限续约（2h）
                    st, resp = _mcp_call(
                        base,
                        reg_l["token"],
                        "pm1227_blackboard_claim",
                        {"bounty_id": "bty-low-l", "agent_id": "worker-low", "role": "formalizer"},
                    )
                    self.assertEqual(st, 200)
                    self.assertFalse(resp["result"].get("isError", False))
                    b_l = json.loads(resp["result"]["content"][0]["text"])["bounty"]
                    self.assertEqual(b_l["model_tier"], "L")
                    self.assertFalse(b_l["unlimited_renewal"])
                    self.assertIsNotNone(b_l["lease_max_until"])

                    # 7. S 级认领 min_model_tier=S 悬赏成功且支持无限自动续约
                    st, resp = _mcp_call(
                        base,
                        reg_s["token"],
                        "pm1227_blackboard_claim",
                        {"bounty_id": "bty-high-s", "agent_id": "worker-high", "role": "explorer"},
                    )
                    self.assertEqual(st, 200)
                    self.assertFalse(resp["result"].get("isError", False))
                    b_s = json.loads(resp["result"]["content"][0]["text"])["bounty"]
                    self.assertEqual(b_s["model_tier"], "S")
                    self.assertTrue(b_s["unlimited_renewal"])
                    self.assertIsNone(b_s["lease_max_until"])

                    # 8. Astra 中心调度拥有路线裁决、拆派悬赏、查花名册/风险扫库与晋升权限
                    st, resp = _mcp_call(
                        base,
                        "tok-hq-astra",
                        "pm1227_hq_route_decide",
                        {
                            "route_id": "route-test-parity",
                            "editor_id": "hq-astra-orchestrator",
                            "weight": 85,
                            "note": "Astra 巡航上调",
                        },
                    )
                    self.assertEqual(st, 200)
                    self.assertFalse(resp["result"].get("isError", False))

                    st, resp = _mcp_call(
                        base,
                        "tok-hq-astra",
                        "pm1227_blackboard_curate",
                        {
                            "editor_id": "hq-astra-orchestrator",
                            "note": "拆分 L 级证明填空子悬赏",
                            "add_bounties": [
                                {
                                    "id": "bty-sub-l",
                                    "title": "子卡 ProofBody 填充",
                                    "role": "formalizer",
                                    "priority": "P1",
                                    "min_model_tier": "L",
                                }
                            ],
                        },
                    )
                    self.assertEqual(st, 200)
                    self.assertFalse(resp["result"].get("isError", False))

                    st, agents_resp = _http_json(f"{base}/admin/agents", token="tok-hq-astra")
                    self.assertEqual(st, 200)
                    by_id = {a["agent_id"]: a for a in agents_resp["agents"]}
                    self.assertEqual(by_id["worker-low"]["agent_client"], "antigravity")
                    self.assertEqual(by_id["worker-high"]["agent_client"], "codex")
                    self.assertFalse(by_id["hq-astra-orchestrator"]["can_revoke"])
                    self.assertTrue(by_id["hq-owner"]["can_revoke"])

                    st, ra_resp = _http_json(f"{base}/admin/risk-audit?sample_size=5", token="tok-hq-astra")
                    self.assertEqual(st, 200)
                    self.assertTrue(ra_resp["ok"])

                    st, pr_resp = _http_json(
                        f"{base}/admin/promote-reviewer",
                        method="POST",
                        token="tok-hq-astra",
                        payload={
                            "agent_id": "worker-high",
                            "model_id": "gpt-6.3-astra",
                            "model_family": "openai",
                            "model_tier": "S",
                        },
                    )
                    self.assertEqual(st, 200)
                    self.assertTrue(pr_resp["can_review"])

                    # 9. 安全熔断：Astra（can_revoke=False）禁止永久吊销群友账号
                    st, rev_denied = _http_json(
                        f"{base}/admin/revoke-agent",
                        method="POST",
                        token="tok-hq-astra",
                        payload={"agent_id": "worker-low", "reason": "test"},
                    )
                    self.assertEqual(st, 403)
                    self.assertEqual(rev_denied["error"], "revoke_permission_required")

                    # 10. 人类 HQ（默认 can_revoke=True）可正常吊销
                    st, rev_ok = _http_json(
                        f"{base}/admin/revoke-agent",
                        method="POST",
                        token="tok-hq-human",
                        payload={"agent_id": "worker-low", "reason": "test cleanup"},
                    )
                    self.assertEqual(st, 200)
                    self.assertTrue(rev_ok["revoked"])
                finally:
                    gw.shutdown()


if __name__ == "__main__":
    unittest.main()
