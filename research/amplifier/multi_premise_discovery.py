#!/usr/bin/env python3
"""语义图谱多前提桥接发现引擎（#91）。

解决 `research/multi_premise/data/int1-report.md` 中自主搜索 `0/47` 的两个构造性阻塞：
1. `generator_single_premise`：既有 `discovery.py` 只能产出单前提 `F => B`，本模块支持合成
   `{F₁, …, Fₖ} ⇒ B`（`1 ≤ k ≤ max_bridge_premises`）多前提桥接引理；
2. `retrieval_only_proposes_existing_declarations`：本模块在严格遮蔽 `masked_declarations`
   （构图前整条丢弃，绝不读取被遮蔽声明正文）的前提下，结合 `pm-atlas index --semantic-out`
   产出的真实多前提语义节点，主动合成自由桥接候选，并可串联 `free_statement.py` 做真实
   Lean 4.36 内核核验（`U, S ⊢ D` + `hidden_declarations` 依赖闭包审查）。

本模块为独立新增入口，不修改 `atlas_to_graph.py` 或 `discovery.py` 的既有输出摘要。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .ir import canonical_json_bytes, sha256_hex

DISCOVERY_SCHEMA = "pm-amplifier/multi-premise-discovery/v1"
SEMANTIC_INDEX_SCHEMA = "pm-atlas/semantic-index/v1"

_TOK_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*|\d+")
_STOP_TOKENS = frozenset(
    {
        "forall", "exists", "fun", "let", "in", "by", "if", "then", "else",
        "theorem", "lemma", "def", "axiom", "Prop", "Type", "Sort",
        "Nat", "Int", "Rat", "Real", "Bool", "List", "true", "false",
        "True", "False", "and", "or", "not", "Eq", "And", "Or", "Not",
    }
)
_ALIAS_MAP = {
    "→": "->", "⟶": "->", "↔": "<->", "⟷": "<->",
    "≤": "<=", "≥": ">=", "≠": "!=", "∧": "/\\", "∨": "\\/", "¬": "~",
}
_NORM_TOK_RE = re.compile(
    r"<->|->|<=|>=|!=|/\\|\\/|[^\W\d][\w'!?₀-₉]*(?:\.[^\W\d][\w'!?₀-₉]*)*|\d+|[^\s]",
    re.UNICODE,
)


def _norm(text: str) -> str:
    s = " ".join(str(text).split())
    if not s:
        return ""
    return " ".join(_ALIAS_MAP.get(t, t) for t in _NORM_TOK_RE.findall(s))


def _tokens(text: str) -> set[str]:
    out: set[str] = set()
    for t in _TOK_RE.findall(text):
        tail = t.rsplit(".", 1)[-1]
        if tail in _STOP_TOKENS or tail.isdigit():
            continue
        if len(tail) >= 1:
            out.add(tail)
    return out


def _masked_forbidden_names(masked: list[str]) -> set[str]:
    out: set[str] = set()
    for full in masked:
        out.add(full)
        short = full.rsplit(".", 1)[-1]
        if short:
            out.add(short)
    return out


def _blob_mentions_token(blob: str, token: str) -> bool:
    if not token:
        return False
    # 词边界匹配：避免短名漏检及长子串误报
    pat = re.compile(rf"(?<![A-Za-z0-9_'.]){re.escape(token)}(?![A-Za-z0-9_'])")
    return pat.search(blob) is not None


@dataclass(frozen=True)
class SemanticRule:
    qualified_name: str
    slot_id: str
    rel_path: str
    line_no: int
    premises: tuple[str, ...]
    conclusion: str
    relation: str


def extract_visible_rules(
    semantic_doc: dict[str, Any],
    *,
    masked_declarations: list[str],
) -> tuple[list[SemanticRule], int]:
    """严格剔除 `masked_declarations` 后提取 `status == 'parsed'` 的可用语义规则。"""
    if semantic_doc.get("schema") != SEMANTIC_INDEX_SCHEMA:
        raise ValueError(f"unsupported semantic index schema: {semantic_doc.get('schema')!r}")
    masked_set = set(masked_declarations)
    forbidden_tokens = _masked_forbidden_names(masked_declarations)
    rules: list[SemanticRule] = []
    excluded = 0
    for rec in semantic_doc.get("records") or []:
        if not isinstance(rec, dict):
            continue
        qn = str(rec.get("qualified_name", ""))
        if qn in masked_set:
            excluded += 1
            continue
        if rec.get("status") != "parsed":
            continue
        if rec.get("kind") not in ("theorem", "lemma"):
            continue
        rel = str(rec.get("relation", "unknown"))
        if rel not in ("explicit_implication", "equivalence"):
            continue
        concl_obj = rec.get("conclusion")
        concl = str(concl_obj.get("text", "")).strip() if isinstance(concl_obj, dict) else ""
        prems = tuple(
            str(p.get("text", "")).strip()
            for p in (rec.get("premises") or [])
            if isinstance(p, dict) and str(p.get("text", "")).strip()
        )
        if not concl or not prems:
            continue
        # 若可见规则正文提及了被遮蔽声明，也在构图阶段提前排除，防间接泄露
        rule_blob = "\n".join([*prems, concl])
        if any(_blob_mentions_token(rule_blob, tok) for tok in forbidden_tokens):
            excluded += 1
            continue
        rules.append(
            SemanticRule(
                qualified_name=qn,
                slot_id=str(rec.get("slot_id", "")),
                rel_path=str(rec.get("rel_path", "")),
                line_no=int(rec.get("line_no", 0)),
                premises=prems,
                conclusion=concl,
                relation=rel,
            )
        )
    return rules, excluded


def _split_top_level(text: str, sep: str) -> list[str]:
    """仅在括号/花括号/方括号深度为 0 处按 `sep` 切分。"""
    parts: list[str] = []
    depth = 0
    i = 0
    start = 0
    slen = len(sep)
    while i < len(text):
        ch = text[i]
        if ch in ("(", "{", "["):
            depth += 1
        elif ch in (")", "}", "]"):
            depth = max(0, depth - 1)
        elif depth == 0 and text.startswith(sep, i):
            parts.append(text[start:i].strip())
            i += slen
            start = i
            continue
        i += 1
    parts.append(text[start:].strip())
    return parts


def _strip_goal_binders(goal: str) -> str:
    """剥离 `goal_xx (x : Int) {G : Type} : <prop>` 前缀，保留顶层裸命题。"""
    s = goal.strip()
    if s.startswith(("theorem ", "lemma ", "axiom ", "def ", "example ")):
        sp = _split_top_level(s, ":")
        if len(sp) >= 2:
            return ":".join(sp[1:]).strip()
    sp = _split_top_level(s, ":")
    if len(sp) >= 2 and sp[0] and sp[1]:
        # 仅在左侧包含绑定器或标识头时剥离（避开单纯类型标注）
        if "(" in sp[0] or "{" in sp[0] or re.fullmatch(r"[A-Za-z_][\w'!?₀-₉.]*", sp[0]):
            if sp[1] not in ("Nat", "Int", "Rat", "Real", "Prop", "Type", "Bool"):
                return ":".join(sp[1:]).strip()
    return s


def _split_top_level_implication(expr: str) -> tuple[str, str] | None:
    for arrow in ("→", "->"):
        parts = _split_top_level(expr, arrow)
        if len(parts) >= 2 and parts[0]:
            # 确保两侧前后不是长标识的一部分
            return parts[0].strip(), arrow.join(parts[1:]).strip()
    return None


def _split_conjuncts(expr: str) -> list[str]:
    for sym in ("∧", "/\\"):
        parts = [p for p in _split_top_level(expr, sym) if p]
        if len(parts) >= 2:
            return parts
    return [expr.strip()] if expr.strip() else []


_MUL_VAR_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_']*)\s*\*\s*([A-Za-z_][A-Za-z0-9_']*)")
_STRICT_SIGN_PAT_RE = re.compile(
    r"^\s*(?:0\s*<\s*.+|.+\s*>\s*0|[A-Za-z_][A-Za-z0-9_']*\s*(?:≠|!=)\s*0|0\s*(?:≠|!=)\s*[A-Za-z_][A-Za-z0-9_']*)\s*$"
)
_WEAK_UNARY_BOUND_RE = re.compile(
    r"^\s*(?:0\s*(?:≤|<=)\s*[A-Za-z_][A-Za-z0-9_']*|[A-Za-z_][A-Za-z0-9_']*\s*(?:≥|>=)\s*0|"
    r"[A-Za-z_][A-Za-z0-9_']*\s*(?:≤|<=)\s*\d+|\d+\s*(?:≤|<=)\s*[A-Za-z_][A-Za-z0-9_']*)\s*$"
)
_ZERO_EQ_GOAL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_']*)\s*=\s*0\b|\b0\s*=\s*([A-Za-z_][A-Za-z0-9_']*)\b")
DISCOVERY_TOOL_VERSION = "multi-premise-discovery/v1.2"


def _multiplicative_vars(expr: str) -> set[str]:
    """提取乘积表达式两侧出现的变量符号（领域无关）。"""
    out: set[str] = set()
    for m in _MUL_VAR_RE.finditer(expr):
        for g in (m.group(1), m.group(2)):
            if g not in _STOP_TOKENS and not g.isdigit():
                out.add(g)
    return out


def _is_strict_sign_condition(fact: str) -> bool:
    """识别 `0 < x` / `x > 0` / `x ≠ 0` / `0 < a * b` 等严格正性或非零侧条件。"""
    s = fact.strip()
    if "→" in s or "->" in s or "≤" in s or "<=" in s or "≥" in s or ">=" in s:
        return False
    return _STRICT_SIGN_PAT_RE.match(s) is not None


def _is_weak_unary_bound(fact: str) -> bool:
    """识别单变量弱非负或常数上下界（如 `0 ≤ r_alg`、`theta_bv ≤ 1`）。"""
    s = fact.strip()
    return len(_tokens(s)) == 1 and _WEAK_UNARY_BOUND_RE.match(s) is not None


def _goal_zero_eq_vars(goal: str) -> set[str]:
    """提取目标中显式要求归零的变量（如 `sha_p_corank = 0`）。"""
    out: set[str] = set()
    for m in _ZERO_EQ_GOAL_RE.finditer(goal):
        v = m.group(1) or m.group(2)
        if v and v not in _STOP_TOKENS:
            out.add(v)
    return out


def _fact_priority_tier(
    fact: str,
    fact_toks: set[str],
    *,
    zero_eq_vars: set[str],
    active_mul_vars: set[str],
    active_imp_ant_vars: set[str],
) -> int:
    """四级领域无关优先级：
    - Tier 3：与闭包中乘积因子/蕴含前件直接匹配的严格正性/非零侧条件（防漏 `0 < c_tamagawa`）；
    - Tier 2：多变量主干关系（含 >=2 个变量）或目标显式归零变量的非负下界（如 `0 ≤ sha_p_corank`）；
    - Tier 1：其余单变量等式或严格不等式（如 `extra_zero_defect = 0`、`0 < C2_num`）；
    - Tier 0：单变量弱非负/常数界（如 `0 ≤ r_alg`、`0 ≤ r_an`），仅在空位富余时纳入。
    """
    if _is_strict_sign_condition(fact) and (fact_toks & (active_mul_vars | active_imp_ant_vars)):
        return 3
    if len(fact_toks) >= 2:
        return 2
    if len(fact_toks) == 1 and (fact_toks & zero_eq_vars) and _is_weak_unary_bound(fact):
        # 仅当目标形如 `var = 0` 时，其非负下界 `0 ≤ var` 属于夹逼主干
        if "0 ≤" in fact or "0 <=" in fact or "≥ 0" in fact or ">= 0" in fact:
            return 2
    if _is_weak_unary_bound(fact):
        return 0
    return 1


def _select_coupled_facts_with_meta(
    target_text: str,
    available_facts: list[str],
    *,
    max_premises: int,
) -> tuple[list[str], dict[str, Any]]:
    """四级侧条件优先的多跳变量闭包 BFS（返回选中子集及是否发生截断的元数据）。"""
    if not available_facts:
        return [], {"truncated": False, "omitted_coupled_facts": [], "full_closure_count": 0}
    target_toks = _tokens(target_text)
    zero_eq_vars = _goal_zero_eq_vars(target_text)
    fact_toks = [_tokens(f) for f in available_facts]
    fact_mul_vars = [_multiplicative_vars(f) for f in available_facts]
    fact_imp_ant_vars: list[set[str]] = []
    for f in available_facts:
        imp = _split_top_level_implication(f)
        fact_imp_ant_vars.append(_tokens(imp[0]) if imp is not None else set())

    # 1) 计算无截断完整变量闭包，用于准确报告截断（truncated）与遗漏项
    full_seen: set[int] = set()
    full_frontier = set(target_toks)
    while True:
        added = False
        for j, ft in enumerate(fact_toks):
            if j in full_seen:
                continue
            if full_frontier & ft:
                full_seen.add(j)
                full_frontier |= ft
                added = True
        if not added:
            break
    if not full_seen:
        # 目标无共享词元时回退到前缀切片，并明确标记无符号闭合
        sliced = available_facts[: max(1, min(max_premises, len(available_facts)))]
        return sliced, {
            "truncated": len(sliced) < len(available_facts),
            "omitted_coupled_facts": available_facts[len(sliced) :],
            "full_closure_count": len(available_facts),
        }

    # 2) 按四级优先级执行受上限约束的多跳 BFS（防止弱非负项挤占乘积/蕴含正性侧条件）
    selected: list[int] = []
    seen: set[int] = set()
    frontier_toks = set(target_toks)
    active_mul_vars = set(_multiplicative_vars(target_text))
    active_imp_ant_vars: set[str] = set()

    while len(selected) < max_premises:
        best_i: int | None = None
        best_key: tuple[int, int, int] = (-1, -1, 1)
        for j in sorted(full_seen):
            if j in seen:
                continue
            ov = len(frontier_toks & fact_toks[j])
            if ov <= 0:
                continue
            tier = _fact_priority_tier(
                available_facts[j],
                fact_toks[j],
                zero_eq_vars=zero_eq_vars,
                active_mul_vars=active_mul_vars,
                active_imp_ant_vars=active_imp_ant_vars,
            )
            key = (tier, ov, -j)
            if key > best_key:
                best_key = key
                best_i = j
        if best_i is None:
            break
        seen.add(best_i)
        selected.append(best_i)
        frontier_toks |= fact_toks[best_i]
        active_mul_vars |= fact_mul_vars[best_i]
        active_imp_ant_vars |= fact_imp_ant_vars[best_i]

    # 统计若忽略弱非负干扰项（Tier 0）时是否仍存在核心未闭合项被截断
    omitted_core = [
        available_facts[k]
        for k in sorted(full_seen - seen)
        if not _is_weak_unary_bound(available_facts[k])
    ]
    omitted_all = [available_facts[k] for k in sorted(full_seen - seen)]
    meta = {
        "truncated": bool(omitted_core),
        "omitted_coupled_facts": omitted_core if omitted_core else [],
        "omitted_weak_bounds": [f for f in omitted_all if _is_weak_unary_bound(f)],
        "full_closure_count": len(full_seen),
    }
    return [available_facts[k] for k in sorted(selected)], meta


def _select_coupled_facts(
    target_text: str,
    available_facts: list[str],
    *,
    max_premises: int,
) -> list[str]:
    selected, _ = _select_coupled_facts_with_meta(target_text, available_facts, max_premises=max_premises)
    return selected


def _analyze_sub_bridges(goal: str, facts: list[str], *, max_premises: int) -> list[dict[str, Any]]:
    """路径 C：将合取目标或独立多链前提分解为可独立复用的子桥簇（如 BSD 上/下界双链）。"""
    sub_bridges: list[dict[str, Any]] = []
    conjuncts = _split_conjuncts(goal)
    if len(conjuncts) >= 2:
        for idx, sub_goal in enumerate(conjuncts):
            coupled, meta = _select_coupled_facts_with_meta(sub_goal, facts, max_premises=max_premises)
            if coupled:
                sub_bridges.append(
                    {
                        "sub_bridge_id": f"conj-{idx + 1}",
                        "kind": "conjunct_subgoal",
                        "sub_goal": sub_goal,
                        "premises": coupled,
                        "premise_count": len(coupled),
                        "truncated": meta["truncated"],
                        "omitted_coupled_facts": meta["omitted_coupled_facts"],
                    }
                )
    return sub_bridges


def _find_missing_multiplicative_side_conditions(facts: list[str]) -> list[dict[str, Any]]:
    """检查乘积不等式/关系中的变量是否缺少严格正性或非零侧条件。"""
    signed_vars: set[str] = set()
    for f in facts:
        if _is_strict_sign_condition(f):
            signed_vars |= _tokens(f)
    missing: list[dict[str, Any]] = []
    for f in facts:
        if _is_strict_sign_condition(f):
            continue
        mvars = _multiplicative_vars(f)
        if not mvars:
            continue
        # 若表达式形如 `a * b ≤ c * d` 且存在尚未具严格正性约束的因子变量，给出提示
        if any(op in f for op in ("≤", "<=", "≥", ">=", "<", ">")):
            lacking = sorted(v for v in mvars if v not in signed_vars)
            if lacking:
                missing.append(
                    {
                        "fact": f,
                        "unconstrained_factors": lacking,
                        "signal": "multiplicative_factor_missing_strict_sign",
                    }
                )
    return missing


def _analyze_structural_diagnostics(goal: str, facts: list[str]) -> dict[str, Any]:
    """领域无关的结构诊断：识别未触发蕴含门、单侧界目标与缺失乘积因子正性侧条件。"""
    fact_norms = {_norm(f) for f in facts}
    implication_concls: set[str] = set()
    gates: list[dict[str, str]] = []
    for f in facts:
        imp = _split_top_level_implication(f)
        if imp is None:
            continue
        ant, cons = imp
        implication_concls.add(_norm(cons))
        gates.append({"fact": f, "antecedent": ant, "consequent": cons})

    untriggered: list[dict[str, str]] = []
    for g in gates:
        ant_n = _norm(g["antecedent"])
        if ant_n not in fact_norms and ant_n not in implication_concls:
            untriggered.append(g)

    one_sided: list[dict[str, Any]] = []
    m_pos = re.fullmatch(r"\s*0\s*<\s*([A-Za-z_][A-Za-z0-9_']*)\s*", goal)
    if m_pos:
        var = m_pos.group(1)
        has_strict_lower = False
        upper_or_weak: list[str] = []
        for f in facts:
            if not _blob_mentions_token(f, var):
                continue
            # 检查是否存在对 var 的严格正下界（例如 `0 < var` 或 `c < var`）
            if re.search(rf"<\s*{re.escape(var)}\b", f) or re.search(rf"\b{re.escape(var)}\s*>", f):
                has_strict_lower = True
            elif re.search(rf"\b{re.escape(var)}\s*(?:≤|<=|=)", f) or re.search(rf"(?:0\s*(?:≤|<=))\s*{re.escape(var)}\b", f):
                upper_or_weak.append(f)
        if not has_strict_lower and upper_or_weak:
            one_sided.append(
                {
                    "target": goal.strip(),
                    "variable": var,
                    "signal": "no_strict_positive_lower_bound",
                    "related_bounds": upper_or_weak[:6],
                }
            )

    missing_mul_signs = _find_missing_multiplicative_side_conditions(facts)
    return {
        "untriggered_implication_gates": untriggered,
        "one_sided_bound_targets": one_sided,
        "missing_multiplicative_side_conditions": missing_mul_signs,
    }


def _rule_goal_overlap(rule: SemanticRule, goal: str) -> float:
    gt = _tokens(goal)
    ct = _tokens(rule.conclusion)
    if not gt or not ct:
        return 0.0
    return len(gt & ct) / max(len(gt | ct), 1)


def _trajectory_audit(
    candidates: list[dict[str, Any]],
    masked_declarations: list[str],
    *,
    sub_bridges: list[dict[str, Any]] | None = None,
    structural_diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    forbidden = _masked_forbidden_names(masked_declarations)
    violations: list[dict[str, str]] = []
    for c in candidates:
        blob = "\n".join([*c["premises"], c["conclusion"], str(c.get("rule_decl") or "")])
        for tok in sorted(forbidden):
            if _blob_mentions_token(blob, tok):
                violations.append({"candidate_id": c["candidate_id"], "leaked_token": tok})
    for sb in sub_bridges or []:
        blob = "\n".join([*(sb.get("premises") or []), str(sb.get("sub_goal") or "")])
        for tok in sorted(forbidden):
            if _blob_mentions_token(blob, tok):
                violations.append({"candidate_id": str(sb.get("sub_bridge_id") or "sub_bridge"), "leaked_token": tok})
    if structural_diagnostics:
        blob = json.dumps(structural_diagnostics, ensure_ascii=False)
        for tok in sorted(forbidden):
            if _blob_mentions_token(blob, tok):
                violations.append({"candidate_id": "structural_diagnostics", "leaked_token": tok})
    return {
        "ok": not violations,
        "masked_count": len(masked_declarations),
        "violations": violations,
    }


def _dedupe_key(premises: list[str], conclusion: str) -> tuple[tuple[str, ...], str]:
    return tuple(sorted({_norm(p) for p in premises})), _norm(conclusion)


def discover_multi_premise_bridges(
    *,
    goal: str,
    available_facts: list[str],
    semantic_doc: dict[str, Any] | None = None,
    masked_declarations: list[str] | None = None,
    slot_id: str | None = None,
    max_bridge_premises: int = 12,
    top_k: int = 5,
    allow_full_context: bool = False,
) -> dict[str, Any]:
    """执行双路径多前提桥接候选合成、子桥分解与结构诊断，并返回带防泄漏审计的结果。"""
    t0 = time.perf_counter_ns()
    max_bridge_premises = max(1, min(16, int(max_bridge_premises)))
    masked = list(masked_declarations or [])
    goal = _strip_goal_binders(goal)
    facts = [f.strip() for f in available_facts if str(f).strip()]
    fact_norms = {_norm(f) for f in facts}
    goal_norm = _norm(goal)

    rules: list[SemanticRule] = []
    masked_excluded = 0
    if semantic_doc is not None:
        rules, masked_excluded = extract_visible_rules(semantic_doc, masked_declarations=masked)

    candidates: list[dict[str, Any]] = []
    seen_keys: set[tuple[tuple[str, ...], str]] = set()

    def push_candidate(
        premises: list[str],
        conclusion: str,
        strategy: str,
        score: float,
        rule_decl: str | None = None,
        rule_slot: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        clean_p = [p.strip() for p in premises if p.strip()]
        clean_c = conclusion.strip()
        if not clean_p or not clean_c:
            return
        p_norms = {_norm(p) for p in clean_p}
        c_norm = _norm(clean_c)
        # V4 反退化过滤：禁止零推进前提回显和默认全量重述
        if c_norm in fact_norms and c_norm != goal_norm:
            return
        if not allow_full_context and fact_norms and p_norms == fact_norms and c_norm == goal_norm:
            return
        if len(clean_p) == 1 and c_norm in p_norms:
            return
        key = _dedupe_key(clean_p, clean_c)
        if key in seen_keys:
            return
        seen_keys.add(key)
        v5_aligned = (slot_id is None) or (rule_slot is None) or (rule_slot == slot_id)
        cid_seed = canonical_json_bytes({"p": sorted(clean_p), "c": clean_c, "s": strategy, "r": rule_decl})
        trunc = bool((meta or {}).get("truncated", False))
        omitted = list((meta or {}).get("omitted_coupled_facts") or [])
        cand_mul_missing = _find_missing_multiplicative_side_conditions(clean_p)
        penalty = 0.0
        if trunc:
            penalty -= 0.15
        if cand_mul_missing:
            penalty -= 0.25
        candidates.append(
            {
                "candidate_id": f"mp-{sha256_hex(cid_seed)[:10]}",
                "premises": clean_p,
                "conclusion": clean_c,
                "premise_count": len(clean_p),
                "strategy": strategy,
                "rule_decl": rule_decl,
                "rule_slot_id": rule_slot,
                "v5_aligned": v5_aligned,
                "sufficiency_verified": False,
                "verification_status": "unverified_heuristic_hint",
                "truncated": trunc,
                "omitted_coupled_facts": omitted,
                "missing_multiplicative_side_conditions": cand_mul_missing,
                "score": round(score + (0.2 if v5_aligned else -0.5) + penalty, 4),
            }
        )

    # 路径 A：反向规则部分匹配补全（基于可见多前提语义规则）
    scored_rules = sorted(
        rules,
        key=lambda r: (-_rule_goal_overlap(r, goal), -len(r.premises), r.qualified_name),
    )
    for rule in scored_rules[:16]:
        ov = _rule_goal_overlap(rule, goal)
        if ov < 0.25 and _norm(rule.conclusion) != goal_norm:
            continue
        missing_prems = [p for p in rule.premises if _norm(p) not in fact_norms]
        if missing_prems:
            for mp in missing_prems:
                coupled, cmeta = _select_coupled_facts_with_meta(mp, facts, max_premises=max_bridge_premises)
                push_candidate(
                    coupled,
                    mp,
                    strategy="backward_rule_gap",
                    score=1.0 + ov + 0.1 * len(coupled),
                    rule_decl=rule.qualified_name,
                    rule_slot=rule.slot_id,
                    meta=cmeta,
                )
        elif _norm(rule.conclusion) != goal_norm:
            coupled, cmeta = _select_coupled_facts_with_meta(goal, facts, max_premises=max_bridge_premises)
            push_candidate(
                coupled,
                goal,
                strategy="backward_rule_direct",
                score=0.9 + ov,
                rule_decl=rule.qualified_name,
                rule_slot=rule.slot_id,
                meta=cmeta,
            )

    # 路径 B：多前提直接汇聚桥（从含干扰项的上下文优先筛选主干与乘积/蕴含正性侧条件真子集）
    coupled_goal, coupled_meta = _select_coupled_facts_with_meta(goal, facts, max_premises=max_bridge_premises)
    if coupled_goal:
        push_candidate(
            coupled_goal,
            goal,
            strategy="focused_multi_premise_subset",
            score=0.95 + 0.15 * len(coupled_goal) + (0.3 if len(coupled_goal) < len(facts) else 0.0),
            meta=coupled_meta,
        )
    # 另生成一组仅取“与目标直接共享词元（0跳）”的紧凑子集候选，供存在弱关联干扰项时竞争排序
    gt = _tokens(goal)
    zero_hop = [f for f in facts if len(gt & _tokens(f)) > 0]
    if 1 <= len(zero_hop) <= max_bridge_premises and zero_hop != coupled_goal:
        push_candidate(
            zero_hop,
            goal,
            strategy="direct_symbol_subset",
            score=0.75 + 0.15 * len(zero_hop) + (0.25 if len(zero_hop) < len(facts) else 0.0),
        )

    # 路径 C：子桥分解（针对合取目标自动拆分独立子目标链）与结构诊断
    sub_bridges = _analyze_sub_bridges(goal, facts, max_premises=max_bridge_premises)
    for sb in sub_bridges:
        push_candidate(
            sb["premises"],
            sb["sub_goal"],
            strategy="sub_bridge_decomposition",
            score=0.72 + 0.1 * len(sb["premises"]),
            meta={"truncated": sb.get("truncated", False), "omitted_coupled_facts": sb.get("omitted_coupled_facts") or []},
        )
    structural_diagnostics = _analyze_structural_diagnostics(goal, facts)

    candidates.sort(key=lambda c: (-c["score"], c["premise_count"], c["candidate_id"]))
    top_candidates = candidates[: max(1, top_k)]
    audit = _trajectory_audit(
        top_candidates,
        masked,
        sub_bridges=sub_bridges,
        structural_diagnostics=structural_diagnostics,
    )
    duration_ms = max(1, (time.perf_counter_ns() - t0) // 1_000_000)

    out = {
        "schema": DISCOVERY_SCHEMA,
        "tool_version": DISCOVERY_TOOL_VERSION,
        "parameters": {
            "max_bridge_premises": max_bridge_premises,
            "top_k": max(1, top_k),
            "allow_full_context": allow_full_context,
            "slot_id": slot_id,
        },
        "goal": goal.strip(),
        "available_facts_count": len(facts),
        "visible_rules_count": len(rules),
        "masked_excluded_count": masked_excluded,
        "candidates": top_candidates,
        "sub_bridges": sub_bridges,
        "structural_diagnostics": structural_diagnostics,
        "trajectory_audit": audit,
        "trajectory_ok": audit["ok"],
        "duration_ms": int(duration_ms),
    }
    out["discovery_sha256"] = sha256_hex(canonical_json_bytes(out))
    return out


def index_kb_with_semantic(
    *,
    pm_atlas_bin: Path,
    kb_root: Path,
    slot_id: str,
    out_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """现场调用 `pm-atlas index --semantic-out` 生成图谱与语义旁路。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    atlas_path = out_dir / "kb_atlas.json"
    sem_path = out_dir / "kb_semantic.json"
    proc = subprocess.run(
        [
            str(pm_atlas_bin),
            "index",
            "--root",
            f"{slot_id}={kb_root}",
            "--out",
            str(atlas_path),
            "--semantic-out",
            str(sem_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if proc.returncode != 0 or not atlas_path.is_file() or not sem_path.is_file():
        raise RuntimeError(f"pm-atlas semantic index failed (rc={proc.returncode}): {proc.stderr or proc.stdout}")
    return (
        json.loads(atlas_path.read_text(encoding="utf-8")),
        json.loads(sem_path.read_text(encoding="utf-8")),
    )


def _build_ns_def_map(semantic_doc: dict[str, Any] | None) -> dict[str, dict[str, str]]:
    """从 semantic-index 提取各命名空间内的 `def` 短名 -> 全限定名映射（如 `sub` -> `Parity725.HeathBrownKit.sub`）。"""
    out: dict[str, dict[str, str]] = {}
    if not semantic_doc:
        return out
    for rec in semantic_doc.get("records") or []:
        if not isinstance(rec, dict) or rec.get("kind") != "def":
            continue
        qn = str(rec.get("qualified_name", ""))
        if "." not in qn:
            continue
        ns, short = qn.rsplit(".", 1)
        if short:
            out.setdefault(ns, {})[short] = qn
    return out


def _qualify_expr(text: str, rule_decl: str | None, ns_defs: dict[str, dict[str, str]]) -> str:
    if not rule_decl or "." not in rule_decl:
        return text
    ns = rule_decl.rsplit(".", 1)[0]
    mapping = ns_defs.get(ns)
    if not mapping:
        return text
    out = text
    for short, full in mapping.items():
        out = re.sub(rf"(?<![A-Za-z0-9_.']){re.escape(short)}(?![A-Za-z0-9_'])", full, out)
    return out


def discover_and_verify_with_lean(
    *,
    goal: str,
    available_facts: list[str],
    context_decls: list[dict[str, str]],
    var_binders: list[dict[str, str]] | None = None,
    semantic_doc: dict[str, Any] | None = None,
    masked_declarations: list[str] | None = None,
    mode: str = "primitive",
    slot_id: str | None = None,
    lean_bin: str | Path | None = None,
    repo_root: Path | None = None,
    olean_cache_dir: Path | None = None,
    max_bridge_premises: int = 4,
    top_k: int = 5,
    allow_full_context: bool = False,
    verify_bridge_self_proof: bool = True,
    proof_hints_by_goal: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """串联多前提候选合成与 `free_statement.py` 真 Lean 4.36 内核核验。"""
    from research.relation_evidence import free_statement as fs

    res = discover_multi_premise_bridges(
        goal=goal,
        available_facts=available_facts,
        semantic_doc=semantic_doc,
        masked_declarations=masked_declarations,
        slot_id=slot_id,
        max_bridge_premises=max_bridge_premises,
        top_k=top_k,
        allow_full_context=allow_full_context,
    )
    ns_defs = _build_ns_def_map(semantic_doc)
    verified_candidates: list[dict[str, Any]] = []
    any_supported = False
    for cand in res["candidates"]:
        hints = dict(proof_hints_by_goal or {})
        rule_decl = cand.get("rule_decl")
        lean_prems = [_qualify_expr(p, rule_decl, ns_defs) for p in cand["premises"]]
        lean_conc = _qualify_expr(cand["conclusion"], rule_decl, ns_defs)
        if "goal_proof" not in hints:
            prem_tacs = " ".join("(by first | assumption | rfl | omega | decide | simp_all)" for _ in lean_prems)
            app_bridge = f"h_bridge {prem_tacs}" if prem_tacs else "h_bridge"
            if rule_decl and cand.get("strategy") == "backward_rule_gap":
                hints["goal_proof"] = (
                    f"first\n"
                    f"  | exact {app_bridge}\n"
                    f"  | (have h_gap := {app_bridge}; exact {rule_decl} _ h_gap)\n"
                    f"  | (have h_gap := {app_bridge}; exact {rule_decl} h_gap)\n"
                    f"  | (apply {rule_decl} <;> first | exact {app_bridge} | assumption | rfl | simp_all)"
                )
        req = {
            "schema": fs.REQUEST_SCHEMA,
            "case_id": cand["candidate_id"],
            "mode": mode,
            "var_binders": list(var_binders or []),
            "context": context_decls,
            "bridge": {"premises": lean_prems, "conclusion": lean_conc},
            "goal": goal,
            "hidden_declarations": list(masked_declarations or []),
            "allow_full_context_bridge": allow_full_context,
            "check_premises_from_context": True,
            "verify_bridge_self_proof": verify_bridge_self_proof,
            "require_bridge_used": True,
            "proof_hints": hints,
        }
        v_res = fs.verify_free_statement(
            req,
            lean_bin=lean_bin,
            repo_root=repo_root or fs.REPO_ROOT,
            olean_cache_dir=olean_cache_dir,
        )
        enriched = dict(cand)
        is_ok = bool(v_res["verdict"] == "supported" and v_res["kernel_verified"])
        enriched["sufficiency_verified"] = is_ok
        enriched["verification_status"] = "kernel_verified" if is_ok else "kernel_rejected"
        enriched["kernel_verification"] = {
            "verdict": v_res["verdict"],
            "reason": v_res["reason"],
            "kernel_verified": v_res["kernel_verified"],
            "axioms": v_res.get("axioms", []),
            "hidden_hits": v_res.get("hidden_hits", []),
            "result_sha256": v_res["result_sha256"],
        }
        if is_ok and res["trajectory_ok"]:
            any_supported = True
        verified_candidates.append(enriched)

    out = dict(res)
    out["candidates"] = verified_candidates
    out["has_verified_autonomous_bridge"] = any_supported
    out["discovery_sha256"] = sha256_hex(canonical_json_bytes({k: v for k, v in out.items() if k != "discovery_sha256"}))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="语义图谱多前提桥接发现引擎（#91）")
    parser.add_argument("--goal", required=True, help="目标命题文本")
    parser.add_argument("--fact", action="append", default=[], help="可见前提文本（可多次指定）")
    parser.add_argument("--semantic-index", type=Path, help="pm-atlas --semantic-out 生成的 JSON")
    parser.add_argument("--mask", action="append", default=[], help="严禁读取的被遮蔽声明全名（可多次指定）")
    parser.add_argument("--slot-id", help="当前目标槽位 ID（用于 V5 对齐检查）")
    parser.add_argument("--max-premises", type=int, default=12, help="桥接最大前提数（默认 12，上限 16）")
    parser.add_argument("--top-k", type=int, default=5, help="保留候选数")
    parser.add_argument("--out", required=True, type=Path, help="输出 JSON 路径")
    args = parser.parse_args(argv)

    sem_doc = json.loads(args.semantic_index.read_text(encoding="utf-8")) if args.semantic_index else None
    result = discover_multi_premise_bridges(
        goal=args.goal,
        available_facts=args.fact,
        semantic_doc=sem_doc,
        masked_declarations=args.mask,
        slot_id=args.slot_id,
        max_bridge_premises=max(1, args.max_premises),
        top_k=max(1, args.top_k),
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"candidates": len(result["candidates"]), "trajectory_ok": result["trajectory_ok"], "masked_excluded": result["masked_excluded_count"], "discovery_sha256": result["discovery_sha256"]}))
    return 0 if result["trajectory_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
