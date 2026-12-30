"""Agent C review, trusted verification and cross-bench dispatch guards."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid

from atlas_client import ResidentAtlasClient

from .agent import Agent, refused
from .common import (
    LEAN, PROJECT, RESEARCH, ROOT, VERSIONS,
    check, digest, emit, matches, run, until,
)
from .stages import check_kernel, lean_source, pointer


def fresh(stack, name, stage):
    env = stack.actor_env(name)
    subprocess.run(
        [sys.executable, "-I", "-B", ROOT / "scripts/run_real_host_relay_e2e.py", "--stage", stage],
        cwd=env["HOME"],
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=300,
        check=True,
    )


def knowledge_ids(stack):
    result = stack.admin.list_knowledge(PROJECT, limit=50)
    matches(result, next_after=None)
    return {item["entry_id"] for item in result["items"]}


def research(stack, c, first):
    check(not knowledge_ids(stack), "unreviewed A in knowledge")
    for actor, status, error in [
        ("reader", 403, "planner role required"),
        ("outsider", 404, "project_resource_not_found"),
    ]:
        with refused(status, error):
            stack.client(actor).record_knowledge(
                project_id=PROJECT, entry_id="unsolicited", kind="handoff", title="draft", content=first["content"]
            )
    with refused(404, "project_resource_not_found"):
        stack.client("outsider").list_knowledge(PROJECT)
    c.create("pendinglink", source=pointer(first), error="accepted_source_version_required")
    c.review(first, "Accept the finite comparison only.")
    with refused(409, "dispatch_target_not_current"):
        stack.admin.acquire_dispatch_guard(**guard_args(c.work("survey"), first))
    fresh(stack, "agent-b", "continue")
    pending = {name: c.delivery(c.work(name)) for name in ("squareedge", "oddomega", "pairrule", "repair")}
    for item in pending.values():
        matches(item, author_id="agent-b", review_status="pending")
    # Real PM commits a review independently of entry_id. A mismatch must be
    # detected before sending that irreversible review or writing either KB.
    c.review(pending["oddomega"], "wrong draft", entry="repair", error="ValueError")
    matches(c.delivery(c.work("oddomega")), review_status="pending")
    check(knowledge_ids(stack) == {"roughsurvey"}, "a pending draft escaped review")
    c.review(pending["repair"], "Specify a strict upper endpoint and quantify p and k.", decision="needs_revision")
    check(not c.hit("repair"), "ordinary revision surfaced in Atlas")
    for entry in ("oddomega", "pairrule"):
        c.review(pending[entry], "Accept only as a conditional implication.")
        matches(c.hit(entry), needs_recheck=False, invalidated_by=[], trust_state="reviewed")
    with ResidentAtlasClient(atlas_bin=stack.atlas, kb_roots=[stack.kb], include_ledger=False) as atlas:
        before = atlas.impact("squareedge")
        resident = atlas._proc
        matches(before, ok=True, impacted_count=2)
        check(all(not h["needs_recheck"] for h in before["impacted"]), "premature invalidation")
        # Use only the Host's reserved prefix, with no separate statement_false flag.
        c.review(
            pending["squareedge"], "STATEMENT_FALSE: 25 = 5*5 survives 2,3 but has Ω = 2.", decision="needs_revision"
        )
        bad = c.delivery(pending["squareedge"])
        check(bad["review_note"].startswith("STATEMENT_FALSE:"), "missing PM prefix")
        matches(atlas.refresh(), ok=True)
        after = atlas.impact("squareedge")
        check(atlas._proc is resident and resident.poll() is None, "Atlas process restarted")
        matches(after, ok=True, impacted_count=2, needs_recheck=True, invalidated_by=["squareedge"])
        check(
            {h["doc_id"]: h["relation"] for h in after["impacted"]}
            == {"oddomega": "depends_on", "pairrule": "derived_from"},
            "wrong impact graph",
        )
        for h in after["impacted"]:
            matches(h, needs_recheck=True, invalidated_by=["squareedge"])
            matches(c.hit(h["doc_id"]), needs_recheck=True, invalidated_by=["squareedge"])
            check(not c.hit(h["doc_id"], unconditional_only=True), "invalidated hit trusted")
        emit("impact", before=before, after=after)
    fresh(stack, "agent-b", "revise")
    revision = c.delivery(c.work("repair"))
    matches(revision, version=2, author_id="agent-b", review_status="pending")
    c.review(revision, "The strict inequality fixes the endpoint. Ready for Lean.")
    c.create(
        "wrongversion",
        sources=[dict(pointer(revision), version=1)],
        bench=LEAN,
        error="accepted_source_version_required",
    )
    return revision


def trusted_receipt(stack, delivery, source, *, expected_outcome="passed"):
    """Correlate the Host's actual v4 delivery and trusted L1 request (different hashes)."""
    delivery_id = uuid.UUID(delivery["delivery_id"])
    query = f"""
        SELECT json_build_object('status',verification_status,'state',dispatch_state,
            'delivery_sha',delivery_content_sha256,'source_sha',verifier_content_sha256,
            'id',verifier_request_id,'request',verifier_request_json::jsonb,
            'receipt',receipt_json,'outcome',outcome)
        FROM pm_delivery_verifications WHERE delivery_id='{delivery_id}'
    """

    def changed(state):
        row = json.loads(stack.sql(query))
        return row if row["state"] != state else None

    before = until(lambda: changed("pending_dispatch"), "Host L1 dispatch")
    matches(before, state="dispatched", status="unverified", receipt=None)
    run([stack.worker, "--service-once"], cwd=stack.root, env=stack.worker_env)
    row = until(lambda: changed("dispatched"), "Host signed L1 reconciliation")
    check(expected_outcome in ("passed", "failed"), "invalid expected outcome")
    passed = expected_outcome == "passed"
    matches(
        row,
        state="completed",
        status="verified" if passed else "unverified",
        outcome=expected_outcome,
        delivery_sha=delivery["content_sha256"],
        source_sha=digest(source),
    )
    request = row["request"]
    check(len(request) == 11 and request["request_id"], "incomplete L1 request")
    matches(
        request,
        schema_version=1,
        bench_id=LEAN,
        manifest_version=VERSIONS[LEAN],
        project_id=PROJECT,
        work_id=delivery["work_id"],
        work_version=delivery["version"],
        delivery_id=str(delivery_id),
        capability="lean4:l1",
        environment_id="lean436:l1",
        request_id=row["id"],
        content_sha256=digest(source),
    )
    receipt = row["receipt"]
    matches(
        receipt,
        **request,
        worker_id="relay-l1",
        trusted=True,
        outcome=expected_outcome,
        failure_class=None if passed else "proof_rejected",
    )
    check(receipt["epoch"] > 0 and receipt["attempt"] > 0 and receipt["lease_id"], "missing worker lease")
    emit(
        "trusted L1",
        **request,
        delivery_sha256=row["delivery_sha"],
        worker_ms=row["receipt"]["elapsed_ms"],
        outcome=row["outcome"],
        verification_status=row["status"],
    )


def guard_args(work, delivery):
    return {
        "project_id": PROJECT,
        "work_id": work["work_id"],
        "bench_id": work["bench_id"],
        "work_version": work["work_version"],
        "manifest_version": work["manifest_version"],
        "lease_epoch": work["lease_epoch"],
        "delivery_id": delivery["delivery_id"],
        "evidence_level": delivery["evidence_level"],
        "kind": work["kind"],
        "ttl_secs": 120,
        "content_sha256": delivery["content_sha256"],
        "guard_id": str(uuid.uuid4()),
    }


def verify_leaf(stack, c, name):
    fresh(stack, "agent-d", name)
    work = c.work(name)
    delivery = c.delivery(work)
    matches(delivery, verification_status="unverified", review_status="pending", author_id="agent-d", kind="leaf_proof")
    doc = json.loads(delivery["content"])
    source = lean_source(work["spec"]["frozen_statement"], doc["proof_body"])
    check(doc["extra"]["artifacts"][name + "/original.lean"] == source, "frozen theorem drift")
    check(not c.hit(name), "unreviewed Lean draft is visible")
    trusted_receipt(stack, delivery, source)
    matches(c.delivery(work), verification_status="verified", review_status="pending")
    check(name not in knowledge_ids(stack), "L1 alone must not publish")
    guard = guard_args(work, delivery)
    with refused(409, "dispatch_target_not_current"):
        stack.admin.acquire_dispatch_guard(**guard)
    # C independently checks the exact Host-assembled source, without trusting D's JSON.
    receipt = c.call("lean_verify", source=source, declaration="roughSquare")
    check_kernel(receipt, "roughSquare")
    receipt.pop("command")
    receipt["source_sha256"] = digest(source)
    promoted = c.review(delivery, "Independent replay of the frozen strict bound.", lean=receipt)
    # The promotion performs its own kernel run. Its measured duration can differ.
    checked = promoted["review"]["lean_receipt"]
    check_kernel(checked, "roughSquare")
    matches(
        checked,
        **pointer(delivery),
        content_sha256=delivery["content_sha256"],
        source_sha256=receipt["source_sha256"],
        axioms=receipt["axioms"],
    )
    matches(c.hit(name, unconditional_only=True), trust_state="verified", needs_recheck=False)
    return work, delivery


def guard_checks(stack, work, delivery):
    admin = stack.admin
    guard = guard_args(work, delivery)
    release = (PROJECT, work["work_id"], guard["guard_id"])
    with refused(409, "dispatch_target_not_current"):
        admin.acquire_dispatch_guard(**dict(guard, content_sha256=digest("other bytes")))
    first = admin.acquire_dispatch_guard(**guard)
    matches(first, active=True, guard_id=guard["guard_id"])
    check(first["expires_at"] and first == admin.acquire_dispatch_guard(**guard), "guard replay drift")
    matches(
        admin.get_work(PROJECT, work["work_id"])["active_dispatch_guard"],
        guard_id=guard["guard_id"],
        delivery_id=delivery["delivery_id"],
        expires_at=first["expires_at"],
    )
    with refused(409, "dispatch_guard_active"):
        admin.bind_bench(project_id=PROJECT, bench_id=LEAN, expected_revision=1, enabled=False)
    matches(admin.release_dispatch_guard(*release), active=False, guard_id=guard["guard_id"])
    matches(admin.release_dispatch_guard(*release), active=False)
    matches(admin.get_work(PROJECT, work["work_id"]), active_dispatch_guard=None)
    with refused(409, "dispatch_guard_id_reused"):
        admin.acquire_dispatch_guard(**guard)
    early = str(uuid.uuid4())
    matches(admin.release_dispatch_guard(PROJECT, work["work_id"], early), active=False)
    with refused(409, "dispatch_guard_id_released"):
        admin.acquire_dispatch_guard(**dict(guard, guard_id=early))
    emit("guard", active_replay=True, pause_blocked=True, release_replay=True, tombstone=True)


def pause(stack, c, bench, waiting):
    stack.bind(bench, 1, False)
    stack.bindings(paused=bench)
    c.create("blocked-" + waiting, bench=bench, error="bench_paused")
    c.claim(waiting, error="bench_paused")
    matches(c.work(waiting), status="OPEN", lease_epoch=0, enabled=False)
    check(
        waiting not in {w["work_id"] for w in stack.admin.list_work(PROJECT, claimable=True)["items"]},
        "paused work is still claimable",
    )


def cross_bench(stack, c, revised):
    c.create("backlink", source=pointer(revised))
    pause(stack, c, RESEARCH, "backlink")
    work, delivery = verify_leaf(stack, c, "leaf")
    guard_checks(stack, work, delivery)
    stack.bindings(paused=RESEARCH)
    stack.bind(RESEARCH, 2)
    stack.bindings()
    # The standing job must recover with its original manifest and lease epoch.
    c.create("replayleaf", bench=LEAN, spec=work["spec"], sources=list(map(pointer, work["sources"])))
    pause(stack, c, LEAN, "replayleaf")
    with Agent("agent-b", stack.actor_env("agent-b")) as b:
        b.create("merge", sources=[pointer(delivery), pointer(revised)])
        for name, finding in [
            ("backlink", "Strict bound recovered after research resumed."),
            ("merge", "The Lean leaf proves the strict square exclusion only."),
        ]:
            rec = b.submit(b.claim(name), name, finding, derived_from=["strictwindow"])
            matches(rec, lease_epoch=1, manifest_version=VERSIONS[RESEARCH])
            c.review(c.delivery(rec), "Checked source versions and scope.")
    stack.bind(LEAN, 2)
    stack.bindings()
    verify_leaf(stack, c, "replayleaf")
