#!/usr/bin/env python3
"""Compatibility thin CLI/API wrapper delegating Math Engine v2/v3/v4 jobs to `adapter.py`.

Consolidated into canonical `contracts/runner-v1/adapter.py` (12-field `runner-v1`
protocol, strict `env_clear()` allowlist, offline `network == "none"` enforcement).
Retained as a thin shim for existing callers (`repro_receipt*.py`, CLI scripts).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import importlib.util
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_adapter() -> Any:
    path = Path(__file__).resolve().parent / "adapter.py"
    spec = importlib.util.spec_from_file_location("_runner_v1_adapter", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load canonical adapter from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_ADAPTER = _load_adapter()

MATH_V2_RUNNER_KINDS = _ADAPTER.MATH_V2_RUNNER_KINDS
IDENTIFIER_RE = _ADAPTER.IDENTIFIER_RE
SHA256_RE = _ADAPTER.SHA256_RE
ALLOWED_JOB_KEYS = _ADAPTER.ALLOWED_JOB_KEYS
REQUIRED_JOB_KEYS = _ADAPTER.REQUIRED_JOB_KEYS
COMPUTE_TIER_MAX_N = _ADAPTER.COMPUTE_TIER_MAX_N

canonical_json_bytes = _ADAPTER.canonical_json_bytes
sha256_bytes = _ADAPTER.sha256_bytes
compute_config_sha256 = _ADAPTER.compute_config_sha256
compute_result_sha256 = _ADAPTER.compute_result_sha256
is_valid_protocol_identifier = _ADAPTER.is_valid_protocol_identifier
validate_result = _ADAPTER.validate_result
build_cli_args = _ADAPTER.build_math_v2_cli_args
_extract_engine_metrics = _ADAPTER.extract_math_v2_metrics


def build_clean_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Delegate directly to canonical `adapter.build_clean_env` allowlist."""
    return _ADAPTER.build_clean_env(base_env)


def validate_job(job: Any) -> list[str]:
    errs = _ADAPTER.validate_job(job)
    if isinstance(job, dict) and job.get("runner_kind") not in MATH_V2_RUNNER_KINDS:
        errs.append(
            f"runner_kind must be one of {sorted(MATH_V2_RUNNER_KINDS)}, got {job.get('runner_kind')!r}"
        )
    return errs


def resolve_binary(explicit: Path | None) -> Path | None:
    found = _ADAPTER.find_math_core_binary(explicit)
    return Path(found[0]) if found else None


def run_job(
    job: dict[str, Any],
    *,
    binary: Path | None = None,
    dry_run: bool = False,
    artifacts_dir: Path | None = None,
) -> dict[str, Any]:
    """Run a Math Engine v2/v3/v4 job through canonical `adapter.execute_math_v2_job`."""
    return _ADAPTER.execute_math_v2_job(
        job,
        artifacts_dir=artifacts_dir,
        dry_run=dry_run,
        math_core_bin=binary,
        repo_root=REPO_ROOT,
    )


def verify_receipt(
    job: dict[str, Any],
    recorded_result: dict[str, Any],
    *,
    binary: Path | None = None,
) -> tuple[bool, list[str]]:
    """Independently re-run `job` and verify bit-identical hashes and verdicts."""
    return _ADAPTER.verify_math_v2_receipt(job, recorded_result, binary=binary)


def _load_json_strict(path: Path) -> dict[str, Any]:
    _, data = _ADAPTER.load_strict_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"JSON root must be an object: {path}")
    return data


def _write_json_lf(path: Path, data: dict[str, Any]) -> None:
    _ADAPTER.atomic_write_json(path, data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Math Engine v2/v3/v4 runner-v1 dispatcher (delegates to adapter.py)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate")
    p_val.add_argument("job", type=Path)

    p_run = sub.add_parser("run")
    p_run.add_argument("job", type=Path)
    p_run.add_argument("--out", type=Path, required=True)
    p_run.add_argument("--artifacts-dir", type=Path, default=None)
    p_run.add_argument("--binary", type=Path, default=None)
    p_run.add_argument("--dry-run", action="store_true")

    p_ver = sub.add_parser("verify-receipt")
    p_ver.add_argument("job", type=Path)
    p_ver.add_argument("result", type=Path)
    p_ver.add_argument("--binary", type=Path, default=None)

    args = parser.parse_args(argv)
    if args.cmd == "validate":
        try:
            job = _load_json_strict(args.job)
        except Exception as exc:
            print(f"INVALID: {exc}", file=sys.stderr)
            return 2
        errs = validate_job(job)
        if errs:
            for e in errs:
                print(f"INVALID: {e}", file=sys.stderr)
            return 2
        print("OK job valid")
        return 0
    if args.cmd == "run":
        try:
            job = _load_json_strict(args.job)
        except Exception as exc:
            res = _ADAPTER.build_result(
                job=None,
                raw_input_sha="0" * 64,
                verdict="infra_fault",
                failure_class="invalid_input",
                trusted_execution=False,
                duration_ms=0,
                diagnostics=f"failed to parse job JSON: {exc}",
            )
            _write_json_lf(args.out, res)
            return 2
        res = run_job(
            job,
            binary=args.binary,
            dry_run=args.dry_run,
            artifacts_dir=args.artifacts_dir,
        )
        _write_json_lf(args.out, res)
        print(f"OK wrote {args.out} verdict={res['verdict']} result_sha256={res['result_sha256']}")
        return _ADAPTER.result_exit_code(res)
    if args.cmd == "verify-receipt":
        job = _load_json_strict(args.job)
        rec = _load_json_strict(args.result)
        ok, errs = verify_receipt(job, rec, binary=args.binary)
        if not ok:
            for e in errs:
                print(f"VERIFY FAILED: {e}", file=sys.stderr)
            return 1
        print(f"OK receipt verified bit-identically result_sha256={rec['result_sha256']}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
