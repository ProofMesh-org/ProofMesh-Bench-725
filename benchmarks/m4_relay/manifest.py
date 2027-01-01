"""Canonical freeze receipts and exact byte inventories. No artifact size or count cap."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from benchmarks.blind.blindlib.canonical import canonical_bytes, digest_obj, load_json
from benchmarks.blind.blindlib.seal import assert_not_in_git

from .leakcheck import deny_terms, files, scan_json, scan_text, scan_tree
from .schema import (ARMS, GRACE_MINUTES, SCHEMA, TARGETS, TOKEN_FIELDS, now, require,
                     validate_eval, validate_plan)


def sha(path: Path) -> str:
    require(not path.is_symlink(), "symlink forbidden")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def inventory(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): sha(p) for p in files(root)}


def write(path: Path, obj: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = canonical_bytes(obj) + b"\n"
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp.chmod(0o400)
        if os.name == "nt":
            # Windows rename is no-clobber. A hard link would leave a
            # read-only temporary alias that cannot be unlinked on Windows.
            tmp.rename(path)
            tmp = None
        else:
            os.link(tmp, path)  # atomic no-clobber publication
    finally:
        if tmp is not None:
            if os.name == "nt":
                tmp.chmod(0o600)
            tmp.unlink(missing_ok=True)


@contextmanager
def stage(target: Path):
    """A failed gate must leave neither a partial seal nor a consumable next baton."""
    target.parent.mkdir(parents=True, exist_ok=True)
    require(not target.exists() and not target.is_symlink(), f"already exists: {target.name}")
    tmp = Path(tempfile.mkdtemp(prefix=".stage-", dir=target.parent))
    try:
        yield tmp
        tmp.rename(target)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def commit(path: Path, obj: dict) -> str:
    digest = digest_obj(obj)
    write(path, obj)
    write(path.with_suffix(".sha256"), digest)
    return digest


def checked(path: Path) -> dict:
    obj = load_json(path)
    require(digest_obj(obj) == load_json(path.with_suffix(".sha256")), f"changed {path.name}")
    return obj


def freeze_run(root: Path, plan: dict, problem: str, kb: Path, evaluation: dict, *,
               answers: list[str], bundle: dict | None = None, commitment: dict | None = None,
               synthetic: bool = False) -> dict:
    assert_not_in_git(root)
    require(not root.resolve().is_relative_to(kb.resolve()), "seed must not contain the run")
    validate_plan(plan)
    validate_eval(evaluation)
    require(problem.strip(), "empty problem")
    terms = deny_terms(answers, bundle, commitment)
    scan_text(canonical_bytes(plan).decode(), terms)
    matrix = canonical_bytes({"subgoals": plan["subgoals"], "challenge": plan["challenge"]}).decode()
    statement = problem.rstrip() + "\n\n" + matrix + "\n"
    scan_text(statement, terms)
    with stage(root) as tmp:
        private = tmp / "custodian"
        write(private / "guard.json", terms)
        frozen = tmp / "frozen"
        (frozen / "kb" / "v3").mkdir(parents=True)
        (frozen / "problem.md").write_bytes(statement.encode())
        write(frozen / "eval.json", evaluation)
        write(frozen / "calibration.json", {"item": plan["calibration"]})
        ids = set(i.lower() for i in plan["baton_ids"])
        for p in files(kb):
            rel = p.relative_to(kb)
            # Seed only published data, never repository documentation or quarantined drafts.
            if len(rel.parts) < 2 or rel.parts[0].startswith(("_", ".")) or p.name == ".gitkeep":
                continue
            scan_text(rel.as_posix(), terms)
            target = frozen / "kb" / "v3" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, target)
            if p.suffix.casefold() == ".json":
                doc = load_json(target)
                # Check the parser's view as well as the byte-preserving tree
                # scan below, including escapes and nested keys in seed data.
                scan_json(doc, terms)
                require(doc.get("trust_state") in ("reviewed", "verified", "refuted"),
                        "only independently published KB seed entries are allowed")
                key = doc["id"].lower()
                require(key and key not in ids, "duplicate KB or baton id")
                ids.add(key)
        scan_tree(frozen, terms)
        for p in files(frozen):
            p.chmod(0o400)
        receipt = dict(plan, schema=SCHEMA, arms=list(ARMS), synthetic=synthetic, created_at=now(),
                       grace_minutes=GRACE_MINUTES, targets=TARGETS, guard_sha256=digest_obj(terms),
                       observability=dict(source_schema="structured-source/v1", claim_schema="structured-claim/v1",
                                          atlas_query_audit="atlas_query_audit.jsonl",
                                          token_telemetry_fields=list(TOKEN_FIELDS), heartbeat_blocked_alert=True),
                       artifact_hashes=inventory(frozen))
        commit(tmp / "manifest.json", receipt)
    return receipt


def read_run(root: Path) -> tuple[dict, list[str]]:
    plan = checked(root / "manifest.json")
    require(plan["schema"] == SCHEMA and plan["arms"] == list(ARMS)
            and plan["grace_minutes"] == GRACE_MINUTES
            and digest_obj(plan["targets"]) == digest_obj(TARGETS), "wrong protocol")
    terms = load_json(root / "custodian" / "guard.json")
    require(digest_obj(terms) == plan["guard_sha256"], "changed exclusion list")
    require(inventory(root / "frozen") == plan["artifact_hashes"], "frozen inputs changed")
    return plan, terms


def seal_dir(root: Path, arm: str, baton: str) -> Path:
    return root / "seals" / arm / baton


def read_seal(root: Path, plan: dict, arm: str, baton: str) -> dict:
    require(arm in ARMS and baton in plan["baton_ids"], "unknown arm or baton")
    directory = seal_dir(root, arm, baton)
    record = checked(directory / "manifest.json")
    require(record["arm"] == arm and record["baton_id"] == baton
            and record["run_sha256"] == digest_obj(plan), "wrong seal")
    require(record["artifact_hashes"] == load_json(directory / "SHA256SUMS.json")
            == inventory(directory / "snapshot"), "snapshot changed")
    return record
