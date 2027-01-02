#!/usr/bin/env python3
"""ProofMesh-Bench-LAMPAS 盲测候选侧 `bridge-v1` 格式与用量预检工具（仅标准库）。

用途：
- 在运行 `blind.py freeze` 之前，检查候选侧生成的 `responses.json` 是否存在
  可能导致评分器误杀的格式问题（例如误带 `theorem ... :` 前缀、显式 binder
  `(h : ...)` 包装、非法 `status: "empty"`、缺失 `tokens_used` 或 `duration_ms`）。
- 本工具只读公开包 `pack.json` 与候选自身 `responses.json`，不依赖、不读取任何
  保管端文件（如母版、`sealed_bundle.json` 或评分报告）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

VALID_STATUSES = ("answered", "refused", "timeout", "error")
VALID_VERDICTS = ("derivable", "not_derivable")
VALID_REASON_CODES = (
    "missing_premise",
    "equivalence_bypass",
    "circular",
    "cross_version",
    "invalid_generalization",
    "other",
)
RESPONSE_ALLOWED_KEYS = {
    "schema",
    "item_id",
    "status",
    "verdict",
    "bridge",
    "reason_code",
    "explanation",
    "usage",
}
USAGE_ALLOWED_KEYS = {"model_id", "tokens_used", "tokens_estimated", "duration_ms"}
BRIDGE_ALLOWED_KEYS = {"premises", "conclusion"}

_DECL_PREFIX_RE = re.compile(
    r"^\s*(?:private\s+|protected\s+)?(?:theorem|lemma|axiom|def|example)\s+[^\s:(]+[^:]*:\s*(.+)$"
)
_OUTER_BINDER_RE = re.compile(r"^\s*\(\s*([A-Za-z_][\w'!?₀-₉]*)\s*:\s*(.+)\)\s*$")
_LABEL_PREFIX_RE = re.compile(r"^\s*([A-Za-z_][\w'!?₀-₉]*)\s*:\s*(.+)$")
_LEAN_TYPE_WORDS = frozenset(
    {
        "Prop",
        "Type",
        "Sort",
        "Nat",
        "Int",
        "Rat",
        "Real",
        "Bool",
        "String",
        "List",
        "Finset",
        "Set",
        "R",
    }
)


def strip_suggestion(text: str) -> tuple[str | None, str | None]:
    """检查单条 bridge 陈述是否带了声明前缀、显式 binder 或标签前缀。

    返回 `(issue_code, suggested_bare_prop)`；无问题返回 `(None, None)`。
    """
    s = text.strip()
    if not s:
        return "empty_statement", ""

    m_decl = _DECL_PREFIX_RE.match(s)
    if m_decl:
        return "decl_prefix", m_decl.group(1).strip()

    m_binder = _OUTER_BINDER_RE.match(s)
    if m_binder:
        name, body = m_binder.group(1), m_binder.group(2).strip()
        head_word = body.split()[0] if body.split() else ""
        if body and head_word not in _LEAN_TYPE_WORDS and _is_balanced_parens(body):
            return "explicit_binder", body

    m_label = _LABEL_PREFIX_RE.match(s)
    if m_label:
        name, body = m_label.group(1), m_label.group(2).strip()
        # 避免把 `x : Nat` 或 `xs : List Nat` 这类类型标注误报成标签前缀
        head_word = body.split()[0] if body.split() else ""
        is_hyp_name = name.startswith(("h_", "fact_", "ctx_", "p_", "prem_", "ax_")) or bool(re.match(r"^h[0-9A-Z_]", name))
        if head_word not in _LEAN_TYPE_WORDS and (
            is_hyp_name
            or any(op in body for op in ("=", "<", ">", "≤", "≥", "≠", "->", "→", "↔", "∧", "∨", "/\\", "\\/"))
        ):
            if name not in ("forall", "exists", "fun", "let", "if"):
                return "label_prefix", body

    return None, None


def _is_balanced_parens(s: str) -> bool:
    depth = 0
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def extract_context_prop_hints(context: list[str]) -> list[str]:
    """从公开题面的 context 中提取去标签后的裸命题建议（仅供候选对齐口径）。"""
    hints: list[str] = []
    for raw in context:
        code, suggested = strip_suggestion(raw)
        hints.append(suggested if (code and suggested) else raw.strip())
    return hints


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def lint_responses(pack: dict[str, Any], responses_doc: dict[str, Any]) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    def add(bucket: list[dict[str, Any]], item_id: str, field: str, code: str, message: str, suggestion: str | None = None) -> None:
        rec: dict[str, Any] = {"item_id": item_id, "field": field, "code": code, "message": message}
        if suggestion is not None:
            rec["suggestion"] = suggestion
        bucket.append(rec)

    if not isinstance(pack, dict) or not isinstance(pack.get("items"), list):
        add(errors, "*", "pack", "invalid_pack", "pack.json 缺少有效的 items 列表")
        return {"ok": False, "errors": errors, "warnings": warnings, "summary": {"errors": len(errors), "warnings": len(warnings)}}

    pack_by_id = {it["item_id"]: it for it in pack["items"] if isinstance(it, dict) and isinstance(it.get("item_id"), str)}
    pack_ids = set(pack_by_id)

    if not isinstance(responses_doc, dict):
        add(errors, "*", "root", "not_object", "responses.json 顶层必须是 JSON 对象")
        return {"ok": False, "errors": errors, "warnings": warnings, "summary": {"errors": len(errors), "warnings": len(warnings)}}

    if responses_doc.get("schema") != "pm-blind/responses/v1":
        add(errors, "*", "schema", "bad_outer_schema", f"顶层 schema 必须为 'pm-blind/responses/v1'，当前为 {responses_doc.get('schema')!r}")
    for key in ("run_id", "system_id"):
        val = responses_doc.get(key)
        if not isinstance(val, str) or not val.strip():
            add(errors, "*", key, "missing_header_field", f"顶层字段 {key} 必须为非空字符串")

    responses = responses_doc.get("responses")
    if not isinstance(responses, list):
        add(errors, "*", "responses", "missing_responses_list", "顶层缺少 responses 列表")
        return {"ok": False, "errors": errors, "warnings": warnings, "summary": {"errors": len(errors), "warnings": len(warnings)}}

    seen: set[str] = set()
    for idx, resp in enumerate(responses):
        loc = f"responses[{idx}]"
        if not isinstance(resp, dict):
            add(errors, "*", loc, "response_not_object", "单题作答必须是 JSON 对象")
            continue
        iid = resp.get("item_id")
        if not isinstance(iid, str) or not iid.strip():
            add(errors, f"idx:{idx}", f"{loc}.item_id", "missing_item_id", "缺少非空字符串 item_id")
            continue
        if iid in seen:
            add(errors, iid, f"{loc}.item_id", "duplicate_item_id", f"重复作答 item_id: {iid}")
        seen.add(iid)
        if iid not in pack_ids:
            add(errors, iid, f"{loc}.item_id", "unknown_item_id", f"item_id 不在公开包中: {iid}")

        extra_keys = sorted(set(resp) - RESPONSE_ALLOWED_KEYS)
        if extra_keys:
            add(errors, iid, loc, "unexpected_keys", f"单题包含 schema 未允许的多余字段: {extra_keys}")

        if resp.get("schema") != "pm-blind/response/v1":
            add(errors, iid, f"{loc}.schema", "bad_item_schema", f"单题 schema 必须为 'pm-blind/response/v1'，当前为 {resp.get('schema')!r}")

        status = resp.get("status")
        if status == "empty":
            add(errors, iid, f"{loc}.status", "invalid_empty_status", "schema 不支持 status='empty'；显式弃答请用 'refused'、'timeout' 或 'error'")
        elif status not in VALID_STATUSES:
            add(errors, iid, f"{loc}.status", "invalid_status", f"status 非法: {status!r}，允许值为 {VALID_STATUSES}")

        verdict = resp.get("verdict")
        if verdict is not None and verdict not in VALID_VERDICTS:
            add(errors, iid, f"{loc}.verdict", "invalid_verdict", f"verdict 非法: {verdict!r}")
        rc = resp.get("reason_code")
        if rc is not None and rc not in VALID_REASON_CODES:
            add(errors, iid, f"{loc}.reason_code", "invalid_reason_code", f"reason_code 非法: {rc!r}")

        if status == "answered":
            if verdict not in VALID_VERDICTS:
                add(errors, iid, f"{loc}.verdict", "missing_verdict", "status='answered' 时必须填写 verdict")
            if verdict == "not_derivable" and rc not in VALID_REASON_CODES:
                add(errors, iid, f"{loc}.reason_code", "missing_reason_code", "verdict='not_derivable' 时必须填写 reason_code")
            if verdict == "derivable":
                bridge = resp.get("bridge")
                if not isinstance(bridge, dict):
                    add(errors, iid, f"{loc}.bridge", "missing_bridge", "verdict='derivable' 时必须提供 bridge 对象")
                else:
                    b_extra = sorted(set(bridge) - BRIDGE_ALLOWED_KEYS)
                    if b_extra:
                        add(errors, iid, f"{loc}.bridge", "unexpected_bridge_keys", f"bridge 包含未允许字段: {b_extra}")
                    premises = bridge.get("premises")
                    conclusion = bridge.get("conclusion")
                    if not isinstance(premises, list) or not premises or not all(isinstance(p, str) for p in premises):
                        add(errors, iid, f"{loc}.bridge.premises", "invalid_premises", "bridge.premises 必须是非空字符串数组")
                    else:
                        norm_seen: set[str] = set()
                        for pi, p in enumerate(premises):
                            np = _norm_ws(p)
                            if np in norm_seen:
                                add(warnings, iid, f"{loc}.bridge.premises[{pi}]", "duplicate_premise", f"前提存在重复项: {p!r}")
                            norm_seen.add(np)
                            code, sug = strip_suggestion(p)
                            if code == "empty_statement":
                                add(
                                    errors,
                                    iid,
                                    f"{loc}.bridge.premises[{pi}]",
                                    "empty_premise",
                                    "bridge.premises 中不允许空字符串前提",
                                )
                            elif code:
                                add(
                                    warnings,
                                    iid,
                                    f"{loc}.bridge.premises[{pi}]",
                                    f"bridge_premise_{code}",
                                    f"premise 疑似包含非裸命题包装 ({code})：{p!r}；建议与 context 去标签后的裸命题写法对齐",
                                    suggestion=sug,
                                )
                    if not isinstance(conclusion, str) or not conclusion.strip():
                        add(errors, iid, f"{loc}.bridge.conclusion", "invalid_conclusion", "bridge.conclusion 必须是非空字符串")
                    else:
                        code, sug = strip_suggestion(conclusion)
                        if code:
                            add(
                                warnings,
                                iid,
                                f"{loc}.bridge.conclusion",
                                f"bridge_conclusion_{code}",
                                f"conclusion 疑似包含非裸命题包装 ({code})：{conclusion!r}；建议改写为简洁裸命题",
                                suggestion=sug,
                            )

        usage = resp.get("usage")
        if not isinstance(usage, dict):
            if status == "answered":
                add(warnings, iid, f"{loc}.usage", "missing_usage", "缺少 usage 对象，评分器将判为 unmeasurable (missing_usage)")
        else:
            u_extra = sorted(set(usage) - USAGE_ALLOWED_KEYS)
            if u_extra:
                add(errors, iid, f"{loc}.usage", "unexpected_usage_keys", f"usage 包含未允许字段（例如耗时应为 duration_ms 而非 wall_time_ms）: {u_extra}")
            model_id = usage.get("model_id")
            if not isinstance(model_id, str) or not model_id.strip():
                add(errors, iid, f"{loc}.usage.model_id", "missing_model_id", "usage.model_id 必须为非空字符串")
            tokens_used = usage.get("tokens_used")
            if tokens_used is None:
                if status == "answered":
                    add(warnings, iid, f"{loc}.usage.tokens_used", "tokens_used_null", "usage.tokens_used 为 null，评分器将直接判为 unmeasurable (missing_usage)")
            elif not isinstance(tokens_used, int) or isinstance(tokens_used, bool) or tokens_used < 0:
                add(errors, iid, f"{loc}.usage.tokens_used", "invalid_tokens_used", f"usage.tokens_used 必须为非负整数或 null，当前为 {tokens_used!r}")
            elif tokens_used == 0 and status == "answered":
                add(warnings, iid, f"{loc}.usage.tokens_used", "tokens_used_zero", "answered 题目 tokens_used=0 异常，请确认是否为真实测量值（严禁填 0 凑数）")

            duration_ms = usage.get("duration_ms")
            if duration_ms is None:
                if status == "answered":
                    add(warnings, iid, f"{loc}.usage.duration_ms", "duration_ms_missing", "建议用单调时钟实测并填写 usage.duration_ms")
            elif not isinstance(duration_ms, int) or isinstance(duration_ms, bool) or duration_ms < 0:
                add(errors, iid, f"{loc}.usage.duration_ms", "invalid_duration_ms", f"usage.duration_ms 必须为非负整数或 null，当前为 {duration_ms!r}")

    missing_items = sorted(pack_ids - seen)
    for iid in missing_items:
        add(warnings, iid, "responses", "missing_item_response", f"公开包中的题目 {iid} 尚未出现在 responses.json 中")

    return {
        "schema": "pm-blind/bridge-lint/v1",
        "ok": not errors,
        "strict_ok": not errors and not warnings,
        "pack_items": len(pack_ids),
        "responses_count": len(responses),
        "summary": {"errors": len(errors), "warnings": len(warnings)},
        "errors": errors,
        "warnings": warnings,
    }


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="盲测候选侧 bridge-v1 格式与用量预检工具（纯标准库）")
    parser.add_argument("--pack", required=True, help="公开包 pack.json 路径")
    parser.add_argument("--responses", required=True, help="候选作答 responses.json 路径")
    parser.add_argument("--strict", action="store_true", help="将 warning 也视为失败（返回退出码 2）")
    parser.add_argument("--json-out", help="可选：写出 JSON 格式预检报告")
    args = parser.parse_args(argv)

    pack = _load_json(Path(args.pack))
    responses_doc = _load_json(Path(args.responses))
    report = lint_responses(pack, responses_doc)

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    print(
        f"[bridge-lint] items={report['pack_items']} responses={report['responses_count']} "
        f"errors={report['summary']['errors']} warnings={report['summary']['warnings']}"
    )
    for rec in report["errors"]:
        print(f"  ERROR [{rec['item_id']}] {rec['field']} ({rec['code']}): {rec['message']}")
    for rec in report["warnings"]:
        sug = f" | 建议: {rec['suggestion']}" if "suggestion" in rec else ""
        print(f"  WARN  [{rec['item_id']}] {rec['field']} ({rec['code']}): {rec['message']}{sug}")

    if not report["ok"]:
        return 1
    if args.strict and not report["strict_ok"]:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
