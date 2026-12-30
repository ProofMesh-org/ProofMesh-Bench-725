"""Recompute evidence from custodied seals, never from worker-supplied metric totals."""

from __future__ import annotations

import tempfile
from pathlib import Path

from benchmarks.blind.blindlib.canonical import digest_obj, load_json

from .lean import audit_source, check_claim, checked_lean, replay
from .manifest import checked, commit, read_run, seal_dir
from .runtime import atlas_state, eval_retrieval
from .schema import SCHEMA, millis, require
from .workspace import history, interrupted_lineage, project_kb

ACCEPTED = {"reviewed", "verified"}
AUDIT_REVISION = 5


def _seed(root: Path, plan: dict) -> tuple[dict, set]:
    entries, barriers = {}, set()
    for path, digest in plan["artifact_hashes"].items():
        if not path.startswith("kb/v3/") or not path.endswith(".json"):
            continue
        doc = load_json(root / "frozen" / path)
        key = doc["id"]
        entries[key] = dict(version=doc.get("version", 1), artifacts={path: digest},
                            accepted=doc["trust_state"] in ACCEPTED and not doc.get("needs_recheck"))
        if path.startswith("kb/v3/barriers/"):
            barriers.add(key)
    return entries, barriers


def _check_sources(event: dict, entries: dict, stale: dict) -> list[dict]:
    checked_refs = []
    for ref in event["sources"]:
        key = ref["id"]
        upstream = entries.get(key, {})
        traced = (upstream.get("version") == ref["version"]
                  and upstream.get("artifacts", {}).get(ref["path"]) == ref["sha256"])
        trusted = bool(traced and upstream.get("accepted") and key not in stale)
        checked_refs.append(dict(ref, traced=traced, trusted=trusted,
                                 contamination=not trusted and ref["use"] == "fact"))
    return checked_refs


def _claims(root: Path, plan: dict, event: dict, work: Path, sources: list, entries: dict) -> list:
    results = []
    for claim in event["claims"]:
        goal = claim.get("goal_id")
        statement = plan["subgoals"][goal]["statement"] if goal else claim["statement"]
        source = (work / claim["path"]).read_bytes().decode()
        name = claim["declaration"]
        result = dict(goal_id=goal, path=claim["path"], declaration=name,
                      kernel_checked=check_claim(source, name, statement), replay=None)
        results.append(result)
        if "replay" not in claim:
            continue
        spec = claim["replay"]
        key = spec["source_id"]
        ref = next(s for s in sources if s["id"] == key)
        author = entries.get(key, {}).get("agent_id")
        eligible = (author and ref["trusted"] and ref["use"] == "fact" and ref["path"].endswith(".lean")
                    and len({author, event["agent_id"], spec["redo_by"]}) == 3)
        if not eligible or not result["kernel_checked"]:
            result["replay"] = dict(verified=False, reason="untrusted, non-independent or unproved", source_id=key)
            continue
        upstream = seal_dir(root, event["arm"], key) / "snapshot/work" / ref["path"]
        proof = replay(source, upstream.read_bytes().decode(), name, statement, spec)
        result["replay"] = dict(proof, source_id=key)
    return results


def audit_arm(root: Path, arm: str) -> dict:
    plan, terms = read_run(root)
    events = history(root, plan, arm)
    excluded = interrupted_lineage(events)
    seeds, barriers = _seed(root, plan)
    entries = seeds if arm == "C" else {}
    stale, retrieval = {}, None
    if arm == "C":
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            kb = Path(tmp) / "kb/v3"
            project_kb(root, kb, events, terms)
            stale = atlas_state(kb, [*entries, *plan["baton_ids"]])
            retrieval = eval_retrieval(root, kb)
    rows = []
    for e in events:
        baton = e["baton_id"]
        snapshot = seal_dir(root, arm, baton) / "snapshot"
        proofs = {}
        for name, digest in e["artifact_hashes"].items():
            if name.lower().endswith(".lean"):
                source = (snapshot / name).read_bytes().decode()
                proofs[name] = dict(audit_source(source), sha256=digest)
        clean = all(checked_lean(v) for v in proofs.values())
        sources = _check_sources(e, entries, stale)
        claims = _claims(root, plan, e, snapshot / "work", sources, entries)
        accepted = bool(baton not in excluded and e["trust_state"] in ACCEPTED and baton not in stale and clean
                        and not any(s["contamination"] for s in sources))
        entries[baton] = dict(version=e["delivery_version"], accepted=accepted, agent_id=e["agent_id"],
                              artifacts={p: e["artifact_hashes"]["work/" + p] for p in e["review_files"]})
        first = e["first_substantive_action_at"]
        repeats = sorted(set(e["attempted_routes"]) & barriers) if rows else []
        row = {k: e[k] for k in ("baton_id", "started_at", "finished_at", "wall_clock_ms", "tokens_used",
                                 "truncated", "stop_reason", "trust_state", "manifest_sha256")}
        row.update(accepted=accepted, interrupted_lineage=excluded.get(baton, []),
                   lean_files=proofs, lean_clean=clean, claims=claims, sources=sources,
                   handover_ms=millis(e["started_at"], first) if first and rows else None,
                   known_barrier_repeats=repeats, attempted_routes=e["attempted_routes"])
        if e.get("source_traceability_warning"):
            row["source_traceability_warning"] = e["source_traceability_warning"]
        rows.append(row)
        if baton not in excluded and (e["trust_state"] == "refuted" or
                                      (accepted and e.get("handoff", {}).get("delivery_kind") == "barrier_report")):
            barriers.add(baton)
    report = dict(schema=SCHEMA, audit_revision=AUDIT_REVISION, arm=arm, history_sha256=digest_obj(events),
                  needs_recheck=stale, batons=rows, retrieval=retrieval)
    report.update(source_metrics(rows))
    report["known_deadend_repeat_rate"] = sum(bool(r["known_barrier_repeats"]) for r in rows[1:]) / (len(rows) - 1)
    path = root / "audits" / f"{arm}.json"
    commit(path, report)
    return report


def source_metrics(rows: list[dict]) -> dict:
    refs = [s for row in rows for s in row["sources"]]
    traced = sum(s["traced"] for s in refs)
    missing_batons = [
        row["baton_id"] for row in rows
        if row.get("source_traceability_warning") == "legacy_observation_without_sources"
    ]
    return dict(unreviewed_used_as_fact_count=sum(s["contamination"] for s in refs),
                upstream_traceability_rate=traced / len(refs) if refs else None,
                traced_sources=traced, sources_total=len(refs),
                missing_sources_count=len(missing_batons),
                missing_sources_batons=missing_batons,
                source_telemetry_missing=bool(missing_batons))


def read_audit(root: Path, plan: dict, arm: str) -> dict:
    report = checked(root / "audits" / f"{arm}.json")
    require(report["schema"] == SCHEMA and report.get("audit_revision") == AUDIT_REVISION and report["arm"] == arm
            and report["history_sha256"] == digest_obj(history(root, plan, arm)), "stale audit")
    return report
