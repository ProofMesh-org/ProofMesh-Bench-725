"""Survey, continuation, revision and formalization by agents A, B and D."""

from __future__ import annotations

import json
import os
import signal
import time
from bisect import bisect_right
from datetime import UTC, datetime
from pathlib import Path

from .agent import Agent, lose_ack, refused
from .common import (
    LEAN, LOOPBACK, PROJECT, VERSIONS,
    canonical, check, digest, emit, matches, read, until,
)


def survey(seconds):
    """Count unordered reflected pairs after sieving by 2 and 3, versus actual prime pairs."""
    started = time.monotonic()
    limit = 1_000_000 if seconds else 1000
    prime = bytearray([1]) * (limit + 1)
    prime[:2] = b"\0\0"
    for p in range(2, int(limit**0.5) + 1):
        if prime[p]:
            prime[p * p :: p] = bytes((limit - p * p) // p + 1)
    rough = [n for n in range(5, limit, 2) if n % 3]
    candidates = actual = 0
    checkpoint = 300
    for n in range(10, limit + 1, 2):
        for k in rough:
            if 2 * k > n:
                break
            if (n - k) % 3:
                candidates += 1
                actual += prime[k] & prime[n - k]
        if seconds and n >= 50 and time.monotonic() - started >= seconds:
            break
        if seconds and time.monotonic() - started >= checkpoint:
            emit("survey progress", seconds=checkpoint, through=n, rough_pairs=candidates, prime_pairs=actual)
            checkpoint += 300
    check(candidates > actual, "no excess sieve candidates observed")
    check(time.monotonic() - started >= seconds, "study exhausted the lite range before its deadline")
    return {
        "through": n,
        "rough_pairs": candidates,
        "prime_pairs": actual,
        "open_window": [k for k in rough if k < 25],
        "duration_ms": round((time.monotonic() - started) * 1000),
    }


def first_leg(stack, seconds):
    name = "agent-a"
    env = stack.actor_env(name)
    with lose_ack(stack) as (url, lost), Agent(name, dict(env, PM_BASE_URL=url)) as a:
        a.create("survey", spec={"sieve": [2, 3], "cutoff": 5})
        lease = a.claim("survey")
        emit("survey start", seconds=seconds, agent=name)
        stats = survey(seconds)
        emit("survey end", **stats)
        args = a.submission(
            lease,
            "roughsurvey",
            "For 1 < k < 25, every survivor of sieving by 2 and 3 is prime. Wider counts diverge.",
            artifacts={"survey.json": canonical(stats)},
            conditionality="finite_numeric",
            evidence_level="numerical",
            trust_state="verified",
            verification_status="verified",
            wall_clock_ms=stats["duration_ms"],
            next_steps=["Test whether the window includes 25."],
        )
        dropped = a.call("pm_submit_handoff", **args, error="bridge_error")
        check("network error" in dropped["message"], "retry was not caused by the transport")
        a.proc.kill()
        check(a.proc.wait(timeout=5) == -signal.SIGKILL, "A was not interrupted")
    check(lost["files"] == [] and not list(stack.kb.rglob("*.json")), "KB written before ack")
    receipt = lost["receipt"]
    outbox = next(Path(env["PM_OUTBOX_DIR"]).glob("*.json"))
    matches(read(outbox), state="prepared", payload=lost["payload"], receipt=None)
    remote = stack.admin.get_delivery(PROJECT, receipt["delivery_id"])
    matches(remote, review_status="pending", content_sha256=receipt["content_sha256"])
    original = json.loads(remote["content"])
    matches(original, trust_state="draft", verification_status="unverified", tokens_used_by_task=None)
    # Verify the server policy itself, independently of the bridge's local self-review check.
    with refused(403, "self_review_forbidden"):
        stack.client(name)._request(
            "POST",
            f"/{PROJECT}/deliveries/{receipt['delivery_id']}/review",
            body={"version": 1, "decision": "accepted", "note": "self"},
        )
    with refused(409, "request_id_conflict"):
        stack.client(name)._request(
            "POST", f"/{PROJECT}/work/survey/deliveries", body=dict(lost["payload"], content=remote["content"] + " ")
        )
    # Exercise a different UTC second so the default created_at must come from the outbox.
    until(lambda: datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") != original["created_at"], "cross-second retry", 3)
    with Agent(name, env) as retry:
        retry.call(
            "pm_submit_handoff",
            **dict(args, handoff=dict(args["handoff"], findings="changed")),
            error="request_id_conflict",
        )
        replay = retry.call("pm_submit_handoff", **args)
        matches(replay, receipt=receipt, trust_state="draft")
        matches(read(outbox), state="submitted", receipt=receipt, payload=lost["payload"])
        check(len(stack.admin.list_deliveries(PROJECT)["items"]) == 1, "duplicate replay")
        draft = stack.kb / "_drafts/roughsurvey.json"
        check(list(stack.kb.rglob("*.json")) == [draft], "A escaped draft isolation")
        check(read(draft) == dict(original, pm_delivery_receipt=receipt, _pm_draft_format=2), "draft differs from PM")
        retry.call("atlas_refresh")
        check(
            not retry.hit("roughsurvey") and not retry.hit("roughsurvey", include_drafts=True), "Atlas indexed a draft"
        )
    emit("replayed after lost ack", **receipt)
    return remote


def pointer(delivery):
    return {key: delivery[key] for key in ("delivery_id", "version")}


def accepted(agent, name):
    work = agent.work(name)
    matches(work, status="ACCEPTED")
    delivery = agent.delivery(work)
    matches(
        delivery,
        work_id=name,
        review_status="accepted",
        version=work["work_version"],
        content_sha256=digest(delivery["content"]),
    )
    doc = json.loads(delivery["content"])
    matches(agent.hit(doc["id"]), trust_state="reviewed", needs_recheck=False)
    return work, delivery, doc


def reproduce_counts(stats):
    """B counts admissible partners by binary search, independent of A's sum-by-sum loop."""
    n = stats["through"]
    check(10 <= n <= 1_000_000 and n % 2 == 0, "invalid survey limit")
    rough = [k for k in range(5, n) if k % 6 in (1, 5)]
    composites = set()
    for divisor in rough:
        if divisor * divisor > n:
            break
        composites.update(range(divisor * divisor, n, divisor))
    primes = [k for k in rough if k not in composites]

    def pairs(values):
        return sum(bisect_right(values, n - k) - i for i, k in enumerate(values) if 2 * k <= n)

    matches(stats, rough_pairs=pairs(rough), prime_pairs=pairs(primes))


def continue_b(b):
    """This interpreter receives no upstream payload, only its own credentials and a work ID."""
    work, delivery, doc = accepted(b, "survey")
    cutoff = work["spec"]["cutoff"]
    bound = cutoff**2
    (artifact,) = doc["artifact_paths"]
    raw = doc["extra"]["artifacts"][artifact]
    check(digest(raw) == doc["artifact_hashes"][artifact], "B cannot authenticate survey")
    stats = json.loads(raw)
    reproduce_counts(stats)
    window = stats["open_window"]
    check(
        window == [k for k in range(2, bound) if all(k % p for p in work["spec"]["sieve"])],
        "B could not reproduce A's sample",
    )
    check(b.calls == ["pm_get_work", "pm_get_delivery", "atlas_query"], "unexpected B context")
    emit("B cold read", pid=os.getpid(), tools=b.calls, upstream=pointer(delivery), artifact_sha256=digest(raw))
    # All PM sources are accepted. A pending hypothesis is named only as a
    # mathematical assumption, never presented as an accepted version.
    premise = f"Every sieve survivor 1 < k ≤ {bound} is prime"
    for name, finding, edges in [
        ("squareedge", premise, {"conditionality": "finite_numeric"}),
        (
            "oddomega",
            "Under the proposed bound all survivors have odd Ω.",
            {"assumptions": [premise], "depends_on": ["squareedge"]},
        ),
        (
            "pairrule",
            "Two such odd Ω counts give even total Ω.",
            {"assumptions": ["Both factors have odd Ω."], "derived_from": ["oddomega"]},
        ),
        (
            "repair",
            "A factor at least the cutoff excludes squares from the window.",
            {"assumptions": ["Endpoint unspecified."]},
        ),
    ]:
        b.create(
            name,
            source=pointer(delivery),
            spec={"cutoff": cutoff, "task": doc["next_steps"][0], "input_sha256": digest(raw)},
        )
        b.submit(b.claim(name), name, finding, parent_ids=[doc["id"]], **edges)
    reads = [t for t in b.calls if t not in ("pm_create_work", "pm_claim", "pm_submit_handoff")]
    check(set(reads) == {"pm_get_work", "pm_get_delivery", "atlas_query"}, "unexpected B read")


def revise_b(b):
    work = b.work("repair")
    matches(work, status="OPEN", work_version=2)
    event = next(e for e in work["events"] if e["event_kind"] == "delivery.needs_revision")
    old = b.call("pm_get_delivery", delivery_id=event["delivery_id"])
    matches(old, version=1, review_status="needs_revision", reviewer_id="agent-c")
    check("strict" in old["review_note"], "missing revision instruction")
    matches(b.hit("squareedge"), trust_state="refuted")
    statement = "theorem roughSquare (p k : Nat) (h : p ≤ k) : ¬ k * k < p * p"
    b.submit(
        b.claim("repair"),
        "strictwindow",
        "For p ≤ k, the square k² cannot lie strictly below p². Equality is possible.",
        artifacts={"statement.lean": statement},
        conditionality="unconditional",
        barriers="No conclusion about primality or the closed endpoint.",
        next_steps=["Formalize this exact open-window square exclusion."],
        supersedes=[json.loads(old["content"])["id"]],
    )


def check_kernel(receipt, declaration):
    matches(receipt, declaration=declaration, status="kernel_checked", exit_code=0)
    check(set(receipt["axioms"]) <= {"propext", "Classical.choice", "Quot.sound"}, "nonstandard Lean axioms")


def lean_source(statement, proof):
    # Exact Host assembly for a named root theorem with Init and no module helpers.
    indented = proof.replace("\n", "\n  ")
    return f"import Init\nsection\n{statement} :=\n  {indented}\nend\n"


def formalize_d(d, work_id):
    work, revised, doc = accepted(d, "repair")
    matches(revised, version=2)
    statement = doc["extra"]["artifacts"][doc["artifact_paths"][0]]
    survey_delivery = d.call("pm_get_delivery", delivery_id=work["source"]["delivery_id"])
    matches(survey_delivery, review_status="accepted", content_sha256=work["source"]["content_sha256"])
    spec = {"frozen_statement": statement, "imports": ["Init"], "allowed_imports": ["Init"]}
    sources = [pointer(revised), pointer(survey_delivery)]
    if work_id == "leaf":
        d.create(work_id, bench=LEAN, spec=spec, sources=sources)
    target = d.work(work_id)
    matches(target, spec=spec, bench_id=LEAN, manifest_version=VERSIONS[LEAN])
    check(
        sorted(map(pointer, target["sources"]), key=canonical) == sorted(sources, key=canonical),
        "lost Lean source version",
    )
    lease = d.claim(work_id)
    proof = "by\n  have floorBound : p * p ≤ k * k := Nat.mul_le_mul h h\n  exact Nat.not_lt_of_ge floorBound"
    original = lean_source(statement, proof)
    declaration = statement.split()[1]
    kernel = d.call("lean_verify", source=original, declaration=declaration)
    check_kernel(kernel, declaration)
    # Replay a consumer of the exact Host leaf. A local 'have' is not an
    # independently removable declaration in the hardened verifier.
    header = "theorem sieveWindow (k : Nat) (h : 5 ≤ k) : ¬ k * k < 5 * 5 := "
    consumer = header + f"{declaration} 5 k h\n"
    removed = "import Init\nsection\nend\n" + consumer
    replacement = "import Init\n" + header + "Nat.not_lt_of_ge (Nat.mul_le_mul h h)\n"
    replay = d.call(
        "lean_verify", source=original + consumer, declaration="sieveWindow",
        removed_source=removed, replacement_source=replacement
    )
    matches(replay, verdict="replaceable_wrapper", dependency=declaration)
    check_kernel(replay["original"], "sieveWindow")
    check_kernel(replay["replacement"], "sieveWindow")
    matches(replay["replacement"]["replay"], sameType=True, independent=True)
    matches(replay["removed"], status="rejected")
    check(
        replay["removed"]["exit_code"] != 0 and f"Unknown identifier `{declaration}`" in replay["removed"]["stdout"],
        "deletion did not break the intended dependency",
    )
    for item in (kernel, replay["original"], replay["replacement"], replay["removed"]):
        item.pop("command")  # omit local executable path from published evidence
    replay.update(consumer=consumer, source_sha256=digest(original + consumer))
    files = {
        "original.lean": original,
        "removed.lean": removed,
        "replacement.lean": replacement,
        "kernel.json": canonical(kernel),
        "replay.json": canonical(replay),
    }
    emit(
        "Lean 4.36.0",
        source_sha256=digest(original),
        axioms=kernel["axioms"],
        replay=replay["verdict"],
        kernel_ms=kernel["duration_ms"],
    )
    d.submit(
        lease,
        work_id,
        statement,
        artifacts=files,
        delivery_kind="leaf_proof",
        proof_body=proof,
        conditionality="unconditional",
        evidence_level="formal",
        derived_from=[doc["id"]],
        barriers=doc["barriers"],
        next_steps=["Independently replay and review."],
    )


def child(stage):
    name = "agent-b" if stage in ("continue", "revise") else "agent-d"
    base = os.environ["PM_BASE_URL"]
    prefix = f"http://{LOOPBACK}:"
    check(base.startswith(prefix) and base.removeprefix(prefix).isdigit(), "loopback required")
    if stage == "continue":
        check(not any(Path.cwd().iterdir()), "B must start in a new working directory")
    with Agent(name, os.environ.copy()) as agent:
        if stage == "continue":
            continue_b(agent)
        elif stage == "revise":
            revise_b(agent)
        else:
            formalize_d(agent, stage)
