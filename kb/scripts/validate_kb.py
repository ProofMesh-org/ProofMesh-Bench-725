#!/usr/bin/env python3
"""Zero-dependency, offline, zero-execution KB shard validator (v4.2).

Enforces:
- No symlinks, no path traversal, single file <= 256 KiB;
- Strict filename pattern YYYY-MM-DD-<hash8>-<slug>.json where <hash8> is the
  first 8 hex chars of SHA-256 over the file's LF UTF-8 bytes;
- Directory permission separation:
  - kb/entries/auto_data.d/: ONLY kind in {attempt, upstream_index_note} and
    status in {draft, machine_checked} (forbids expert_reviewed);
  - kb/entries/reviewed.d/: ONLY kind in {gap, barrier, operator, counterexample,
    statement_scope_audit};
- Unique canonical_id across shards;
- Monotonic dependency_tier propagation: tier(node) >= max(tier(dep));
- Optional --git-base <ref> strict append-only check on kb/entries/ and kb/snapshots/.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_FILE_BYTES = 256 * 1024

FILENAME_RE = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}-([0-9a-f]{8})-[a-z0-9][a-z0-9-]*\.json\Z")
CANONICAL_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:/@-]{2,159}\Z")
ISO_UTC_RE = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
SHA1_RE = re.compile(r"\A[0-9a-f]{40}\Z")
SLOT_ID_RE = re.compile(r"\Av[0-9]+\.[0-9]+\.[0-9]+_mathlib-[0-9a-f]{8}\Z")
UPSTREAM_REF_RE = re.compile(r"\Aupstream:([A-Za-z0-9_.-]+)@([0-9a-f]{7,40})(?:/(.+))?\Z")
CONDITIONAL_MARKER_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:EffectiveABC|ClassicalABC|SharpHigherABC|ExtendedRiemannHypothesis|GRH|ERH|RH|ABC)(?![A-Za-z0-9])"
)

SELF_HOSTED_REPO = "ProofMesh-org/ProofMesh-Bench-725"
SELF_HOSTED_LICENSE = "MIT"
ALLOWED_ENTRIES_SUBDIRS = {"auto_data.d", "reviewed.d", "lean_kits.d"}

AUTO_DATA_KINDS = {"attempt", "upstream_index_note"}
AUTO_DATA_STATUSES = {"draft", "machine_checked"}
AUTO_DATA_EVIDENCE_LEVELS = {"metadata", "numerical", "heuristic", "formal_pending"}
REVIEW_VERDICTS = {"approved", "changes_requested", "rejected"}
REVIEWED_KINDS = {
    "gap",
    "barrier",
    "operator",
    "counterexample",
    "statement_scope_audit",
}
ALL_STATUSES = {
    "draft",
    "machine_checked",
    "expert_reviewed",
    "disputed",
    "refuted",
    "retracted",
    "machine_verified_statement_pending",
}
DATASET_SPLITS = {"explore", "val", "blind_holdout", "regression_seed"}
EVIDENCE_LEVELS = {
    "metadata",
    "numerical",
    "heuristic",
    "formal_pending",
    "formal_verified",
}
DEPENDENCY_TIER_RANK = {
    "unconditional": 0,
    "conditional_strong_theorem": 1,
    "conjectural": 2,
}

REQUIRED_ENTRY_KEYS = {
    "schema_version",
    "canonical_id",
    "kind",
    "status",
    "supersedes",
    "dependency_tier",
    "depends_on",
    "dataset_split",
    "evidence_level",
    "created_at",
    "author",
    "author_self_check",
    "independent_review",
    "summary",
    "evidence_refs",
}
ALLOWED_ENTRY_KEYS = REQUIRED_ENTRY_KEYS | {"gap_bounds", "metrics", "refutes"}
ALLOWED_EXTERNAL_PREFIXES = ("ext:", "upstream:")
ALLOWED_N0_KINDS = {"explicit", "effective_unspecified", "ineffective"}


def validate_no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate JSON key: {k!r}")
        obj[k] = v
    return obj


def read_strict_lf_json(path: Path) -> tuple[bytes, Any]:
    if path.is_symlink():
        raise ValueError("symlink files are forbidden")
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("only regular files are allowed")
    if st.st_size > MAX_FILE_BYTES:
        raise ValueError(f"file size {st.st_size} exceeds limit {MAX_FILE_BYTES} bytes")
    with path.open("rb") as f:
        raw = f.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError(f"file size {len(raw)} exceeds limit {MAX_FILE_BYTES} bytes")
    if b"\r" in raw:
        raise ValueError("CRLF line endings forbidden; use LF UTF-8")
    data = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=validate_no_duplicate_keys,
        parse_constant=lambda c: (_ for _ in ()).throw(
            ValueError(f"non-standard JSON constant forbidden: {c}")
        ),
    )
    return raw, data


def _find_git_repo_root(kb_root: Path) -> Path | None:
    resolved = kb_root.resolve()
    for candidate in (resolved, *resolved.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _is_safe_snapshot_path(fpath: str) -> bool:
    if (
        not fpath
        or fpath.startswith("/")
        or fpath.startswith("-")
        or "\\" in fpath
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in fpath)
    ):
        return False
    return all(part not in ("", ".", "..") for part in fpath.split("/"))


def _path_in_snapshot(rel_path: str, files_by_path: dict[str, str]) -> bool:
    if rel_path in files_by_path:
        return True
    prefix = rel_path.rstrip("/") + "/"
    return any(fp.startswith(prefix) for fp in files_by_path)


def _verify_self_hosted_snapshot_git_tree(
    snap_name: str,
    commit: str,
    files_by_path: dict[str, str],
    git_root: Path,
) -> list[str]:
    errs: list[str] = []
    try:
        commit_check = subprocess.run(
            ["git", "-C", str(git_root), "cat-file", "-t", commit],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"{snap_name}: failed to inspect self-hosted commit {commit}: {exc}"]

    if commit_check.returncode != 0 or commit_check.stdout.strip() != "commit":
        shallow = subprocess.run(
            ["git", "-C", str(git_root), "rev-parse", "--is-shallow-repository"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        if shallow.returncode == 0 and shallow.stdout.strip() == "true":
            return errs
        return [f"{snap_name}: self-hosted commit {commit} not found in local git history"]

    for fpath, expected_blob in sorted(files_by_path.items()):
        try:
            ls_proc = subprocess.run(
                ["git", "-C", str(git_root), "-c", "core.quotepath=false", "ls-tree", commit, "--", fpath],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            errs.append(f"{snap_name}: git ls-tree failed for {fpath!r}: {exc}")
            continue
        lines = [ln for ln in ls_proc.stdout.splitlines() if ln.strip()]
        if ls_proc.returncode != 0 or len(lines) != 1:
            errs.append(
                f"{snap_name}: self-hosted file {fpath!r} does not exist at commit {commit[:12]}"
            )
            continue
        meta_raw, _, entry_path = lines[0].partition("\t")
        meta_parts = meta_raw.split()
        if (
            entry_path != fpath
            or len(meta_parts) < 3
            or meta_parts[1] != "blob"
            or meta_parts[0] not in ("100644", "100755")
        ):
            errs.append(
                f"{snap_name}: self-hosted path {fpath!r} at commit {commit[:12]} is not a regular git blob"
            )
            continue
        actual_blob = meta_parts[2]
        if actual_blob != expected_blob:
            errs.append(
                f"{snap_name}: blob_sha mismatch for {fpath!r} at {commit[:12]} "
                f"(snapshot={expected_blob[:12]}, git={actual_blob[:12]})"
            )
    return errs


def _load_and_validate_snapshots(
    kb_root: Path,
    *,
    repo_root: Path | None = None,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    errs: list[str] = []
    by_source_id: dict[str, dict[str, Any]] = {}
    snap_dir = kb_root / "snapshots"
    if snap_dir.is_symlink():
        return ["kb/snapshots/ must not be a symlink"], by_source_id
    if not snap_dir.is_dir():
        return ["missing kb/snapshots/ directory"], by_source_id
    files: list[Path] = []
    for p in sorted(snap_dir.iterdir()):
        if p.name.startswith("."):
            errs.append(f"snapshots/{p.name}: hidden dotfiles are forbidden")
            continue
        if p.is_symlink() or not p.is_file():
            errs.append(f"snapshots/{p.name}: only regular files allowed")
            continue
        if p.suffix == ".json":
            files.append(p)
    if not files:
        errs.append("kb/snapshots/ contains no snapshot JSON files")
        return errs, by_source_id

    git_root = repo_root if repo_root is not None else _find_git_repo_root(kb_root)
    for p in files:
        try:
            _, data = read_strict_lf_json(p)
        except Exception as exc:
            errs.append(f"{p.name}: {exc}")
            continue
        if not isinstance(data, dict):
            errs.append(f"{p.name}: snapshot must be a JSON object")
            continue
        for key in ("schema_version", "source_id", "repo", "commit", "license", "slot_id", "mathlib_rev", "files"):
            if key not in data:
                errs.append(f"{p.name}: missing required key {key!r}")
        sv = data.get("schema_version")
        if type(sv) is not int or sv != 1:
            errs.append(f"{p.name}: schema_version must be integer 1")
        sid = data.get("source_id")
        if not isinstance(sid, str) or not sid.strip():
            errs.append(f"{p.name}: source_id must be a non-empty string")
        elif sid in by_source_id:
            errs.append(f"{p.name}: duplicate snapshot source_id {sid!r}")
        repo = data.get("repo")
        if not isinstance(repo, str) or not repo.strip():
            errs.append(f"{p.name}: repo must be a non-empty string")
        lic = data.get("license")
        if not isinstance(lic, str) or not lic.strip():
            errs.append(f"{p.name}: license must be a non-empty string")
        commit = data.get("commit")
        commit_ok = isinstance(commit, str) and bool(SHA1_RE.match(commit))
        if not commit_ok:
            errs.append(f"{p.name}: commit must be a 40-char lowercase git SHA")
        mathlib_rev = data.get("mathlib_rev")
        mrev_ok = isinstance(mathlib_rev, str) and bool(SHA1_RE.match(mathlib_rev))
        if not mrev_ok:
            errs.append(f"{p.name}: mathlib_rev must be a 40-char lowercase git SHA")
        slot_id = data.get("slot_id")
        slot_ok = isinstance(slot_id, str) and bool(SLOT_ID_RE.match(slot_id))
        if not slot_ok:
            errs.append(f"{p.name}: slot_id must match vX.Y.Z_mathlib-<rev8>")
        elif mrev_ok and not slot_id.endswith(f"mathlib-{mathlib_rev[:8]}"):
            errs.append(
                f"{p.name}: slot_id {slot_id!r} does not match mathlib_rev prefix {mathlib_rev[:8]!r}"
            )

        files_by_path: dict[str, str] = {}
        files_list = data.get("files")
        if not isinstance(files_list, list) or not files_list:
            errs.append(f"{p.name}: files must be a non-empty list")
        else:
            for idx, item in enumerate(files_list):
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    errs.append(f"{p.name}: files[{idx}] invalid entry")
                    continue
                fpath = item["path"]
                if not _is_safe_snapshot_path(fpath):
                    errs.append(f"{p.name}: files[{idx}].path unsafe: {fpath!r}")
                    continue
                blob_sha = item.get("blob_sha")
                if not isinstance(blob_sha, str) or not SHA1_RE.match(blob_sha):
                    errs.append(f"{p.name}: files[{idx}].blob_sha invalid")
                    continue
                if fpath in files_by_path:
                    errs.append(f"{p.name}: duplicate files path {fpath!r}")
                    continue
                files_by_path[fpath] = blob_sha

        if repo == SELF_HOSTED_REPO:
            if lic != SELF_HOSTED_LICENSE:
                errs.append(
                    f"{p.name}: self-hosted snapshot license must be {SELF_HOSTED_LICENSE!r}, got {lic!r}"
                )
            if commit_ok and files_by_path and git_root is not None and (git_root / ".git").exists():
                errs.extend(
                    _verify_self_hosted_snapshot_git_tree(
                        p.name, commit, files_by_path, git_root
                    )
                )

        if isinstance(sid, str) and sid.strip() and sid not in by_source_id:
            enriched = dict(data)
            enriched["_files_by_path"] = files_by_path
            enriched["_filename"] = p.name
            by_source_id[sid] = enriched
    return errs, by_source_id


def validate_snapshots(kb_root: Path, *, repo_root: Path | None = None) -> list[str]:
    errs, _ = _load_and_validate_snapshots(kb_root, repo_root=repo_root)
    return errs


def _has_verified_lean_kit_ref(evidence_refs: list[str], kb_root: Path | None) -> bool:
    for ref in evidence_refs:
        rel = ref
        if rel.startswith("kb/"):
            rel = rel[3:]
        if not rel.startswith("entries/lean_kits.d/") or not rel.endswith("meta.json"):
            continue
        if "\\" in rel or rel.startswith("/") or any(p in ("", ".", "..") for p in rel.split("/")):
            continue
        if kb_root is None:
            return True
        kits_root = kb_root / "entries" / "lean_kits.d"
        if kits_root.is_symlink() or not kits_root.is_dir():
            continue
        cur = kb_root
        symlink_hit = False
        for part in rel.split("/"):
            cur = cur / part
            if cur.is_symlink():
                symlink_hit = True
                break
        if symlink_hit or not cur.is_file():
            continue
        try:
            resolved_kits = kits_root.resolve()
            resolved_meta = cur.resolve()
            if resolved_kits not in resolved_meta.parents:
                continue
            _, meta = read_strict_lf_json(cur)
        except Exception:
            continue
        if not isinstance(meta, dict):
            continue
        if cur.name == "template-meta.json" and meta.get("status") == "template":
            continue
        return True
    return False


def validate_entry_object(
    label: str,
    bucket: str,
    data: Any,
    *,
    kb_root: Path | None = None,
) -> list[str]:
    errs: list[str] = []
    if not isinstance(data, dict):
        return [f"{label}: entry must be a JSON object"]
    extra = set(data.keys()) - ALLOWED_ENTRY_KEYS
    if extra:
        errs.append(f"{label}: unexpected keys {sorted(extra)}")
    missing = REQUIRED_ENTRY_KEYS - set(data.keys())
    if missing:
        errs.append(f"{label}: missing required keys {sorted(missing)}")
    if type(data.get("schema_version")) is not int or data.get("schema_version") != 1:
        errs.append(f"{label}: schema_version must be integer 1")
    cid = data.get("canonical_id")
    if not isinstance(cid, str) or not CANONICAL_ID_RE.match(cid):
        errs.append(f"{label}: invalid canonical_id")
    kind = data.get("kind")
    status = data.get("status")
    evidence_level = data.get("evidence_level")
    if bucket == "auto_data.d":
        if kind not in AUTO_DATA_KINDS:
            errs.append(f"{label}: kind {kind!r} forbidden in auto_data.d/ (move to reviewed.d/)")
        if status not in AUTO_DATA_STATUSES:
            errs.append(f"{label}: status {status!r} forbidden in auto_data.d/ (only draft/machine_checked)")
        if evidence_level not in AUTO_DATA_EVIDENCE_LEVELS:
            errs.append(
                f"{label}: evidence_level {evidence_level!r} forbidden in auto_data.d/ "
                f"(allowed: {sorted(AUTO_DATA_EVIDENCE_LEVELS)})"
            )
    elif bucket == "reviewed.d":
        if kind not in REVIEWED_KINDS:
            errs.append(f"{label}: kind {kind!r} should live in auto_data.d/, not reviewed.d/")
        if status not in ALL_STATUSES:
            errs.append(f"{label}: invalid status {status!r}")
    if data.get("supersedes") is not None and (
        not isinstance(data.get("supersedes"), str) or not CANONICAL_ID_RE.match(data["supersedes"])
    ):
        errs.append(f"{label}: supersedes must be null or valid canonical_id")
    if data.get("refutes") is not None and (
        not isinstance(data.get("refutes"), str) or not CANONICAL_ID_RE.match(data["refutes"])
    ):
        errs.append(f"{label}: refutes must be null or valid canonical_id")
    if status in {"retracted", "refuted"} and data.get("supersedes") is None and kind != "counterexample":
        errs.append(f"{label}: tombstone status {status!r} requires non-null supersedes (except counterexample)")
    if data.get("dependency_tier") not in DEPENDENCY_TIER_RANK:
        errs.append(f"{label}: invalid dependency_tier {data.get('dependency_tier')!r}")
    deps = data.get("depends_on")
    if not isinstance(deps, list) or not all(isinstance(d, str) and CANONICAL_ID_RE.match(d) for d in deps):
        errs.append(f"{label}: depends_on must be a list of valid canonical_ids")
    elif len(set(deps)) != len(deps):
        errs.append(f"{label}: depends_on contains duplicates")
    if data.get("dataset_split") not in DATASET_SPLITS:
        errs.append(f"{label}: invalid dataset_split {data.get('dataset_split')!r}")
    if evidence_level not in EVIDENCE_LEVELS:
        errs.append(f"{label}: invalid evidence_level {evidence_level!r}")
    if not isinstance(data.get("created_at"), str) or not ISO_UTC_RE.match(data["created_at"]):
        errs.append(f"{label}: created_at must be ISO UTC timestamp YYYY-MM-DDTHH:MM:SSZ")
    if not isinstance(data.get("author"), str) or not data["author"].strip():
        errs.append(f"{label}: author must be non-empty string")
    asc = data.get("author_self_check")
    if not isinstance(asc, dict) or not {"passed", "command", "notes"}.issubset(asc.keys()) or not isinstance(asc.get("passed"), bool):
        errs.append(f"{label}: invalid author_self_check")
    rev = data.get("independent_review")
    rev_valid = False
    if rev is not None:
        if not isinstance(rev, dict) or not {"reviewer", "verdict", "reviewed_at", "notes"}.issubset(rev.keys()):
            errs.append(f"{label}: invalid independent_review")
        else:
            rev_ok = True
            reviewer = rev.get("reviewer")
            if not isinstance(reviewer, str) or not reviewer.strip():
                errs.append(f"{label}: independent_review.reviewer must be a non-empty string")
                rev_ok = False
            elif reviewer == data.get("author"):
                errs.append(f"{label}: independent_review.reviewer must differ from author")
                rev_ok = False
            if rev.get("verdict") not in REVIEW_VERDICTS:
                errs.append(f"{label}: independent_review.verdict invalid: {rev.get('verdict')!r}")
                rev_ok = False
            reviewed_at = rev.get("reviewed_at")
            if not isinstance(reviewed_at, str) or not ISO_UTC_RE.match(reviewed_at):
                errs.append(f"{label}: independent_review.reviewed_at must be ISO UTC timestamp")
                rev_ok = False
            if not isinstance(rev.get("notes"), str):
                errs.append(f"{label}: independent_review.notes must be a string")
                rev_ok = False
            excluded = rev.get("excluded_parties")
            if excluded is not None:
                if not isinstance(excluded, list) or not all(isinstance(x, str) and x.strip() for x in excluded):
                    errs.append(f"{label}: independent_review.excluded_parties must be a list of non-empty strings")
                    rev_ok = False
                elif reviewer in excluded:
                    errs.append(f"{label}: independent_review.reviewer {reviewer!r} is in excluded_parties")
                    rev_ok = False
            a_holder = rev.get("author_holder")
            r_holder = rev.get("reviewer_holder")
            if a_holder and r_holder and a_holder == r_holder:
                errs.append(f"{label}: independent_review reviewer_holder must differ from author_holder")
                rev_ok = False
            rev_valid = rev_ok
    if status == "expert_reviewed" and (not rev_valid or not isinstance(rev, dict) or rev.get("verdict") != "approved"):
        errs.append(f"{label}: status='expert_reviewed' requires approved independent_review")
    if not isinstance(data.get("summary"), str) or not data["summary"].strip():
        errs.append(f"{label}: summary must be non-empty string")
    ev_refs = data.get("evidence_refs")
    ev_refs_valid = isinstance(ev_refs, list) and all(isinstance(r, str) and r.strip() for r in ev_refs)
    if not ev_refs_valid:
        errs.append(f"{label}: evidence_refs must be a list of non-empty strings")
    if bucket == "reviewed.d" and evidence_level == "formal_verified":
        if not isinstance(asc, dict) or asc.get("passed") is not True:
            errs.append(f"{label}: evidence_level='formal_verified' requires author_self_check.passed=true")
        if not rev_valid or not isinstance(rev, dict) or rev.get("verdict") != "approved":
            errs.append(f"{label}: evidence_level='formal_verified' requires approved independent_review")
        if not ev_refs_valid or not _has_verified_lean_kit_ref(ev_refs, kb_root):
            errs.append(
                f"{label}: evidence_level='formal_verified' requires an evidence_refs link to a valid kb/entries/lean_kits.d/ kit meta"
            )
    gb = data.get("gap_bounds")
    if gb is not None:
        if not isinstance(gb, dict):
            errs.append(f"{label}: gap_bounds must be an object")
        else:
            if gb.get("baseline_script_sha256") is not None:
                if not isinstance(gb["baseline_script_sha256"], str) or not SHA256_RE.match(gb["baseline_script_sha256"]):
                    errs.append(f"{label}: gap_bounds.baseline_script_sha256 invalid")
            if gb.get("n0_kind") is not None and gb["n0_kind"] not in ALLOWED_N0_KINDS:
                errs.append(f"{label}: gap_bounds.n0_kind invalid: {gb['n0_kind']!r}")
            if gb.get("hypotheses_used") is not None and (
                not isinstance(gb["hypotheses_used"], list)
                or not all(isinstance(h, str) and h.strip() for h in gb["hypotheses_used"])
            ):
                errs.append(f"{label}: gap_bounds.hypotheses_used must be list of non-empty strings")
    return errs


def _validate_external_ref(
    label: str,
    ref_key: str,
    ref: str,
    tier: Any,
    snapshots_by_source_id: dict[str, dict[str, Any]],
) -> list[str]:
    errs: list[str] = []
    if ref.startswith("upstream:"):
        m = UPSTREAM_REF_RE.match(ref)
        if not m:
            errs.append(f"{label}: invalid upstream {ref_key} reference {ref!r}")
            return errs
        src_id, _rev, sub_path = m.group(1), m.group(2), m.group(3)
        snap = snapshots_by_source_id.get(src_id)
        if snap is None:
            errs.append(
                f"{label}: unknown upstream snapshot source_id {src_id!r} in {ref_key} ({ref!r})"
            )
            return errs
        if sub_path and not _path_in_snapshot(sub_path, snap.get("_files_by_path", {})):
            errs.append(
                f"{label}: upstream path {sub_path!r} not found in snapshot {src_id!r}"
            )
        if ref_key == "depends_on" and tier == "unconditional":
            if CONDITIONAL_MARKER_RE.search(ref):
                errs.append(
                    f"{label}: dependency_tier='unconditional' cannot depend on conditional upstream reference {ref!r}"
                )
            if snap.get("dependency_tier") != "unconditional":
                errs.append(
                    f"{label}: dependency_tier='unconditional' cannot depend on upstream snapshot "
                    f"{src_id!r} without explicit dependency_tier='unconditional'"
                )
    elif ref.startswith("ext:"):
        suffix = ref[len("ext:") :]
        if not suffix.strip():
            errs.append(f"{label}: empty ext: {ref_key} reference {ref!r}")
            return errs
        if ref_key == "depends_on" and tier == "unconditional" and CONDITIONAL_MARKER_RE.search(ref):
            errs.append(
                f"{label}: dependency_tier='unconditional' cannot depend on conditional external reference {ref!r}"
            )
    return errs


def validate_kb(kb_root: Path, *, repo_root: Path | None = None) -> list[str]:
    errs: list[str] = []
    if kb_root.is_symlink():
        return [f"KB root must not be a symlink: {kb_root}"]
    if not kb_root.is_dir():
        return [f"KB root not found: {kb_root}"]
    snap_errs, snapshots_by_source_id = _load_and_validate_snapshots(kb_root, repo_root=repo_root)
    errs.extend(snap_errs)

    entries_dir = kb_root / "entries"
    if entries_dir.is_symlink():
        errs.append("kb/entries/ must not be a symlink")
        return errs
    if not entries_dir.is_dir():
        errs.append("missing kb/entries/ directory")
        return errs

    for child in sorted(entries_dir.iterdir()):
        if child.name not in ALLOWED_ENTRIES_SUBDIRS:
            errs.append(
                f"entries/{child.name}: unexpected entry under kb/entries/ "
                f"(allowed: {sorted(ALLOWED_ENTRIES_SUBDIRS)})"
            )

    entries_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
    for bucket in ("auto_data.d", "reviewed.d"):
        bucket_dir = entries_dir / bucket
        if bucket_dir.is_symlink():
            errs.append(f"kb/entries/{bucket}/ must not be a symlink")
            continue
        if not bucket_dir.is_dir():
            errs.append(f"missing kb/entries/{bucket}/ directory")
            continue
        for p in sorted(bucket_dir.iterdir()):
            label = f"entries/{bucket}/{p.name}"
            if p.is_symlink():
                errs.append(f"{label}: symlinks are forbidden")
                continue
            if p.name.startswith("."):
                errs.append(f"{label}: hidden dotfiles are forbidden")
                continue
            if not p.is_file():
                errs.append(f"{label}: only regular files allowed")
                continue
            m = FILENAME_RE.match(p.name)
            if not m:
                errs.append(f"{label}: filename must match YYYY-MM-DD-<hash8>-<slug>.json")
                continue
            expected_hash8 = m.group(1)
            try:
                raw, data = read_strict_lf_json(p)
            except Exception as exc:
                errs.append(f"{label}: {exc}")
                continue
            actual_hash8 = hashlib.sha256(raw).hexdigest()[:8]
            if actual_hash8 != expected_hash8:
                errs.append(f"{label}: hash8 mismatch (filename={expected_hash8}, content={actual_hash8})")
            entry_errs = validate_entry_object(label, bucket, data, kb_root=kb_root)
            errs.extend(entry_errs)
            if isinstance(data, dict) and isinstance(data.get("canonical_id"), str):
                cid = data["canonical_id"]
                if cid in entries_by_id:
                    errs.append(f"{label}: duplicate canonical_id {cid!r} (already in {entries_by_id[cid][0]})")
                else:
                    entries_by_id[cid] = (label, data)

    # Dangling reference checks & monotonic dependency_tier propagation.
    for cid, (label, data) in entries_by_id.items():
        tier = data.get("dependency_tier")
        node_rank = DEPENDENCY_TIER_RANK.get(tier)
        for ref_key in ("supersedes", "refutes"):
            target = data.get(ref_key)
            if isinstance(target, str):
                if target.startswith(ALLOWED_EXTERNAL_PREFIXES):
                    errs.extend(_validate_external_ref(label, ref_key, target, tier, snapshots_by_source_id))
                elif target not in entries_by_id:
                    errs.append(f"{label}: dangling {ref_key} reference {target!r}")
        raw_deps = data.get("depends_on", [])
        if isinstance(raw_deps, list):
            for dep in raw_deps:
                if not isinstance(dep, str):
                    continue
                if dep.startswith(ALLOWED_EXTERNAL_PREFIXES):
                    errs.extend(_validate_external_ref(label, "depends_on", dep, tier, snapshots_by_source_id))
                    continue
                if dep not in entries_by_id:
                    errs.append(f"{label}: dangling depends_on reference {dep!r}")
                    continue
                dep_tier = entries_by_id[dep][1].get("dependency_tier")
                if node_rank is not None and dep_tier in DEPENDENCY_TIER_RANK and DEPENDENCY_TIER_RANK[dep_tier] > node_rank:
                    errs.append(
                        f"{label}: dependency_tier downgrade forbidden ({cid}={tier} depends on {dep}={dep_tier})"
                    )
    return errs


def check_append_only(
    repo_root: Path,
    git_base: str,
    *,
    allow_snapshot_update: bool = False,
) -> list[str]:
    errs: list[str] = []
    if (
        not isinstance(git_base, str)
        or not git_base
        or git_base.startswith("-")
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in git_base)
        or ".." in git_base
    ):
        return [f"invalid git_base ref: {git_base!r}"]
    pathspecs = ["kb/entries/"] if allow_snapshot_update else ["kb/entries/", "kb/snapshots/"]
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "diff",
                "--name-status",
                "--end-of-options",
                f"{git_base}...HEAD",
                "--",
                *pathspecs,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return ["git diff --name-status timed out after 30s"]
    if proc.returncode != 0:
        return [f"git diff --name-status failed: {proc.stderr.strip()}"]
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t")
        status = parts[0]
        if not status.startswith("A"):
            errs.append(f"append-only violation in kb/: {line}")
    return errs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate ProofMesh 725 KB shards (offline, zero-execution)")
    parser.add_argument("--kb-root", type=Path, default=REPO_ROOT / "kb")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Git repo root for self-hosted snapshot blob verification and --git-base checks",
    )
    parser.add_argument(
        "--git-base",
        default=None,
        help="Verify append-only kb/entries/ and kb/snapshots/ against this git ref",
    )
    parser.add_argument(
        "--allow-snapshot-update",
        action="store_true",
        help="Allow modifications under kb/snapshots/ during --git-base append-only check",
    )
    args = parser.parse_args(argv)

    errs = validate_kb(args.kb_root, repo_root=args.repo_root)
    if args.git_base is not None:
        git_repo_root = args.repo_root if args.repo_root is not None else REPO_ROOT
        errs.extend(
            check_append_only(
                git_repo_root,
                args.git_base,
                allow_snapshot_update=args.allow_snapshot_update,
            )
        )

    if errs:
        print("KB VALIDATION FAILED:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print("OK kb validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
