"""Strict, versioned inputs shared by the custodian, auditor and scorer."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

SCHEMA = "proofmesh/m4-relay/v1"
ARMS = ("A", "B", "C")
GRACE_MINUTES = 15
TARGETS = {
    "handover_comprehension_min": ("<=", 5.0),
    "known_deadend_repeat_reduction_vs_B": (">=", 0.50),
    "retrieval_top5_hit_rate": (">=", 0.90),
    "cross_agent_verified_reuse_rate": (">=", 0.50),
    "unreviewed_used_as_fact_count": ("==", 0),
    "upstream_version_traceability_rate": ("==", 1.0),
    "joint_subgoals_closed_count": (">=", 1),
}
FRONTIER = (
    "understood", "route", "obstacle 1", "overcame 1", "obstacle 2", "overcame 2",
    "new lemma", "Lean checked", "reused", "closed",
)
CONTROL_KEYS = ("model", "version", "tier", "effort", "budget_minutes")
SHA = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_']*")
TOKEN_PAIRS = (("input_tokens", "output_tokens"), ("prompt_tokens", "completion_tokens"), ("input", "output"))
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_tokens", "total_tokens", "telemetry_source")


def require(condition: Any, message: str) -> None:
    if not condition:
        raise ValueError(message)


def fields(obj: Any, required: str, optional: str = "") -> None:
    require(isinstance(obj, dict), "expected a JSON object")
    missing = set(required.split()) - obj.keys()
    extra = obj.keys() - set((required + " " + optional).split())
    require(not missing and not extra, f"missing fields {sorted(missing)}, unexpected fields {sorted(extra)}")


def text(value: Any) -> str:
    require(isinstance(value, str) and value.strip() and "\x00" not in value, "nonempty text required")
    return value


def identifier(value: Any) -> str:
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", text(value)) and ".." not in value,
            "invalid identifier")
    return value


def strings(items: Any) -> list[str]:
    require(isinstance(items, list) and all(text(v) for v in items), "expected a list of strings")
    require(len(set(items)) == len(items), "duplicate list item")
    return items


def timestamp(raw: str) -> datetime:
    require(text(raw).endswith("Z") and "T" in raw, "UTC timestamp with Z required")
    return datetime.fromisoformat(raw)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def millis(start: str, finish: str) -> int:
    delta = timestamp(finish) - timestamp(start)
    require(delta.total_seconds() >= 0, "timestamp order")
    return delta // timedelta(milliseconds=1)


def monotonic_duration_ms(
    start_ns: int | None,
    end_ns: int | None,
    start_iso: str,
    finish_iso: str,
) -> tuple[int, bool, int]:
    """优先使用 UTC 差值；若发生系统时钟回退且有单调时钟，返回非负单调耗时与回退标记。"""
    delta = timestamp(finish_iso) - timestamp(start_iso)
    utc_ms = delta // timedelta(milliseconds=1)
    if delta.total_seconds() >= 0:
        return utc_ms, False, 0
    if type(start_ns) is int and type(end_ns) is int and end_ns >= start_ns:
        mono_ms = (end_ns - start_ns) // 1_000_000
        return mono_ms, True, abs(utc_ms)
    raise ValueError("timestamp order")


def token_count(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, dict):
        require(all(type(x) is int and x >= 0 for x in value.values()), "invalid token breakdown")
        totals = {value[k] for k in ("total_tokens", "total") if k in value}
        components = value.keys() - {"total_tokens", "total"}
        if components:
            # Unknown fields and partial/mixed provider pairs must never be silently
            # discarded in favour of a smaller declared total.
            require(any(components == set(pair) for pair in TOKEN_PAIRS),
                    "expected one complete input/output token pair")
            totals.add(sum(value[k] for k in components))
        require(len(totals) == 1, "missing or inconsistent token total")
        value = totals.pop()
    require(type(value) is int and value > 0, "tokens must be positive or null when unknown")
    return value


def _normalize_source(ref: Any) -> dict:
    require(isinstance(ref, dict), "source must be an object")
    aliases = {"id", "baton_id", "upstream_baton_id", "kb_card_id", "card_id"}
    ids = [ref[k] for k in aliases if k in ref]
    require(len(ids) <= 1, "conflicting source identifiers")
    source_id = ids[0] if ids else ref.get("id")
    require(source_id is not None, "source needs an upstream or card id")
    path = ref.get("path", ref.get("file_path", ref.get("card_path")))
    digest = ref.get("sha256", ref.get("file_sha256", ref.get("card_sha256")))
    declaration = ref.get("declaration", ref.get("lean_declaration"))
    if path is None and declaration:
        path = f"lean://{source_id}"
    if digest is None and declaration:
        digest = "0" * 64
    require(path is not None and digest is not None, "source needs path and sha256")
    version = ref.get("version", 1)
    require(type(version) is int and version > 0, "invalid upstream version")
    result = dict(id=text(source_id), version=version, path=text(path), sha256=text(digest),
                  use=ref.get("use"))
    require(SHA.fullmatch(result["sha256"]) and result["use"] in ("fact", "hypothesis"),
            "invalid structured source")
    for key in ("kind", "baton_id", "upstream_baton_id", "kb_card_id", "card_id", "declaration", "lean_declaration"):
        if key in ref:
            result[key] = text(ref[key])
    return result


def _normalize_token_telemetry(value: Any) -> dict | None:
    if value is None:
        return None
    require(isinstance(value, dict) and set(value) == set(TOKEN_FIELDS), "invalid token telemetry fields")
    require(all(type(value[k]) is int and value[k] >= 0 for k in TOKEN_FIELDS[:4]), "invalid token telemetry counts")
    require(value["total_tokens"] == value["input_tokens"] + value["output_tokens"]
            and value["cached_tokens"] <= value["input_tokens"], "inconsistent token telemetry")
    text(value["telemetry_source"])
    return dict(value)


def validate_plan(plan: dict) -> None:
    fields(plan, "run_id model version tier effort budget_minutes baton_ids max_token_ratio "
                 "subgoals challenge calibration")
    identifier(plan["run_id"])
    for k in CONTROL_KEYS[:-1]:
        text(plan[k])
    require(type(plan["budget_minutes"]) is int and plan["budget_minutes"] > 0, "invalid budget")
    ratio = plan["max_token_ratio"]
    require(type(ratio) in (int, float) and math.isfinite(ratio) and ratio > 0, "invalid token cap")
    ids = strings(plan["baton_ids"])
    require(len(ids) >= 2 and len({identifier(i).lower() for i in ids}) == len(ids),
            "need distinct batons including final synthesis")
    text(plan["challenge"])
    text(plan["calibration"])
    goals = plan["subgoals"]
    require(isinstance(goals, dict) and goals, "empty subgoal matrix")
    for key, goal in goals.items():
        identifier(key)
        fields(goal, "statement domain conditions quantifiers")
        for v in goal.values():
            text(v)
        require("\n" not in goal["statement"], "use a single Lean proposition per subgoal")


def validate_eval(suite: dict) -> None:
    queries = suite["queries"]
    require(isinstance(queries, list) and queries, "empty retrieval suite")
    strings([q["id"] for q in queries])
    for q in queries:
        text(q["query"])
        require(q.get("expect_zero_hits") is True or strings(q.get("expected_ids", []))
                or q.get("expect_needs_recheck_id"), "unlabelled query")
    require(any(q.get("expected_ids") and not q.get("expect_zero_hits") for q in queries)
            and any(q.get("expect_zero_hits") is True for q in queries)
            and any(q.get("unconditional_only") is True for q in queries),
            "retrieval suite needs positive, zero-hit and unconditional cases")


def validate_observation(raw: dict, arm: str, agent: str, plan: dict) -> dict:
    """Custodian observations never enter the next prompt or plain Git history."""
    fields(raw, "first_substantive_action_at tokens_used truncated stop_reason attempted_routes "
                "review_files review claims", "source sources handoff finished_at token_telemetry heartbeat_phase heartbeat")
    obs = raw.copy()
    token_count(obs["tokens_used"])
    obs["token_telemetry"] = _normalize_token_telemetry(obs.get("token_telemetry"))
    if obs["token_telemetry"] is not None:
        require(obs["tokens_used"] is None or token_count(obs["tokens_used"]) == obs["token_telemetry"]["total_tokens"],
                "tokens_used disagrees with telemetry")
        obs["tokens_used"] = obs["token_telemetry"]["total_tokens"]
    require(type(obs["truncated"]) is bool, "truncated must be boolean")
    if obs["truncated"]:
        text(obs["stop_reason"])
    else:
        require(obs["stop_reason"] is None, "unexpected stop_reason")
        timestamp(obs["first_substantive_action_at"])
    strings(obs["attempted_routes"])
    require(strings(obs["review_files"]) or obs["truncated"], "missing review material")
    review = obs["review"]
    if review is not None:
        fields(review, "reviewer_id decision note", "lean_path declaration")
        require(identifier(review["reviewer_id"]) != agent, "self-review")
        require(review["decision"] in ("accepted", "refuted", "needs_revision"), "invalid review")
        text(review["note"])
        if "lean_path" in review or "declaration" in review:
            require(arm == "C" and review["decision"] == "accepted"
                    and review["lean_path"] in obs["review_files"] and review["lean_path"].endswith(".lean")
                    and NAME.fullmatch(text(review["declaration"])), "invalid verification request")
    require(("source" in obs) != ("sources" in obs), "supply source or sources") if "source" in obs or "sources" in obs else None
    if "source" in obs:
        obs["sources"] = [obs.pop("source")]
    if "sources" not in obs:
        obs["sources"] = []
        obs["source_traceability_warning"] = "legacy_observation_without_sources"
    require(isinstance(obs["sources"], list), "expected a sources list")
    obs["sources"] = [_normalize_source(ref) for ref in obs["sources"]]
    strings([ref["id"] for ref in obs["sources"]])
    require(isinstance(obs["claims"], list), "expected claims list")
    for claim in obs["claims"]:
        fields(claim, "path declaration", "goal_id statement replay source_id claim_id")
        require(claim["path"] in obs["review_files"] and claim["path"].endswith(".lean"),
                "claim must be a delivered Lean proof in the review packet")
        require(NAME.fullmatch(text(claim["declaration"])), "invalid Lean name")
        require(("goal_id" in claim) != ("statement" in claim), "specify goal_id or a lemma statement")
        if "goal_id" in claim:
            require(claim["goal_id"] in plan["subgoals"], "unregistered goal")
        else:
            require("\n" not in text(claim["statement"]), "single-line proposition required")
        if "claim_id" in claim:
            identifier(claim["claim_id"])
        if "source_id" in claim:
            require(claim["source_id"] in [r["id"] for r in obs["sources"]], "claim references missing source")
        if "replay" in claim:
            replay = claim["replay"]
            fields(replay, "source_id dependency redo_by redo_proof")
            require(replay["source_id"] in [r["id"] for r in obs["sources"]], "missing replay source")
            require(NAME.fullmatch(text(replay["dependency"])), "invalid dependency name")
            identifier(replay["redo_by"])
            text(replay["redo_proof"])
    if arm == "C" and not obs["truncated"]:
        handoff = obs["handoff"]
        fields(handoff, "goal findings assumptions evidence barriers next_steps",
               "conditionality delivery_kind title refutes tags target_statement")
        targets = {text(handoff["target_statement"]).strip()} if "target_statement" in handoff else set()
        if review and "lean_path" in review:
            for claim in obs["claims"]:
                if (claim["path"], claim["declaration"]) == (review["lean_path"], review["declaration"]):
                    # The custodian's matching formal claim or the pre-registered goal fixes the type.
                    statement = (plan["subgoals"][claim["goal_id"]]["statement"]
                                 if "goal_id" in claim else claim["statement"])
                    targets.add(text(statement).strip())
            require(len(targets) <= 1, "target_statement conflicts with the reviewed claim")
            if targets:
                obs["handoff"] = dict(handoff, target_statement=targets.pop())
        for k in ("goal", "findings", "barriers"):
            text(handoff[k])
        for k in ("assumptions", "evidence", "next_steps", "refutes", "tags"):
            strings(handoff.get(k, []))
    else:
        require("handoff" not in obs or arm == "C", "handoff is C-only")
    from .telemetry import blocked_heartbeat_alert
    phase = obs.get("heartbeat_phase")
    if "heartbeat" in obs:
        require(isinstance(obs["heartbeat"], dict), "heartbeat must be an object")
        phase = obs["heartbeat"].get("phase", phase)
    obs["heartbeat_alert"] = blocked_heartbeat_alert(phase)
    return obs
