"""Final checks on deliveries, artifacts, knowledge and provenance."""

from __future__ import annotations

import json

from .common import LEAN, PROJECT, VERSIONS, canonical, check, digest, emit, matches, read
from .review import knowledge_ids
from .stages import check_kernel, pointer


def audit_delivery(stack, summary):
    remote = stack.admin.get_delivery(PROJECT, summary["delivery_id"])
    matches(
        remote,
        project_id=PROJECT,
        reviewer_id="agent-c",
        content_sha256=digest(remote["content"]),
        manifest_version=VERSIONS[remote["bench_id"]],
    )
    doc = json.loads(remote["content"])
    entry = doc["id"]
    check(doc["author_id"] != "agent-c", "self-review")
    cfg = digest(canonical(doc))
    matches(
        remote,
        author_id=doc["author_id"],
        kind=doc["delivery_kind"],
        config_sha256=cfg,
        input_fingerprint="sha256:" + cfg,
    )
    matches(
        doc["extra"]["work"],
        project_id=PROJECT,
        work_id=remote["work_id"],
        work_version=remote["version"],
        lease_epoch=remote["lease_epoch"],
        bench_id=remote["bench_id"],
        manifest_version=remote["manifest_version"],
    )
    matches(doc, trust_state="draft", verification_status="unverified")
    matches(
        summary,
        review_failure_class="STATEMENT_FALSE" if entry == "squareedge" else None,
        is_current=entry not in ("squareedge", "repair"),
    )
    for field in (
        "project_id",
        "work_id",
        "author_id",
        "version",
        "bench_id",
        "manifest_version",
        "kind",
        "content_sha256",
        "review_status",
        "verification_status",
    ):
        matches(summary, **{field: remote[field]})
    files = doc["extra"]["artifacts"]
    check(
        files and sorted(files) == sorted(doc["artifact_paths"]) == sorted(doc["artifact_hashes"]),
        "artifact inventory mismatch",
    )
    for path, raw in files.items():
        disk = stack.root / remote["author_id"] / path
        check(raw.encode() == disk.read_bytes() and digest(raw) == doc["artifact_hashes"][path], path)
    state = {"squareedge": "refuted", "repair": "draft"}.get(
        entry, "verified" if remote["bench_id"] == LEAN else "reviewed"
    )
    category = {"refuted": "barriers", "draft": "_drafts"}.get(state, doc["category"])
    local = read(stack.kb / category / (entry + ".json"))
    matches(local, trust_state=state, artifact_hashes=doc["artifact_hashes"], extra=doc["extra"])
    receipt = local["pm_delivery_receipt"]
    matches(receipt, work_version=remote["version"])
    outbox = stack.client(remote["author_id"])
    outbox.outbox_dir = stack.root / remote["author_id"] / "outbox"
    attempt = outbox.load_outbox(PROJECT, remote["work_id"], remote["request_id"])
    matches(attempt, state="submitted", receipt=receipt, expected_content_sha256=remote["content_sha256"])
    matches(attempt["payload"], content=remote["content"], config_sha256=cfg)
    for key in (
        "project_id",
        "work_id",
        "delivery_id",
        "version",
        "author_id",
        "request_id",
        "lease_epoch",
        "manifest_version",
        "bench_id",
        "content_sha256",
    ):
        matches(receipt, **{key: remote[key]})
    matches(
        local["review"]["pm_review_receipt"],
        **pointer(remote),
        reviewer_id="agent-c",
        review_status=remote["review_status"],
    )
    matches(
        remote,
        verification_status="verified" if state == "verified" else "unverified",
        review_status="needs_revision" if state in ("draft", "refuted") else "accepted",
    )
    if state == "verified":
        kernel = json.loads(files[entry + "/kernel.json"])
        replay = json.loads(files[entry + "/replay.json"])
        check_kernel(kernel, "roughSquare")
        matches(replay, verdict="replaceable_wrapper", dependency=kernel["declaration"],
                source_sha256=digest(files[entry + "/original.lean"] + replay["consumer"]))
        matches(
            local["review"]["lean_receipt"],
            source_sha256=digest(files[entry + "/original.lean"]),
            status=kernel["status"],
            declaration=kernel["declaration"],
            axioms=kernel["axioms"],
        )
    if state != "draft":
        knowledge = stack.admin.get_knowledge(PROJECT, entry)
        matches(knowledge, created_by="agent-c", kind=local["kind"])
        matches(knowledge["metadata"], trust_state=state, artifact_hashes=doc["artifact_hashes"])
        published = json.loads(knowledge["content"])
        matches(published, id=entry, trust_state=state, extra=doc["extra"])
        for field in ("goal", "findings", "assumptions", "evidence", "barriers", "next_steps"):
            matches(published, **{field: doc[field]})
    emit(
        "audit delivery",
        entry=entry,
        **pointer(remote),
        sha256=remote["content_sha256"],
        artifacts=doc["artifact_hashes"],
        state=state,
    )
    return remote, entry, state, len(files)


def audit(stack):
    """Resolve every item, including superseded deliveries. Never count only successful lookups."""
    admin = stack.admin
    page = admin.list_deliveries(PROJECT, limit=50)
    matches(page, next_after=None)
    works = admin.list_work(PROJECT, limit=50)
    matches(works, next_after=None)
    by_id, by_entry, published = {}, {}, set()
    artifact_count = 0
    for summary in page["items"]:
        remote, entry, state, count = audit_delivery(stack, summary)
        check(entry not in by_entry and remote["delivery_id"] not in by_id, "duplicate delivery")
        by_id[remote["delivery_id"]] = by_entry[entry] = remote
        artifact_count += count
        if state != "draft":
            published.add(entry)
    expected = {
        "roughsurvey",
        "squareedge",
        "oddomega",
        "pairrule",
        "repair",
        "strictwindow",
        "leaf",
        "backlink",
        "merge",
        "replayleaf",
    }
    check(by_entry.keys() == expected and len(by_id) == len(expected), "missing or duplicate delivery")
    check(knowledge_ids(stack) == published == expected - {"repair"}, "knowledge pollution")
    check(
        {p.stem for p in stack.kb.glob("_drafts/*.json")} == {"repair"}
        and len(list(stack.kb.rglob("*.json"))) == len(expected),
        "stray local KB entries",
    )
    check(not admin.list_deliveries(PROJECT, pending=True)["items"], "unreviewed delivery")
    edges = {
        "survey": [],
        "squareedge": ["roughsurvey"],
        "oddomega": ["roughsurvey"],
        "pairrule": ["roughsurvey"],
        "repair": ["roughsurvey"],
        "backlink": ["strictwindow"],
        "leaf": ["strictwindow", "roughsurvey"],
        "merge": ["leaf", "strictwindow"],
        "replayleaf": ["strictwindow", "roughsurvey"],
    }
    check({w["work_id"] for w in works["items"]} == edges.keys(), "unexpected work graph")
    pointers = cross = 0
    for summary in works["items"]:
        name = summary["work_id"]
        work = admin.get_work(PROJECT, name)
        matches(
            work,
            manifest=read(stack.manifests[work["bench_id"]]),
            manifest_version=VERSIONS[work["bench_id"]],
            enabled=True,
            active_dispatch_guard=None,
        )
        matches(
            summary,
            project_id=PROJECT,
            work_version=work["work_version"],
            lease_epoch=work["lease_epoch"],
            delivery_id=work["delivery_id"],
            bench_id=work["bench_id"],
            manifest_version=work["manifest_version"],
        )
        if name == "squareedge":
            matches(work, status="OPEN", delivery_id=None, work_version=2)
        else:
            current = by_id[work["delivery_id"]]
            matches(
                work,
                status="ACCEPTED",
                work_version=current["version"],
                work_id=current["work_id"],
                verification_status=current["verification_status"],
            )
        sources = work["sources"]
        head = sources[0] if sources else None
        matches(work, source=head)
        matches(
            summary,
            sources=list(map(pointer, sources)),
            source_delivery_id=head and head["delivery_id"],
            source_version=head and head["version"],
        )
        check(
            sorted(map(pointer, sources), key=canonical)
            == sorted((pointer(by_entry[e]) for e in edges[name]), key=canonical),
            "missing source " + name,
        )
        submitted = [e for e in work["events"] if e["event_kind"] == "delivery.submitted"]
        check(len(submitted) == (2 if name == "repair" else 1), "unexpected submission count")
        for event in submitted:
            matches(
                by_id[event["delivery_id"]],
                work_id=name,
                version=event["work_version"],
                lease_epoch=event["lease_epoch"],
                author_id=event["actor_id"],
            )
        for source in sources:
            actual = by_id[source["delivery_id"]]
            matches(actual, review_status="accepted")
            for key in (
                "project_id",
                "work_id",
                "delivery_id",
                "version",
                "review_status",
                "reviewer_id",
                "verification_status",
                "evidence_level",
                "content_sha256",
            ):
                matches(source, **{key: actual[key]})
            pointers += 1
            cross += int(actual["bench_id"] != work["bench_id"])
        emit(
            "audit work",
            work=name,
            version=work["work_version"],
            bench=work["bench_id"],
            manifest_version=work["manifest_version"],
            sources=summary["sources"],
        )
    return {
        "works": len(edges),
        "deliveries": len(by_id),
        "sources": pointers,
        "cross_bench": cross,
        "artifacts": artifact_count,
        "knowledge": len(published),
        "drafts": 1,
    }
