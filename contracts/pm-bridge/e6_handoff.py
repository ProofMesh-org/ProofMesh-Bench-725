#!/usr/bin/env python3
"""E6 three-step handoff driver: dry-run -> sandbox -> real (ProofMesh v4).

Chains runner-v1 / pm-parity-lab report output -> 11-key probe_report excerpt
(with optional --candidate attachment per DEC-08 Option A) -> PMBridgeClient
durable pre-send outbox -> optional independent review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import sys
import urllib.parse
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "contracts" / "pm-bridge"))
from client import BridgeError, LOOPBACK_HOSTS, PMBridgeClient, SHA256_RE  # noqa: E402

MAX_REPORT_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_JSON_DEPTH = 128

_JSON_NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")

EXCERPT_KEYS = (
    "candidate_id",
    "config_sha256",
    "control_precondition_match",
    "deduction",
    "missing_inputs",
    "proof_status",
    "report_sha256",
    "rough_control_verdict",
    "samples",
    "source_sha256",
    "split",
)


def _reject_nonstandard_json_constant(const: str) -> Any:
    raise ValueError(f"non-standard JSON constant forbidden: {const}")


def _validate_no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate JSON key forbidden: {k!r}")
        obj[k] = v
    return obj


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def canonicalize_json_preserving_lexemes(
    raw_bytes: bytes,
    *,
    drop_top_level_key: str | None = None,
) -> bytes:
    """Canonicalize UTF-8 JSON preserving exact numeric lexemes verbatim.

    Matches `pm-parity-lab/src/json.rs::to_compact_sorted_string()` bit-for-bit:
    strips whitespace, sorts object keys by Unicode scalar value, rejects
    duplicate keys and non-finite numbers, optionally drops `drop_top_level_key`
    at depth 0, and preserves numeric lexemes (e.g., Rust `0.00001` vs Python `1e-05`).
    """
    text = raw_bytes.decode("utf-8")
    n = len(text)
    pos = 0
    decoder = json.JSONDecoder()

    def skip_ws() -> None:
        nonlocal pos
        while pos < n and text[pos] in " \t\r\n":
            pos += 1

    def parse_string() -> str:
        nonlocal pos
        val, end = decoder.raw_decode(text, pos)
        if not isinstance(val, str):
            raise ValueError(f"expected JSON string at offset {pos}")
        pos = end
        return val

    def parse_value(depth: int) -> str:
        nonlocal pos
        if depth > MAX_JSON_DEPTH:
            raise ValueError(f"JSON nesting exceeds max depth {MAX_JSON_DEPTH}")
        skip_ws()
        if pos >= n:
            raise ValueError("unexpected end of JSON input")
        ch = text[pos]
        if ch == '"':
            return json.dumps(parse_string(), ensure_ascii=False)
        if ch == "{":
            pos += 1
            skip_ws()
            entries: dict[str, str] = {}
            if pos < n and text[pos] == "}":
                pos += 1
                return "{}"
            while True:
                skip_ws()
                if pos >= n or text[pos] != '"':
                    raise ValueError(f"expected object key string at offset {pos}")
                key = parse_string()
                if key in entries:
                    raise ValueError(f"duplicate JSON key forbidden: {key!r}")
                skip_ws()
                if pos >= n or text[pos] != ":":
                    raise ValueError(f"expected ':' after key at offset {pos}")
                pos += 1
                val_str = parse_value(depth + 1)
                if not (depth == 0 and drop_top_level_key is not None and key == drop_top_level_key):
                    entries[key] = val_str
                skip_ws()
                if pos >= n:
                    raise ValueError("unterminated JSON object")
                if text[pos] == ",":
                    pos += 1
                    continue
                if text[pos] == "}":
                    pos += 1
                    break
                raise ValueError(f"expected ',' or '}}' in object at offset {pos}")
            parts = [
                f"{json.dumps(k, ensure_ascii=False)}:{entries[k]}"
                for k in sorted(entries.keys())
            ]
            return "{" + ",".join(parts) + "}"
        if ch == "[":
            pos += 1
            skip_ws()
            if pos < n and text[pos] == "]":
                pos += 1
                return "[]"
            items: list[str] = []
            while True:
                items.append(parse_value(depth + 1))
                skip_ws()
                if pos >= n:
                    raise ValueError("unterminated JSON array")
                if text[pos] == ",":
                    pos += 1
                    continue
                if text[pos] == "]":
                    pos += 1
                    break
                raise ValueError(f"expected ',' or ']' in array at offset {pos}")
            return "[" + ",".join(items) + "]"
        if text.startswith("true", pos):
            pos += 4
            return "true"
        if text.startswith("false", pos):
            pos += 5
            return "false"
        if text.startswith("null", pos):
            pos += 4
            return "null"
        m = _JSON_NUMBER_RE.match(text, pos)
        if m:
            lexeme = m.group(0)
            try:
                num = float(lexeme)
            except (OverflowError, ValueError) as exc:
                raise ValueError(f"non-finite JSON number {lexeme!r}") from exc
            if not math.isfinite(num):
                raise ValueError(f"non-finite JSON number {lexeme!r}")
            pos = m.end()
            return lexeme
        raise ValueError(f"invalid JSON token at offset {pos}")

    canonical = parse_value(0)
    skip_ws()
    if pos != n:
        raise ValueError(f"trailing characters after JSON root at offset {pos}")
    return canonical.encode("utf-8")


def _normalize_crlf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def compute_report_sha256_from_bytes(raw_report_bytes: bytes) -> str:
    canonical = canonicalize_json_preserving_lexemes(
        raw_report_bytes,
        drop_top_level_key="report_sha256",
    )
    return hashlib.sha256(canonical).hexdigest()


def build_probe_report_excerpt(
    full_report: dict[str, Any],
    *,
    raw_report_bytes: bytes | None = None,
    candidate_bytes: bytes | None = None,
) -> tuple[str, str]:
    """Validate report digests/invariants and extract the pinned 11-key excerpt
    (plus optional verified `candidate` object per DEC-08 Option A).
    """
    if not isinstance(full_report, dict):
        raise ValueError("full_report must be a JSON object")

    for digest_key in ("config_sha256", "report_sha256", "source_sha256"):
        digest_val = full_report.get(digest_key)
        if not isinstance(digest_val, str) or not SHA256_RE.match(digest_val):
            raise ValueError(f"{digest_key} must be 64 lowercase hex chars: {digest_val!r}")

    if full_report["config_sha256"] == full_report["report_sha256"]:
        raise ValueError("config_sha256 and report_sha256 must be distinct digests")

    if full_report.get("proof_status") != "numerical":
        raise ValueError(
            f"probe_report proof_status must be 'numerical', got {full_report.get('proof_status')!r}"
        )

    if "samples" not in full_report and isinstance(full_report.get("rows"), list):
        samples = [row["N"] for row in full_report["rows"]]
    else:
        samples = full_report.get("samples")
    if not isinstance(samples, list) or not samples or not all(_is_strict_int(s) for s in samples):
        raise ValueError("report samples must be a non-empty list of strict integers")

    # Verify report_sha256 using lexeme-preserving canonicalization over raw bytes
    # when available (preserves Rust Display floats like `0.00001` vs Python `1e-05`).
    source_bytes = (
        raw_report_bytes
        if raw_report_bytes is not None
        else json.dumps(
            full_report,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    )
    computed_report_sha = compute_report_sha256_from_bytes(source_bytes)
    if computed_report_sha != full_report["report_sha256"]:
        raise ValueError(
            f"report_sha256 mismatch: computed {computed_report_sha}, report has {full_report['report_sha256']!r}"
        )

    excerpt: dict[str, Any] = {
        key: (samples if key == "samples" else full_report[key])
        for key in EXCERPT_KEYS
    }

    if candidate_bytes is not None:
        normalized_cand = _normalize_crlf(candidate_bytes)
        cand_sha = hashlib.sha256(normalized_cand).hexdigest()
        if cand_sha != full_report["config_sha256"]:
            raise ValueError(
                f"candidate SHA-256 mismatch: computed {cand_sha}, expected config_sha256 {full_report['config_sha256']!r}"
            )
        cand_obj = json.loads(
            normalized_cand.decode("utf-8"),
            object_pairs_hook=_validate_no_duplicate_keys,
            parse_constant=_reject_nonstandard_json_constant,
        )
        if not isinstance(cand_obj, dict):
            raise ValueError("candidate JSON must be an object")
        excerpt["candidate"] = cand_obj

    text = json.dumps(excerpt, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return text, sha


def _load_bounded_json_file(path: Path, label: str) -> tuple[bytes, dict[str, Any]]:
    if path.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {path}")
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")
    if st.st_size > MAX_REPORT_BYTES:
        raise ValueError(f"{label} size {st.st_size} exceeds {MAX_REPORT_BYTES} bytes limit")
    with path.open("rb") as f:
        raw = f.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError(f"{label} size exceeds {MAX_REPORT_BYTES} bytes limit")
    data = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_validate_no_duplicate_keys,
        parse_constant=_reject_nonstandard_json_constant,
    )
    if not isinstance(data, dict):
        raise ValueError(f"{label} JSON must be an object")
    return raw, data


def _load_report_bounded(report_path: Path) -> tuple[bytes, dict[str, Any]]:
    return _load_bounded_json_file(report_path, "report_path")


def _validate_outbox_dir(outbox_dir: Path | None, *, required: bool) -> None:
    if outbox_dir is None:
        if required:
            raise ValueError("stage='sandbox'/'real' requires a non-symlink --outbox-dir")
        return
    if outbox_dir.is_symlink():
        raise ValueError(f"outbox_dir must not be a symlink: {outbox_dir}")


def _validate_real_stage_url(base_url: str, *, allow_loopback_http: bool = False) -> None:
    parsed = urllib.parse.urlsplit(base_url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid PM_BASE_URL port: {exc}") from exc
    if scheme == "https":
        if not host or port == 0:
            raise ValueError("stage='real' requires a valid https:// PM_BASE_URL")
        return
    if allow_loopback_http and scheme == "http" and host in LOOPBACK_HOSTS and port not in (None, 0):
        return
    raise ValueError(
        "stage='real' requires https:// PM_BASE_URL (cleartext http:// forbidden without explicit allow_loopback_http)"
    )


def run_handoff(
    *,
    stage: str,
    report_path: Path,
    project_id: str,
    work_id: str,
    request_id: str,
    work_version: int = 1,
    lease_epoch: int = 1,
    base_url: str = "http://127.0.0.1:0",
    token: str | None = None,
    outbox_dir: Path | None = None,
    candidate_path: Path | None = None,
    confirm_real: bool = False,
    allow_loopback_http: bool = False,
) -> dict[str, Any]:
    if stage not in ("dry-run", "sandbox", "real"):
        raise ValueError(f"invalid stage: {stage!r}")
    _validate_outbox_dir(outbox_dir, required=(stage in ("sandbox", "real")))
    if stage == "real":
        if not confirm_real or not token or base_url.startswith("http://127.0.0.1:0"):
            raise ValueError("stage='real' requires --confirm-real, PM_BRIDGE_TOKEN, and real PM_BASE_URL")
        _validate_real_stage_url(base_url, allow_loopback_http=allow_loopback_http)

    raw_report_bytes, full_report = _load_report_bounded(report_path)
    candidate_bytes: bytes | None = None
    if candidate_path is not None:
        candidate_bytes, _ = _load_bounded_json_file(candidate_path, "candidate_path")

    excerpt_text, excerpt_sha = build_probe_report_excerpt(
        full_report,
        raw_report_bytes=raw_report_bytes,
        candidate_bytes=candidate_bytes,
    )
    cfg_sha = full_report["config_sha256"]

    client = PMBridgeClient(
        base_url=base_url,
        token=token,
        outbox_dir=outbox_dir,
        dry_run=(stage == "dry-run"),
    )
    record = client.prepare_delivery(
        project_id=project_id,
        work_id=work_id,
        work_version=work_version,
        lease_epoch=lease_epoch,
        request_id=request_id,
        kind="probe_report",
        config_sha256=cfg_sha,
        evidence_level="numerical",
        content_text=excerpt_text,
    )
    resp = client.submit_delivery(record)
    excerpt_keys = list(EXCERPT_KEYS)
    if candidate_bytes is not None:
        excerpt_keys.append("candidate")
    return {
        "schema_version": 1,
        "stage": stage,
        "excerpt_keys": excerpt_keys,
        "content_sha256": excerpt_sha,
        "config_sha256": cfg_sha,
        "request_id": request_id,
        "outbox_state": "prepared" if stage == "dry-run" else "submitted",
        "response": resp,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E6 three-step PM v4 handoff driver")
    parser.add_argument("--stage", choices=("dry-run", "sandbox", "real"), default="dry-run")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument(
        "--candidate",
        type=Path,
        default=None,
        help="Optional candidate JSON verified against report config_sha256 (DEC-08 Option A)",
    )
    parser.add_argument("--project-id", default="demo")
    parser.add_argument("--work-id", default="work-parity-725-smoke")
    parser.add_argument("--request-id", default="req-e6-smoke-1")
    parser.add_argument("--work-version", type=int, default=1)
    parser.add_argument("--lease-epoch", type=int, default=1)
    parser.add_argument("--base-url", default=os.environ.get("PM_BASE_URL", "http://127.0.0.1:0"))
    parser.add_argument("--outbox-dir", type=Path, default=None)
    parser.add_argument("--confirm-real", action="store_true")
    parser.add_argument("--allow-loopback-http", action="store_true")
    args = parser.parse_args(argv)

    token = os.environ.get("PM_BRIDGE_TOKEN")
    try:
        result = run_handoff(
            stage=args.stage,
            report_path=args.report,
            project_id=args.project_id,
            work_id=args.work_id,
            request_id=args.request_id,
            work_version=args.work_version,
            lease_epoch=args.lease_epoch,
            base_url=args.base_url,
            token=token,
            outbox_dir=args.outbox_dir,
            candidate_path=args.candidate,
            confirm_real=args.confirm_real,
            allow_loopback_http=args.allow_loopback_http,
        )
    except (BridgeError, ValueError, KeyError, OSError) as exc:
        print(f"e6_handoff error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
