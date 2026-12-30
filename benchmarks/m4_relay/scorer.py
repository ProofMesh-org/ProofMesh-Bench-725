"""Pre-registered M4 comparisons. All rates are fractions. Undefined is never a pass."""

from __future__ import annotations

import operator
from pathlib import Path
from statistics import mean

from benchmarks.blind.blindlib.canonical import digest_obj

from .blinding import verify_blind
from .manifest import checked, commit, inventory, read_run, stage, write
from .replay_audit import read_audit, source_metrics
from .reviews import resolve
from .schema import ARMS, SCHEMA, TARGETS, millis, require, timestamp, token_count
from .telemetry import atlas_query_contribution, blocked_heartbeat_alert, token_telemetry_coverage
from .workspace import history, interrupted_lineage


def _economics(rows: list[dict]) -> dict:
    totals = [token_count(r["tokens_used"]) for r in rows]
    start = min((r["started_at"] for r in rows), key=timestamp, default=None)
    finish = max((r["finished_at"] for r in rows), key=timestamp, default=None)
    return dict(cumulative_baton_ms=sum(r["wall_clock_ms"] for r in rows),
                elapsed_wall_clock_ms=millis(start, finish) if rows else None,
                tokens_used=sum(totals) if totals and None not in totals else None)


def _arm(rows: list[dict], included: set[str]) -> dict:
    chosen = [r for r in rows if r["baton_id"] in included]
    later = [r for r in rows[1:] if r["baton_id"] in included]
    times = [r["handover_ms"] for r in later]
    accepted = {r["baton_id"] for r in chosen[:-1] if r["accepted"]}
    reused, closed, joint = set(), set(), set()
    for r in chosen:
        for c in r["claims"]:
            goal = c["goal_id"]
            replay = c["replay"]
            if (r["accepted"] and c["kernel_checked"] and replay and replay["verified"]
                    and replay.get("dependency_in_proof")
                    and replay.get("dependency_replacement", {}).get("routine_failed")
                    and replay["source_id"] in accepted):
                reused.add(replay["source_id"])
                if goal and goal not in closed:
                    joint.add(goal)
            if goal and c["kernel_checked"]:
                closed.add(goal)
    repeats = sum(bool(r["known_barrier_repeats"]) for r in later)
    atlas = atlas_query_contribution(chosen)
    token_coverage = token_telemetry_coverage(chosen)
    blocked = [r["baton_id"] for r in chosen if (r.get("heartbeat_alert") or {}).get("alert")
               or blocked_heartbeat_alert(r.get("heartbeat_phase")).get("alert")]
    return dict(
        n=len(chosen), handovers=len(later),
        handover_comprehension_min=mean(times) / 60_000 if times and None not in times else None,
        known_deadend_repeat_rate=repeats / len(later) if later else None,
        repeated_batons=repeats, eligible_deliveries=sorted(accepted), verified_reuse=sorted(reused),
        cross_agent_verified_reuse_rate=len(reused) / len(accepted) if accepted else None,
        lean_clean=all(r["lean_clean"] for r in chosen), closed=sorted(closed),
        replay_goals=sorted(joint), atlas_query_contribution=atlas,
        token_telemetry_coverage=token_coverage, blocked_heartbeat_alerts=blocked,
        **source_metrics(chosen), **_economics(chosen))


def _compare(audits: dict, included: dict, resolved: dict, *, endpoints: bool) -> dict:
    arms = {a: _arm(audits[a]["batons"], included[a]) for a in ARMS}
    b, c = arms["B"], arms["C"]
    baseline, rate = b["known_deadend_repeat_rate"], c["known_deadend_repeat_rate"]
    reduction = (baseline - rate) / baseline if baseline and rate is not None else None
    retrieval = audits["C"]["retrieval"]
    delta, joint = None, set()
    if endpoints and set(resolved) == set(ARMS):
        delta = resolved["C"]["frontier_depth"] - resolved["B"]["frontier_depth"]
        if delta > 0 and resolved["C"]["frontier_depth"] == 9:
            joint = set(c["replay_goals"]) & set(resolved["C"]["verified_goals"])
            for control in ("A", "B"):
                joint.difference_update(arms[control]["closed"], resolved[control]["verified_goals"])
    values = dict(
        handover_comprehension_min=c["handover_comprehension_min"],
        known_deadend_repeat_reduction_vs_B=reduction,
        retrieval_top5_hit_rate=retrieval["hit_passed"] / retrieval["hit_cases"] if endpoints else None,
        cross_agent_verified_reuse_rate=c["cross_agent_verified_reuse_rate"],
        unreviewed_used_as_fact_count=c["unreviewed_used_as_fact_count"] if c["n"] else None,
        upstream_version_traceability_rate=c["upstream_traceability_rate"],
        joint_subgoals_closed_count=len(joint) if delta is not None else None,
    )
    ratio = c["tokens_used"] / b["tokens_used"] if b["tokens_used"] and c["tokens_used"] else None
    all_rows = [r for a in ARMS for r in audits[a]["batons"] if r["baton_id"] in included[a]]
    return dict(arms=arms, metrics=values, atlas_query_contribution=arms["C"]["atlas_query_contribution"],
                token_telemetry_coverage={a: row["token_telemetry_coverage"] for a, row in arms.items()},
                frontier_depth_delta_C_minus_B=delta,
                joint_goals=sorted(joint), token_ratio_C_over_B=ratio,
                tokens_per_joint_goal=c["tokens_used"] / len(joint) if joint and c["tokens_used"] else None,
                totals=_economics(all_rows))


def evaluate(plan: dict, audits: dict, review: dict) -> dict:
    ids = set(plan["baton_ids"])
    excluded = [{"arm": a, "baton_id": r["baton_id"], "stop_reason": r["stop_reason"]}
                for a in ARMS for r in audits[a]["batons"] if r["truncated"]]
    lineage = {arm: interrupted_lineage(audits[arm]["batons"]) for arm in ARMS}
    omitted = lineage["B"].keys() | lineage["C"].keys()
    included = {"A": ids - lineage["A"].keys(), "B": ids - omitted, "C": ids - omitted}
    pairs = []
    for b_row, c_row in zip(audits["B"]["batons"], audits["C"]["batons"], strict=True):
        baton = b_row["baton_id"]
        require(baton == c_row["baton_id"], "misaligned paired batons")
        pairs.append(dict(baton_id=baton, primary=baton not in omitted,
                          B_tokens=token_count(b_row["tokens_used"]), C_tokens=token_count(c_row["tokens_used"]),
                          **_economics([b_row, c_row])))
    primary = _compare(audits, included, review["resolved"], endpoints=not excluded)
    sensitivity = _compare(audits, dict.fromkeys(ARMS, ids), review["resolved"], endpoints=True)
    ops = {"<=": operator.le, ">=": operator.ge, "==": operator.eq}
    checks = {}
    for key, (op, target) in TARGETS.items():
        value = primary["metrics"][key]
        checks[key] = dict(value=value, op=op, target=target,
                           passed=value is not None and ops[op](value, target))
    blockers = [k for k, check in checks.items() if not check["passed"]]
    # Cohort integrity is an absolute gate, including observations excluded from
    # paired estimates. Controls with no declared sources have no trace denominator.
    for arm, row in sensitivity["arms"].items():
        if row["unreviewed_used_as_fact_count"]:
            blockers.append(f"{arm}_unreviewed_used_as_fact_count")
        if row["traced_sources"] != row["sources_total"]:
            blockers.append(f"{arm}_upstream_version_traceability_rate")
    b, c = (primary["arms"][arm] for arm in ("B", "C"))
    for key, better in (("handover_comprehension_min", operator.lt),
                        ("known_deadend_repeat_rate", operator.lt),
                        ("cross_agent_verified_reuse_rate", operator.gt)):
        if b[key] is None or c[key] is None or not better(c[key], b[key]):
            blockers.append("no_C_advantage_" + key)
    cal = review["calibration"]
    if cal["score_difference"] > 0.5 or not cal["depth_agreement"]:
        blockers.append("calibration_disagreement")
    if review["unresolved"]:
        blockers.append("adjudication_required")
    if excluded:
        blockers.append("truncated_endpoint")
    if not all(row["lean_clean"] for row in primary["arms"].values()):
        blockers.append("incomplete_Lean_audit")
    ret = audits["C"]["retrieval"]
    if (ret["zero_hit_passed"] != ret["zero_hit_cases"] or ret["conditionality_mislabel_count"]
            or ret["recheck_propagation_passed"] != ret["recheck_propagation_cases"]
            or ret["real_file_refresh_e2e_ms"] is None or ret["real_file_refresh_e2e_ms"] > 60_000):
        blockers.append("retrieval_integrity")
    ratio = primary["token_ratio_C_over_B"]
    if ratio is None or ratio > plan["max_token_ratio"]:
        blockers.append("cost_unknown" if ratio is None else "cost_cap_exceeded")
    return dict(schema=SCHEMA, run_id=plan["run_id"], synthetic=plan["synthetic"],
                verdict="No-Go" if blockers else "Go", blockers=blockers, metrics=checks, review=review,
                primary=primary, sensitivity=sensitivity, truncated=excluded,
                paired_telemetry=pairs, interrupted_lineage=lineage,
                paired_baton_ids=[i for i in plan["baton_ids"] if i in included["B"]],
                max_token_ratio=plan["max_token_ratio"])


def _fmt(value) -> str:
    return "—" if value is None else f"{value:.6g}" if isinstance(value, float) else str(value)


def markdown(report: dict) -> str:
    primary, review = report["primary"], report["review"]
    lines = [f"# M4 relay · {report['verdict']}", "",
             "**Synthetic rehearsal only.**" if report["synthetic"] else f"Run `{report['run_id']}`",
             "", "All rates are fractions. A dash means unavailable. C versus B is the primary comparison.",
             "", "## Pre-registered gates", "", "| Metric | C primary | Sensitivity | Target | Pass |",
             "|---|---:|---:|---:|:---:|"]
    for k, item in report["metrics"].items():
        lines.append(f"| `{k}` | {_fmt(item['value'])} | {_fmt(report['sensitivity']['metrics'][k])} | "
                     f"{item['op']} {item['target']} | "
                     f"{'Yes' if item['passed'] else 'No'} |")
    lines += ["", "## Decision", "", ", ".join(report["blockers"]) or "All gates passed.",
              "", f"Frontier Depth change (C − B) **{_fmt(primary['frontier_depth_delta_C_minus_B'])}**. "
              f"Joint goals **{', '.join(primary['joint_goals']) or 'none'}**. "
              f"Token ratio **{_fmt(primary['token_ratio_C_over_B'])}** against cap {report['max_token_ratio']}. "
              f"Tokens per joint goal **{_fmt(primary['tokens_per_joint_goal'])}**.",
              "", "## Independent ratings", "", "| Scale | Cohen’s κ | Exact | Mean absolute difference |",
              "|---|---:|---:|---:|"]
    for k, v in review["agreement"].items():
        lines.append(f"| {k} | {_fmt(v['cohens_kappa'])} | {_fmt(v['exact_agreement'])} | "
                     f"{_fmt(v['mean_absolute_difference'])} |")
    lines += ["", f"Calibration score gap {_fmt(review['calibration']['score_difference'])}. "
              f"Depth agreement {review['calibration']['depth_agreement']}. "
              f"Disputed packets {len(review['disputes'])}. Unresolved {len(review['unresolved'])}."]
    for key, title in (("primary", "Primary"), ("sensitivity", "Sensitivity including interrupted batons")):
        lines += ["", "## " + title, "", "| Arm | n | Minutes | Repeat | Reuse | Tokens | Baton ms | Wall ms |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for a, row in report[key]["arms"].items():
            keys = ("n", "handover_comprehension_min", "known_deadend_repeat_rate",
                    "cross_agent_verified_reuse_rate", "tokens_used", "cumulative_baton_ms", "elapsed_wall_clock_ms")
            lines.append(f"| {a} | " + " | ".join(_fmt(row[k]) for k in keys) + " |")
        missing_rows = [
            f"{a}: {', '.join(row['missing_sources_batons'])}"
            for a, row in report[key]["arms"].items()
            if row.get("source_telemetry_missing")
        ]
        if missing_rows:
            lines += ["", f"Missing `sources` telemetry: {'; '.join(missing_rows)}."]
    lines += ["", "## Paired costs", "", "| Baton | Primary | B tokens | C tokens | Baton ms | Wall ms |",
              "|---|:---:|---:|---:|---:|---:|"]
    for pair in report["paired_telemetry"]:
        keys = ("baton_id", "primary", "B_tokens", "C_tokens", "cumulative_baton_ms", "elapsed_wall_clock_ms")
        lines.append("| " + " | ".join(_fmt(pair[k]) for k in keys) + " |")
    lines += ["", "### Interrupted batons", ""]
    lines.extend(f"- {e['arm']} / {e['baton_id']} — {e['stop_reason']}" for e in report["truncated"])
    for arm, lineage in report["interrupted_lineage"].items():
        for baton, origins in lineage.items():
            if baton not in origins:
                lines.append(f"- {arm} / {baton} — depends on interrupted {', '.join(origins)}")
    if not report["truncated"]:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def score(root: Path, cards: list[dict], third: dict | None = None) -> dict:
    plan, _ = read_run(root)
    key = verify_blind(root)
    audits = {a: read_audit(root, plan, a) for a in ARMS}
    for arm in ARMS:
        events = {event["baton_id"]: event for event in history(root, plan, arm)}
        for row in audits[arm]["batons"]:
            event = events.get(row["baton_id"], {})
            for field in ("atlas_queries", "token_telemetry", "heartbeat_phase", "heartbeat_alert"):
                if field in event:
                    row[field] = event[field]
    participants = set()
    for a in ARMS:
        for event in history(root, plan, a):
            participants.add(event["agent_id"])
            if event["review"]:
                participants.add(event["review"]["reviewer_id"])
            participants.update(c["replay"]["redo_by"] for c in event["claims"] if "replay" in c)
    review = resolve(plan, key, cards, third, participants)
    pending = root / "custodian/adjudication.json"
    card_digests = sorted(digest_obj(card) for card in cards)
    if pending.exists():
        require(checked(pending)["card_sha256"] == card_digests, "original reviews changed")
    if review["unresolved"]:
        # The third rater receives only packet IDs, never the arm mapping or first two ratings.
        if not pending.exists():
            commit(pending, dict(card_sha256=card_digests, packets=review["unresolved"]))
        return dict(verdict="No-Go", blockers=["adjudication_required"], packets=review["unresolved"])
    report = evaluate(plan, audits, review)
    report.update(leak_audit_passed=key["leak_audit_passed"], run_sha256=digest_obj(plan),
                  audit_sha256={a: digest_obj(v) for a, v in audits.items()})
    with stage(root / "reports") as tmp:
        write(tmp / "reviews.json", {"independent": cards, "adjudicator": third})
        write(tmp / "scorecard.json", report)
        (tmp / "scorecard.md").write_text(markdown(report), encoding="utf-8")
        write(tmp / "SHA256SUMS.json", inventory(tmp))
    return report
