"""Custodian-only state transitions. Workers get exactly one session mount."""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from benchmarks.blind.blindlib.canonical import canonical_bytes, digest_obj, load_json

from .leakcheck import files, scan_text, scan_tree
from .lean import audit_source, checked_lean
from .manifest import (checked, commit, inventory, read_run, read_seal, seal_dir,
                       sha, stage, write)
from .runtime import atlas_state, handoff, lean_command, sandbox
from .schema import (ARMS, CONTROL_KEYS, GRACE_MINUTES, SCHEMA, fields, identifier,
                     millis, monotonic_duration_ms, now, require, timestamp, token_count,
                     validate_observation)
from .telemetry import read_jsonl


@contextmanager
def _lock(root: Path, name: str, *, shared: bool = False):
    with (root / f".{name}.lock").open("a") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def _git(work: Path, *args: str) -> str:
    cmd = ["git", "-C", str(work), "-c", "core.hooksPath=/dev/null", *args]
    proc = subprocess.run(cmd, text=True, capture_output=True, timeout=60,
                          env={"PATH": os.defpath, "HOME": str(work), "GIT_CONFIG_NOSYSTEM": "1",
                               "GIT_CONFIG_GLOBAL": "/dev/null", "TMPDIR": str(work.parent)})
    require(proc.returncode == 0, f"Git {args[0]} failed")
    return proc.stdout.strip()


def _git_init(work: Path) -> None:
    _git(work, "init", "--template=", "--initial-branch=main")
    for key, value in (("user.name", "Relay"), ("user.email", "worker@example.invalid"),
                       ("gc.auto", "0"), ("maintenance.auto", "false")):
        _git(work, "config", key, value)
    _git(work, "add", "problem.md")
    _git(work, "commit", "-m", "Frozen problem")


def _git_seal(work: Path, session: dict) -> str:
    require(sha(work / ".git/config") == session["git_config_sha256"]
            and (work / ".git/HEAD").read_text().strip() == "ref: refs/heads/main", "Git metadata changed")
    _git(work, "merge-base", "--is-ancestor", session["git_head"], "HEAD")
    _git(work, "add", "-Af", "--", ".")
    _git(work, "commit", "--allow-empty", "-m", "Baton " + session["baton_id"])
    return _git(work, "rev-parse", "HEAD")


def acknowledge(root: Path, receipt: dict) -> dict:
    """Bind an independently obtained host receipt to exactly one local seal."""
    plan, _ = read_run(root)
    fields(receipt, "receipt_id arm baton_id manifest_sha256 received_at")
    identifier(receipt["receipt_id"])
    arm, baton = receipt["arm"], receipt["baton_id"]
    seal = read_seal(root, plan, arm, baton)
    require(receipt["manifest_sha256"] == digest_obj(seal), "receipt digest mismatch")
    millis(seal["sealed_at"], receipt["received_at"])
    require(plan["synthetic"] or timestamp(receipt["received_at"]) <= timestamp(now()), "future receipt")
    late = timestamp(receipt["received_at"]) > timestamp(seal["finished_at"]) + timedelta(minutes=GRACE_MINUTES)
    final = dict(receipt, truncated=late or seal["truncated"],
                 stop_reason=seal["stop_reason"] or ("submission_grace_exceeded" if late else None))
    commit(seal_dir(root, arm, baton) / "receipt.json", final)
    return final


def history(root: Path, plan: dict, arm: str, *, complete: bool = True) -> list[dict]:
    require(arm in ARMS, "invalid arm")
    events = []
    previous = None
    for index, baton in enumerate(plan["baton_ids"], 1):
        directory = seal_dir(root, arm, baton)
        if not complete and not directory.exists():
            break
        record = read_seal(root, plan, arm, baton)
        require(record["previous_sha256"] == previous and record["delivery_version"] == index,
                "seal chain mismatch")
        previous = digest_obj(record)
        require((directory / "receipt.json").is_file(), "independent upload receipt required")
        receipt = checked(directory / "receipt.json")
        require(receipt["manifest_sha256"] == previous and receipt["baton_id"] == baton
                and receipt["arm"] == arm, "wrong receipt")
        record.update(truncated=receipt["truncated"], stop_reason=receipt["stop_reason"])
        events.append(dict(record, manifest_sha256=previous, receipt=receipt))
    return events


def interrupted_lineage(rows: list[dict]) -> dict[str, list[str]]:
    """Map excluded batons to the interrupted ancestors in this ordered relay."""
    excluded = {}
    for row in rows:
        baton = row["baton_id"]
        origins = {baton} if row["truncated"] else set()
        for ref in row["sources"]:
            origins.update(excluded.get(ref["id"], ()))
        if origins:
            excluded[baton] = sorted(origins)
    return excluded


def project_kb(root: Path, kb: Path, events: list[dict], terms: list[str]) -> None:
    """Build the worker and audit view from the seed and individual acknowledged deltas."""
    shutil.copytree(root / "frozen/kb/v3", kb, copy_function=shutil.copyfile)
    (kb / "_drafts").mkdir()
    excluded = interrupted_lineage(events)
    for event in events:
        baton = event["baton_id"]
        if baton in excluded or event["trust_state"] == "draft":
            continue
        # A seal predates its upload acknowledgement. Inheriting its entire KB
        # would silently carry late updates, including refutations, into Atlas.
        source = seal_dir(root, "C", baton) / "snapshot/work/kb/v3"
        updates = [p for p in source.glob(f"*/{baton}.json") if p.parent.name != "_drafts"]
        require(len(updates) == 1 and load_json(updates[0])["id"] == baton, "missing KB update")
        dest = kb / updates[0].relative_to(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        require(not dest.exists(), "KB update collision")
        shutil.copyfile(updates[0], dest)
    scan_tree(kb, terms)


def _project(root: Path, work: Path, plan: dict, arm: str, prior: list[dict], terms: list[str]) -> None:
    excluded = interrupted_lineage(prior)
    timely = [e for e in prior if e["baton_id"] not in excluded]
    if arm == "B" and timely:
        last = seal_dir(root, arm, timely[-1]["baton_id"]) / "snapshot/work"
        shutil.copytree(last, work, copy_function=shutil.copyfile)
        return
    work.mkdir()
    shutil.copyfile(root / "frozen/problem.md", work / "problem.md")
    if arm == "B":
        _git_init(work)
    stale = {}
    if arm == "C":
        kb = work / "kb/v3"
        project_kb(root, kb, prior, terms)
        stale = atlas_state(kb, [e["baton_id"] for e in timely])
    if arm == "C" or (arm == "A" and len(prior) == len(plan["baton_ids"]) - 1):
        for event in timely:
            if arm == "C" and (event["trust_state"] not in ("reviewed", "verified")
                               or event["baton_id"] in stale):
                continue
            baton = event["baton_id"]
            for name in event["review_files"]:
                dest = work / "inputs" / baton / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(seal_dir(root, arm, baton) / "snapshot/work" / name, dest)


def start_baton(root: Path, arm: str, baton: str, *, agent_id: str, session_id: str,
                history_messages: int) -> Path:
    plan, terms = read_run(root)
    require(arm in ARMS and baton in plan["baton_ids"], "unknown arm or baton")
    require(type(history_messages) is int and history_messages == 0, "fresh context required")
    identifier(session_id)
    identifier(agent_id)
    scan_text(agent_id, terms)
    with _lock(root, "sessions"):
        prior = history(root, plan, arm, complete=False)
        require(len(prior) == plan["baton_ids"].index(baton), "out-of-order baton")
        for p in (root / "sessions").glob("*/*/open.json"):
            other = checked(p)
            require(other["session_id"] != session_id and other["agent_id"] != agent_id,
                    "session or agent reused")
        target = root / "sessions" / arm / baton
        with stage(target) as tmp:
            work = tmp / "work"
            _project(root, work, plan, arm, prior, terms)
            scan_tree(work, terms, git=arm == "B")
            session = dict(schema=SCHEMA, arm=arm, baton_id=baton, agent_id=agent_id, session_id=session_id,
                           history_messages=0, run_sha256=digest_obj(plan), delivery_version=len(prior) + 1,
                           previous_sha256=prior[-1]["manifest_sha256"] if prior else None,
                           grace_minutes=GRACE_MINUTES, **{k: plan[k] for k in CONTROL_KEYS})
            if arm == "B":
                session.update(git_config_sha256=sha(work / ".git/config"), git_head=_git(work, "rev-parse", "HEAD"))
            else:
                session["inputs"] = inventory(work)
            session["started_at"] = now()
            session["started_monotonic_ns"] = time.monotonic_ns()
            commit(tmp / "open.json", session)
    return target / "work"


def _active(root: Path, arm: str, baton: str, plan: dict, terms: list[str]) -> tuple[Path, dict]:
    require(arm in ARMS and baton in plan["baton_ids"], "unknown arm or baton")
    directory = root / "sessions" / arm / baton
    require(not seal_dir(root, arm, baton).exists(), "baton already sealed")
    session = checked(directory / "open.json")
    require(session["run_sha256"] == digest_obj(plan) and session["arm"] == arm
            and session["baton_id"] == baton, "wrong session")
    work = directory / "work"
    scan_tree(work, terms, git=arm == "B")
    require(sha(work / "problem.md") == plan["artifact_hashes"]["problem.md"], "problem changed")
    if arm != "B":
        inputs = {k: v for k, v in inventory(work).items() if k.startswith(("inputs/", "kb/"))
                  or k == "problem.md"}
        require(inputs == session["inputs"], "relay inputs changed")
    return work, session


def run_worker(root: Path, arm: str, baton: str, command: list[str]) -> int:
    """One fresh process per tool invocation. The provider owns the conversation boundary."""
    require(arm in ARMS and command, "missing arm or worker command")
    with _lock(root, arm, shared=True):
        plan, terms = read_run(root)
        work, session = _active(root, arm, baton, plan, terms)
        interruption = work.parent / "interruption.json"
        require(not interruption.exists(), "interrupted baton must be sealed")
        remaining = plan["budget_minutes"] * 60 - millis(session["started_at"], now()) / 1000
        try:
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, 0)
            isolated = sandbox(work, arm)
            marker = isolated.index("--")
            isolated[marker:marker] = ["--setenv", "PM1227_ATLAS_AUDIT_PATH", "/work/atlas_query_audit.jsonl",
                                       "--setenv", "PM1227_RELAY_ARM", arm,
                                       "--setenv", "PM1227_RELAY_BATON_ID", baton,
                                       "--setenv", "PM1227_RELAY_ROLE", "worker"]
            proc = subprocess.run(isolated + command, timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            write(interruption, {"stop_reason": "budget_exceeded"})
            raise ValueError("baton budget expired, seal the interrupted baton") from exc
        scan_tree(work, terms, git=arm == "B")
        return proc.returncode


def _publish(work: Path, record: dict) -> None:
    """Only the custodian can move a six-field draft into the published C corpus."""
    review = record["review"]
    decision = review["decision"] if review and not record["truncated"] else "needs_revision"
    state = {"accepted": "reviewed", "refuted": "refuted", "needs_revision": "draft"}[decision]
    record["trust_state"] = state
    if record["arm"] != "C" or not record.get("handoff"):
        return
    kb = work / "kb/v3"
    baton = record["baton_id"]
    item = handoff.handoff_from_dict(record["handoff"])
    item.author_id = record["agent_id"]
    item.depends_on = [r["id"] for r in record["sources"]]
    item.model_id = record["model"]
    item.wall_clock_ms = record["wall_clock_ms"]
    item.tokens_used_by_task = token_count(record["tokens_used"])
    item.artifact_paths = record["review_files"]
    item.compute_artifact_hashes(work)
    item.save_draft(kb, baton)
    if review and not record["truncated"]:
        artifact = None
        if "lean_path" in review:
            raw = (work / review["lean_path"]).read_bytes()
            require(checked_lean(audit_source(raw.decode("utf-8"))), "cannot promote without a clean Lean audit")
            artifact = (review["lean_path"], raw, review["declaration"])
            if item.target_statement:
                state = "verified"
        path = handoff.promote_draft_to_kb_v3(
            kb, baton, reviewer_id=review["reviewer_id"], author_id=item.author_id,
            decision="accepted" if decision == "accepted" else "needs_revision",
            statement_false=decision == "refuted", review_note=review["note"],
            lean_artifact=artifact, lean_command=lean_command() if artifact else None)
        require(load_json(path)["trust_state"] == state, "inconsistent promotion")
        record["trust_state"] = state
    record["needs_recheck"] = atlas_state(kb, [baton, *item.depends_on])


def seal_baton(root: Path, arm: str, baton: str, observation: dict, *, logs: Path | None = None) -> dict:
    require(arm in ARMS, "invalid arm")
    with _lock(root, arm):
        plan, terms = read_run(root)
        work, session = _active(root, arm, baton, plan, terms)
        prior = history(root, plan, arm, complete=False)
        require(len(prior) == session["delivery_version"] - 1, "changed prior seal")
        interruption = work.parent / "interruption.json"
        if interruption.exists():
            observation = dict(observation, truncated=True, stop_reason=load_json(interruption)["stop_reason"])
        obs = validate_observation(observation, arm, session["agent_id"], plan)
        require(arm != "A" or baton == plan["baton_ids"][-1] or not obs["sources"],
                "independent A worker cannot consume prior results")
        scan_text(canonical_bytes(obs).decode(), terms)
        finish = obs.get("finished_at") or now()
        start = session["started_at"]
        duration, clock_skew_detected, clock_skew_ms = monotonic_duration_ms(
            session.get("started_monotonic_ns"), time.monotonic_ns(), start, finish
        )
        if not plan["synthetic"] and not clock_skew_detected:
            millis(finish, now())
        action = obs["first_substantive_action_at"]
        if action is not None:
            millis(start, action)
            if not clock_skew_detected:
                millis(action, finish)
        if not clock_skew_detected and timestamp(finish) > timestamp(start) + timedelta(minutes=plan["budget_minutes"]):
            obs.update(truncated=True, stop_reason=obs["stop_reason"] or "budget_exceeded")
        elif clock_skew_detected and duration > plan["budget_minutes"] * 60_000:
            obs.update(truncated=True, stop_reason=obs["stop_reason"] or "budget_exceeded")
        record = dict(
            session, **obs, wall_clock_ms=duration,
            clock_skew_detected=clock_skew_detected, clock_skew_ms=clock_skew_ms,
        )
        record["finished_at"] = finish
        audit_path = work / "atlas_query_audit.jsonl"
        queries = read_jsonl(audit_path)
        for q in queries:
            timestamp(q["timestamp"])
            if q.get("arm") is not None and q["arm"] != arm:
                raise ValueError(f"atlas_query arm mismatch: expected {arm}, got {q['arm']}")
            if q.get("baton_id") is not None and q["baton_id"] != baton:
                raise ValueError(f"atlas_query baton_id mismatch: expected {baton}, got {q['baton_id']}")
        record["atlas_queries"] = queries
        names = inventory(work)
        for name in record["review_files"]:
            require(name in names and not name.startswith((".git/", "inputs/", "kb/"))
                    and name != "problem.md" and Path(name).suffix.lower() in {".lean", ".md", ".py", ".json", ".txt"},
                    "invalid review artifact")
        target = seal_dir(root, arm, baton)
        with stage(target) as tmp:
            snapshot = tmp / "snapshot"
            out = snapshot / "work"
            shutil.copytree(work, out, copy_function=shutil.copyfile)
            require(inventory(out) == names, "workspace changed during freeze")
            if arm == "B":
                record["git_commit"] = _git_seal(out, session)
            _publish(out, record)
            scan_tree(out, terms, git=arm == "B")
            if logs is not None:
                require(not root.resolve().is_relative_to(logs.resolve()), "logs must not contain the run")
                scan_tree(logs, terms, chat=False)
                shutil.copytree(logs, snapshot / "private_logs", copy_function=shutil.copyfile)
                scan_tree(snapshot / "private_logs", terms, chat=False)
            record.update(artifact_hashes=inventory(snapshot), leak_audit_passed=True, sealed_at=now())
            for p in files(snapshot):
                p.chmod(0o400)
            write(tmp / "SHA256SUMS.json", record["artifact_hashes"])
            digest = commit(tmp / "manifest.json", record)
        if plan["synthetic"]:
            acknowledge(root, dict(receipt_id="synthetic-" + digest, arm=arm, baton_id=baton,
                                   manifest_sha256=digest, received_at=record["sealed_at"]))
        return record
