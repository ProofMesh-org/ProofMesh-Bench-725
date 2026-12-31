"""PM 对齐的严格模型目录、两档分级（S/L）与 Agent 客户端工具名识别（纯标准库）。

设计要点：
- 仅精确列出的 9 个 PM S 级模型属于 `S`（高级模型）；其余目录模型与 `other-low-tier` 一律归为 `L`（低级/其他模型），绝不产出未知档位 `U`；
- 明确区分 Agent 工具/客户端（如 `antigravity`、`codex`、`claude-code`、`cursor`）与真实底层模型名称（`model_id`）；
- 所有字符串归一化对大小写、空格、下划线与连字符宽松匹配（例如 `"GPT 6.3 astra"` -> `"gpt-6.3-astra"`）。
"""

from __future__ import annotations

import re
from typing import Any


class ModelCatalogError(ValueError):
    """模型目录校验失败（携带机器可读错误码）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# 用户确认的 9 个 PM S 级高级模型（二公唯一 S 级集合）。
_S_TIER_SPECS: tuple[dict[str, Any], ...] = (
    {
        "model_id": "gpt-6.3-astra",
        "display_name": "GPT 6.3 astra",
        "family": "openai",
        "aliases": ("gpt 6.3 astra", "gpt-6-3-astra", "gpt6.3-astra"),
    },
    {
        "model_id": "gpt-6.2-sol",
        "display_name": "GPT 6.2 sol",
        "family": "openai",
        "aliases": ("gpt 6.2 sol", "gpt-6-2-sol", "gpt6.2-sol"),
    },
    {
        "model_id": "gpt-6.2-astra",
        "display_name": "GPT 6.2 astra",
        "family": "openai",
        "aliases": ("gpt 6.2 astra", "gpt-6-2-astra", "gpt6.2-astra"),
    },
    {
        "model_id": "gemini-4-neon",
        "display_name": "Gemini 4 Neon",
        "family": "google",
        "aliases": ("gemini 4 neon",),
    },
    {
        "model_id": "gemini-4-carbon",
        "display_name": "Gemini 4 Carbon",
        "family": "google",
        "aliases": ("gemini 4 carbon",),
    },
    {
        "model_id": "gemini-4-helium",
        "display_name": "Gemini 4 Helium",
        "family": "google",
        "aliases": ("gemini 4 helium",),
    },
    {
        "model_id": "claude-fable-5.2",
        "display_name": "Claude Fable 5.2",
        "family": "anthropic",
        "aliases": ("claude fable 5.2", "claude-fable-5-2", "claude fable 5-2"),
    },
    {
        "model_id": "claude-opus-5.6",
        "display_name": "Claude opus 5.6",
        "family": "anthropic",
        "aliases": ("claude opus 5.6", "claude-opus-5-6", "claude opus 5-6"),
    },
    {
        "model_id": "claude-opus-5.5",
        "display_name": "Claude opus 5.5",
        "family": "anthropic",
        "aliases": ("claude opus 5.5", "claude-opus-5-5", "claude opus 5-5"),
    },
)

# 其余已收录模型统一归入 L 级（低级/其他模型），仅承担低错风险标准化任务。
_L_TIER_SPECS: tuple[dict[str, Any], ...] = (
    {"model_id": "gpt-5.4-pro", "display_name": "GPT 5.4 Pro", "family": "openai", "aliases": ("gpt-5-4-pro",)},
    {"model_id": "gpt-5.4", "display_name": "GPT 5.4", "family": "openai", "aliases": ("gpt-5-4",)},
    {"model_id": "gpt-5", "display_name": "GPT 5", "family": "openai", "aliases": ()},
    {"model_id": "o3", "display_name": "o3", "family": "openai", "aliases": ()},
    {"model_id": "o4-mini", "display_name": "o4-mini", "family": "openai", "aliases": ()},
    {"model_id": "gpt-4.1", "display_name": "GPT 4.1", "family": "openai", "aliases": ("gpt-4-1",)},
    {"model_id": "gpt-4o", "display_name": "GPT 4o", "family": "openai", "aliases": ()},
    {"model_id": "gemini-3.1-pro", "display_name": "Gemini 3.1 Pro", "family": "google", "aliases": ("gemini-3-1-pro",)},
    {"model_id": "gemini-3-pro", "display_name": "Gemini 3 Pro", "family": "google", "aliases": ()},
    {"model_id": "gemini-3-flash", "display_name": "Gemini 3 Flash", "family": "google", "aliases": ()},
    {"model_id": "gemini-2.5-pro", "display_name": "Gemini 2.5 Pro", "family": "google", "aliases": ("gemini-2-5-pro",)},
    {"model_id": "gemini-2.5-flash", "display_name": "Gemini 2.5 Flash", "family": "google", "aliases": ("gemini-2-5-flash",)},
    {"model_id": "claude-opus-4-6", "display_name": "Claude Opus 4.6", "family": "anthropic", "aliases": ("claude-opus-4.6",)},
    {"model_id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5", "family": "anthropic", "aliases": ("claude-sonnet-4.5",)},
    {"model_id": "claude-sonnet-4", "display_name": "Claude Sonnet 4", "family": "anthropic", "aliases": ()},
    {"model_id": "claude-haiku-4", "display_name": "Claude Haiku 4", "family": "anthropic", "aliases": ()},
    {"model_id": "deepseek-r1", "display_name": "DeepSeek R1", "family": "deepseek", "aliases": ()},
    {"model_id": "deepseek-v4.1-flash", "display_name": "DeepSeek V4.1 Flash", "family": "deepseek", "aliases": ("deepseek-v4-1-flash",)},
    {"model_id": "deepseek-v4", "display_name": "DeepSeek V4", "family": "deepseek", "aliases": ()},
    {"model_id": "deepseek-v3", "display_name": "DeepSeek V3", "family": "deepseek", "aliases": ()},
    {"model_id": "qwen3-max", "display_name": "Qwen3 Max", "family": "qwen", "aliases": ("qwen-3-max",)},
    {"model_id": "qwen3-coder", "display_name": "Qwen3 Coder", "family": "qwen", "aliases": ("qwen-3-coder",)},
    {"model_id": "kimi-k2", "display_name": "Kimi K2", "family": "moonshot", "aliases": ()},
    {"model_id": "glm-5", "display_name": "GLM-5", "family": "zhipu", "aliases": ()},
    {"model_id": "minimax-m2", "display_name": "MiniMax M2", "family": "minimax", "aliases": ()},
    {"model_id": "muse-spark", "display_name": "Muse Spark", "family": "other", "aliases": ()},
    {
        "model_id": "other-low-tier",
        "display_name": "Other Low-Tier Model (其他低级模型)",
        "family": "other",
        "aliases": ("other", "other-model", "other-l-tier"),
    },
)

# 常见的 Agent 工具/IDE/CLI 客户端名称（禁止作为底层 model_id 提交，应填入 agent_client）。
AGENT_HARNESS_NAMES: frozenset[str] = frozenset(
    {
        "antigravity",
        "antigravity-ide",
        "codex",
        "codex-cli",
        "claude-code",
        "cursor",
        "windsurf",
        "cline",
        "aider",
        "openclaw",
        "copilot",
        "github-copilot",
        "roo",
        "roo-code",
        "continue",
        "opencode",
        "trae",
        "kiro",
    }
)


def normalize_model_key(raw: str) -> str:
    """将模型名归一化为小写、连字符分隔键（剥离 provider/ 前缀）。"""
    text = str(raw or "").strip().casefold()
    if "/" in text:
        text = text.rsplit("/", 1)[-1].strip()
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text


def _build_entries() -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...], dict[str, dict[str, Any]]]:
    s_entries: list[dict[str, Any]] = []
    l_entries: list[dict[str, Any]] = []
    lookup: dict[str, dict[str, Any]] = {}

    def _register(spec: dict[str, Any], tier: str, bucket: list[dict[str, Any]]) -> None:
        entry = {
            "model_id": spec["model_id"],
            "display_name": spec["display_name"],
            "tier": tier,
            "family": spec["family"],
        }
        bucket.append(entry)
        candidates = (spec["model_id"], spec["display_name"], *spec.get("aliases", ()))
        for cand in candidates:
            key = normalize_model_key(cand)
            lookup[key] = entry
            # 额外支持点号/连字符互换匹配（如 5.6 <-> 5-6）
            lookup[key.replace(".", "-")] = entry

    for spec in _S_TIER_SPECS:
        _register(spec, "S", s_entries)
    for spec in _L_TIER_SPECS:
        _register(spec, "L", l_entries)

    return tuple(s_entries), tuple(l_entries), lookup


PM_S_TIER_MODELS, PM_L_TIER_MODELS, _CATALOG_LOOKUP = _build_entries()
PM_ALL_MODELS: tuple[dict[str, Any], ...] = PM_S_TIER_MODELS + PM_L_TIER_MODELS


def is_agent_harness(raw: str | None) -> bool:
    """判断输入是否为 Agent 工具/客户端名称（而非底层模型名）。"""
    if not isinstance(raw, str) or not raw.strip():
        return False
    return normalize_model_key(raw) in AGENT_HARNESS_NAMES


def resolve_catalog_model(raw_model_id: str | None) -> dict[str, Any]:
    """严格校验并解析目录模型；返回 `{model_id, display_name, tier, family}`。"""
    if not isinstance(raw_model_id, str) or not raw_model_id.strip():
        raise ModelCatalogError(
            "invalid_model_id",
            "必须从 GET /models 目录中选择有效的 model_id（禁止留空）",
        )
    if is_agent_harness(raw_model_id):
        raise ModelCatalogError(
            "agent_harness_not_model",
            f"{raw_model_id!r} 是 Agent 工具/客户端名称而非底层模型名；"
            "请将其填入 agent_client 字段，并从 GET /models 中选择真实底层 model_id",
        )
    key = normalize_model_key(raw_model_id)
    entry = _CATALOG_LOOKUP.get(key) or _CATALOG_LOOKUP.get(key.replace(".", "-"))
    if entry is None:
        raise ModelCatalogError(
            "invalid_model_id",
            f"未知模型 {raw_model_id!r}；请先请求 GET /models 从官方目录选择准确 model_id"
            "（非 S 级其他模型可选 other-low-tier）",
        )
    return dict(entry)


def catalog_payload() -> dict[str, Any]:
    """构造 `GET /models` 返回的结构化 JSON。"""
    return {
        "ok": True,
        "schema_version": 1,
        "policy": "pm_two_tier_strict",
        "tiers": {
            "S": "高级模型（仅限下列 9 个 PM S 级模型）：按时心跳可无限续约，可认领 S/L 全部悬赏、锁 Lean 规格、深度推导与独立审稿。",
            "L": "低级/其他模型（其余目录模型及 other-low-tier）：长任务累计上限 2 小时（短任务 90 分钟），仅可认领 min_model_tier=L 的低错风险标准化任务。",
        },
        "agent_client_note": (
            "注册时请将 Agent 客户端/工具名（如 antigravity、codex、claude-code、cursor）填入 agent_client 字段，"
            "切勿填入 model_id。"
        ),
        "rejected_agent_harnesses": sorted(AGENT_HARNESS_NAMES),
        "s_tier_models": [dict(m) for m in PM_S_TIER_MODELS],
        "l_tier_models": [dict(m) for m in PM_L_TIER_MODELS],
        "models": [dict(m) for m in PM_ALL_MODELS],
    }
