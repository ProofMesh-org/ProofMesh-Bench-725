#!/usr/bin/env python3
"""Zero-dependency Lab Runner Contract v1 canonical adapter for ProofMesh-Bench-725.

Bridges runner-v1 job.json to `pm-parity-lab`, `pm-math-core` (including all
Math Engine v2/v3/v4 runner kinds and `verify_farkas`), `research/swarm`, and
`research/front2`, emitting canonical, atomically written 12-field result.json
aligned with ProofMesh LAB_RUNNER_CONTRACT.md.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]

IDENTIFIER_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
RUNNER_KIND_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{1,63}\Z")
SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
ARTIFACT_NAME_RE = re.compile(
    r"\A[A-Za-z0-9](?:[A-Za-z0-9_-]|\.[A-Za-z0-9_-])*(?:/[A-Za-z0-9](?:[A-Za-z0-9_-]|\.[A-Za-z0-9_-])*)*\Z"
)
MEDIA_TYPE_RE = re.compile(
    r"\A[a-z0-9][a-z0-9!#$&^_.+-]{0,62}/[a-z0-9][a-z0-9!#$&^_.+-]{0,62}\Z"
)

ALLOWED_JOB_KEYS = {
    "schema_version",
    "job_id",
    "runner_kind",
    "params",
    "timeout_secs",
    "resource_limits",
    "project_id",
    "work_id",
    "work_version",
    "bench_id",
    "manifest_version",
    "request_id",
    "capability",
    "environment_id",
    "source_delivery_id",
    "source_version",
    "input_content_sha256",
}

REQUIRED_JOB_KEYS = {
    "schema_version",
    "job_id",
    "runner_kind",
    "params",
    "timeout_secs",
    "resource_limits",
}

ALLOWED_LIMIT_KEYS = {"max_memory_mb", "max_cpus", "max_output_bytes", "network"}
REQUIRED_LIMIT_KEYS = {"max_memory_mb", "max_cpus", "max_output_bytes"}

ALLOWED_RESULT_KEYS = {
    "schema_version",
    "job_id",
    "runner_kind",
    "ok",
    "verdict",
    "failure_class",
    "trusted_execution",
    "config_sha256",
    "result_sha256",
    "metrics",
    "artifacts",
    "diagnostics",
    "summary",
    "project_id",
    "work_id",
    "work_version",
    "bench_id",
    "manifest_version",
    "request_id",
    "capability",
    "environment_id",
    "source_delivery_id",
    "source_version",
}

OPTIONAL_ECHO_KEYS = (
    "project_id",
    "work_id",
    "work_version",
    "bench_id",
    "manifest_version",
    "request_id",
    "capability",
    "environment_id",
    "source_delivery_id",
    "source_version",
)

ALLOWED_TRACKS = {"R", "B", "F"}
COMPUTE_TIER_MAX_N = {
    "lite": 1_000_000,
    "standard": 10_000_000,
    "heavy": 100_000_000,
}

MATH_V2_RUNNER_KINDS = frozenset({
    "math_v2_sieve_deficit",
    "math_v2_identity_synth",
    "math_v2_expander_dispersion",
    "math_v2_inequality_audit",
    "math_v3_operator_discovery",
    "math_v3_large_sieve",
    "math_v4_exceptional_set",
    "math_v4_harman_optimize",
})

MATH_CORE_MODES = (
    "vaughan_check",
    "parity_spectrum",
    "minor_arc_energy",
    "verify_farkas",
    "harman_eval",
    "cegis_eval",
    "dual_rep_eval",
    "tensor_sandbox",
)

MAX_DIAGNOSTICS_LEN = 16_384
MAX_MAJOR_ARC_Q = 10_000
MAX_SPEC_BYTES = 256 * 1024

SAFE_SUBPROCESS_ENV_KEYS = frozenset({
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "COMSPEC",
})


def build_clean_env(
    base_env: Mapping[str, str] | None = None,
    *,
    python_child: bool = False,
) -> dict[str, str]:
    """Return a strict env_clear()-style allowlist subprocess environment."""
    src = os.environ if base_env is None else base_env
    clean = {k: v for k, v in src.items() if k in SAFE_SUBPROCESS_ENV_KEYS}
    if python_child:
        clean["PYTHONNOUSERSITE"] = "1"
        clean["PYTHONDONTWRITEBYTECODE"] = "1"
    return clean


def is_valid_protocol_identifier(value: Any) -> bool:
    """Canonical protocol identifier rule (C-038): 1..=128 ASCII, alnum start, no '..'."""
    return isinstance(value, str) and bool(IDENTIFIER_RE.match(value)) and ".." not in value


def read_bounded_report(report_path: Path, max_out: int) -> tuple[bytes | None, str | None]:
    """Check symlink & stat().st_size <= max_out BEFORE reading report bytes into RAM."""
    if report_path.is_symlink():
        return None, f"report output must not be a symlink: {report_path.name}"
    st = report_path.lstat()
    if not stat.S_ISREG(st.st_mode):
        return None, f"report output must be a regular file: {report_path.name}"
    if st.st_size > max_out:
        return None, f"report bytes {st.st_size} exceeds max_output_bytes={max_out}"
    with report_path.open("rb") as f:
        raw = f.read(max_out + 1)
    if len(raw) > max_out:
        return None, f"report bytes {len(raw)} exceeds max_output_bytes={max_out}"
    normalized = raw.replace(b"\r\n", b"\n")
    if len(normalized) > max_out:
        return None, f"report bytes {len(normalized)} exceeds max_output_bytes={max_out}"
    return normalized, None


def _load_front2_dispatch() -> Any:
    path = Path(__file__).resolve().parent / "front2_dispatch.py"
    spec = importlib.util.spec_from_file_location("_front2_dispatch", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load front2_dispatch from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_FRONT2_DISPATCH = _load_front2_dispatch()
FRONT2_RUNNER_KINDS = _FRONT2_DISPATCH.FRONT2_RUNNER_KINDS


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize JSON canonically (matches ProofMesh LAB_RUNNER_CONTRACT §5)."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_config_sha256(job: dict[str, Any]) -> str:
    payload = {
        "params": job["params"],
        "runner_kind": job["runner_kind"],
        "schema_version": job["schema_version"],
    }
    return sha256_bytes(canonical_json_bytes(payload))


def compute_result_sha256(result: dict[str, Any]) -> str:
    core = dict(result)
    core.pop("result_sha256", None)
    metrics_copy = dict(core.get("metrics", {}))
    metrics_copy.pop("duration_ms", None)
    core["metrics"] = metrics_copy
    artifacts = core.get("artifacts", [])
    core["artifacts"] = sorted(artifacts, key=lambda a: a["name"])
    return sha256_bytes(canonical_json_bytes(core))


def is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    try:
        return math.isfinite(float(val))
    except (OverflowError, ValueError):
        return False


def is_safe_relative_path(rel: str) -> bool:
    if not rel or "\\" in rel or rel.startswith("/") or ":" in rel:
        return False
    if not ARTIFACT_NAME_RE.match(rel):
        return False
    parts = rel.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def resolve_repo_relative(rel: str, root: Path) -> Path:
    if not is_safe_relative_path(rel):
        raise ValueError(f"Unsafe relative path: {rel!r}")
    base = root.resolve()
    target = (base / rel).resolve()
    if target == base or base not in target.parents:
        raise ValueError(f"Path escapes repository root: {rel!r}")
    candidate_part = base
    for segment in rel.split("/"):
        candidate_part = candidate_part / segment
        if candidate_part.is_symlink():
            raise ValueError(f"Symlink component forbidden: {rel!r}")
    return target


def validate_no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"Duplicate JSON key: {k!r}")
        obj[k] = v
    return obj


def load_strict_json(path: Path) -> tuple[bytes, Any]:
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    data = json.loads(
        text,
        object_pairs_hook=validate_no_duplicate_keys,
        parse_constant=lambda c: (_ for _ in ()).throw(
            ValueError(f"Non-standard JSON constant forbidden: {c}")
        ),
    )
    return raw, data


def _validate_math_v2_params(rk: str, params: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    tier = params.get("compute_tier", "lite")
    if not isinstance(tier, str) or tier not in COMPUTE_TIER_MAX_N:
        errs.append(f"params.compute_tier must be one of {sorted(COMPUTE_TIER_MAX_N)}")
        max_n = COMPUTE_TIER_MAX_N["lite"]
    else:
        max_n = COMPUTE_TIER_MAX_N[tier]

    common_opt = {"track", "tokens_used", "tokens_estimated"}

    if rk == "math_v2_sieve_deficit":
        allowed_p = {"compute_tier", "theta", "type2_lo", "type2_hi"} | common_opt
        bad_p = sorted(set(params.keys()) - allowed_p)
        if bad_p:
            errs.append(f"unknown params for {rk}: {bad_p}")
        theta = params.get("theta")
        lo = params.get("type2_lo")
        hi = params.get("type2_hi")
        if not is_finite_number(theta) or not (0.0 < float(theta) < 1.0):
            errs.append("params.theta must be a finite number in (0, 1)")
        if not is_finite_number(lo) or not is_finite_number(hi):
            errs.append("params.type2_lo and type2_hi must be finite numbers")
        elif not (0.0 <= float(lo) <= float(hi) <= 1.0):
            errs.append("require 0 <= type2_lo <= type2_hi <= 1")

    elif rk == "math_v2_identity_synth":
        allowed_p = {"compute_tier", "n", "z", "k"} | common_opt
        bad_p = sorted(set(params.keys()) - allowed_p)
        if bad_p:
            errs.append(f"unknown params for {rk}: {bad_p}")
        n = params.get("n")
        z = params.get("z")
        k = params.get("k")
        if not is_strict_int(n) or not (20 <= n <= max_n):
            errs.append(f"params.n must be int in 20..={max_n}")
        if not is_strict_int(z) or not (2 <= z <= max_n):
            errs.append(f"params.z must be int in 2..={max_n}")
        if not is_strict_int(k) or k not in (2, 3, 4):
            errs.append("params.k must be int in {2, 3, 4}")
        if (
            is_strict_int(n)
            and is_strict_int(z)
            and is_strict_int(k)
            and k in (2, 3, 4)
            and 2 <= z <= max_n
            and n >= z**k
        ):
            errs.append(f"heath-brown domain violated: require n < z^k ({n} >= {z}^{k})")

    elif rk == "math_v2_expander_dispersion":
        allowed_p = {"compute_tier", "n", "p_min", "p_max", "q_max", "u", "v"} | common_opt
        bad_p = sorted(set(params.keys()) - allowed_p)
        if bad_p:
            errs.append(f"unknown params for {rk}: {bad_p}")
        n = params.get("n")
        p_min = params.get("p_min")
        p_max = params.get("p_max")
        q_max = params.get("q_max")
        u = params.get("u")
        v = params.get("v")
        for label, val in (
            ("n", n),
            ("p_min", p_min),
            ("p_max", p_max),
            ("q_max", q_max),
            ("u", u),
            ("v", v),
        ):
            if not is_strict_int(val):
                errs.append(f"params.{label} must be an int")
        if all(is_strict_int(x) for x in (n, p_min, p_max, q_max, u, v)):
            if not (64 <= n <= max_n):
                errs.append(f"params.n must be in 64..={max_n}")
            if not (2 <= p_min <= p_max < n):
                errs.append("require 2 <= p_min <= p_max < n")
            if not (1 <= q_max <= n // 2):
                errs.append("require 1 <= q_max <= n // 2")
            if u < 1 or v < 1 or u >= n or v >= n:
                errs.append("require 1 <= u, v < n")

    elif rk == "math_v2_inequality_audit":
        allowed_p = {"compute_tier", "n", "q_max"} | common_opt
        bad_p = sorted(set(params.keys()) - allowed_p)
        if bad_p:
            errs.append(f"unknown params for {rk}: {bad_p}")
        n = params.get("n")
        q_max = params.get("q_max")
        if not is_strict_int(n) or not (100 <= n <= max_n):
            errs.append(f"params.n must be int in 100..={max_n}")
        if not is_strict_int(q_max) or q_max < 1:
            errs.append("params.q_max must be int >= 1")
        elif is_strict_int(n) and q_max > n:
            errs.append("params.q_max must be <= params.n")

    elif rk == "math_v3_operator_discovery":
        allowed_p = {"compute_tier", "n", "z", "u", "v"} | common_opt
        bad_p = sorted(set(params.keys()) - allowed_p)
        if bad_p:
            errs.append(f"unknown params for {rk}: {bad_p}")
        n = params.get("n")
        z = params.get("z")
        u = params.get("u")
        v = params.get("v")
        for label, val in (("n", n), ("z", z), ("u", u), ("v", v)):
            if not is_strict_int(val):
                errs.append(f"params.{label} must be an int")
        if all(is_strict_int(x) for x in (n, z, u, v)):
            if not (200 <= n <= max_n):
                errs.append(f"params.n must be in 200..={max_n}")
            if not (2 <= z <= max_n) or u < 1 or v < 1 or u >= n or v >= n:
                errs.append(f"require 2 <= z <= {max_n} and 1 <= u, v < n")
            elif n >= z**3:
                errs.append(f"operator-discovery domain violated: require n < z^3 ({n} >= {z}^3)")

    elif rk == "math_v3_large_sieve":
        allowed_p = {"compute_tier", "n", "q_max", "q_split", "q_char", "rough_z", "u", "v"} | common_opt
        bad_p = sorted(set(params.keys()) - allowed_p)
        if bad_p:
            errs.append(f"unknown params for {rk}: {bad_p}")
        n = params.get("n")
        q_max = params.get("q_max")
        q_split = params.get("q_split")
        q_char = params.get("q_char")
        rough_z = params.get("rough_z")
        u = params.get("u")
        v = params.get("v")
        for label, val in (
            ("n", n),
            ("q_max", q_max),
            ("q_split", q_split),
            ("q_char", q_char),
            ("rough_z", rough_z),
            ("u", u),
            ("v", v),
        ):
            if not is_strict_int(val):
                errs.append(f"params.{label} must be an int")
        if all(is_strict_int(x) for x in (n, q_max, q_split, q_char, rough_z, u, v)):
            if not (50 <= n <= max_n):
                errs.append(f"params.n must be in 50..={max_n}")
            if not (2 <= q_max <= min(256, n)):
                errs.append("params.q_max must be in 2..=min(256, n)")
            if not (1 <= q_split < q_max):
                errs.append("require 1 <= q_split < q_max")
            if not (3 <= q_char <= min(256, n)):
                errs.append("params.q_char must be in 3..=min(256, n)")
            if not (2 <= rough_z <= max_n) or u < 1 or v < 1 or u >= n or v >= n:
                errs.append(f"require 2 <= rough_z <= {max_n} and 1 <= u, v < n")

    elif rk == "math_v4_exceptional_set":
        allowed_p = {"compute_tier", "n", "rough_z", "linnik_k"} | common_opt
        bad_p = sorted(set(params.keys()) - allowed_p)
        if bad_p:
            errs.append(f"unknown params for {rk}: {bad_p}")
        n = params.get("n")
        rough_z = params.get("rough_z")
        linnik_k = params.get("linnik_k")
        for label, val in (("n", n), ("rough_z", rough_z), ("linnik_k", linnik_k)):
            if not is_strict_int(val):
                errs.append(f"params.{label} must be an int")
        if all(is_strict_int(x) for x in (n, rough_z, linnik_k)):
            if not (64 <= n <= min(50_000, max_n)):
                errs.append(f"params.n must be in 64..={min(50_000, max_n)}")
            if not (5 <= rough_z <= min(64, n)):
                errs.append("params.rough_z must be in 5..=min(64, n)")
            if not (2 <= linnik_k <= 16):
                errs.append("params.linnik_k must be in 2..=16")

    elif rk == "math_v4_harman_optimize":
        allowed_p = {"compute_tier", "theta_base", "grid_steps", "bisection_iters", "fixed_width"} | common_opt
        bad_p = sorted(set(params.keys()) - allowed_p)
        if bad_p:
            errs.append(f"unknown params for {rk}: {bad_p}")
        theta = params.get("theta_base")
        gs = params.get("grid_steps")
        bi = params.get("bisection_iters")
        fw = params.get("fixed_width")
        if not is_finite_number(theta) or not (0.35 <= float(theta) <= 0.65):
            errs.append("params.theta_base must be a finite number in [0.35, 0.65]")
        if not is_strict_int(gs) or not (6 <= gs <= 40):
            errs.append("params.grid_steps must be an int in 6..=40")
        if not is_strict_int(bi) or not (8 <= bi <= 40):
            errs.append("params.bisection_iters must be an int in 8..=40")
        if not is_finite_number(fw) or not (0.10 <= float(fw) <= 0.80):
            errs.append("params.fixed_width must be a finite number in [0.10, 0.80]")

    return errs


def validate_job(job: Any) -> list[str]:
    errs: list[str] = []
    if not isinstance(job, dict):
        return ["job must be a JSON object"]

    extra = set(job.keys()) - ALLOWED_JOB_KEYS
    if extra:
        errs.append(f"unexpected job keys: {sorted(extra)}")
    missing = REQUIRED_JOB_KEYS - set(job.keys())
    if missing:
        errs.append(f"missing required job keys: {sorted(missing)}")

    if job.get("schema_version") != 1 or not is_strict_int(job.get("schema_version")):
        errs.append("schema_version must be integer 1")

    job_id = job.get("job_id")
    if not is_valid_protocol_identifier(job_id):
        errs.append("invalid job_id")

    runner_kind = job.get("runner_kind")
    if not isinstance(runner_kind, str) or not RUNNER_KIND_RE.match(runner_kind):
        errs.append("invalid runner_kind")

    timeout = job.get("timeout_secs")
    if not is_strict_int(timeout) or not (1 <= timeout <= 86_400):
        errs.append("timeout_secs must be integer in [1, 86400]")

    limits = job.get("resource_limits")
    if not isinstance(limits, dict):
        errs.append("resource_limits must be an object")
    else:
        if set(limits.keys()) - ALLOWED_LIMIT_KEYS:
            errs.append(
                f"unexpected resource_limits keys: {sorted(set(limits.keys()) - ALLOWED_LIMIT_KEYS)}"
            )
        if REQUIRED_LIMIT_KEYS - set(limits.keys()):
            errs.append(
                f"missing resource_limits keys: {sorted(REQUIRED_LIMIT_KEYS - set(limits.keys()))}"
            )
        mm = limits.get("max_memory_mb")
        if not is_strict_int(mm) or not (16 <= mm <= 1_048_576):
            errs.append("resource_limits.max_memory_mb must be int in [16, 1048576]")
        mc = limits.get("max_cpus")
        if not is_finite_number(mc) or not (0.0 < float(mc) <= 1024.0):
            errs.append("resource_limits.max_cpus must be finite number in (0, 1024]")
        mo = limits.get("max_output_bytes")
        if not is_strict_int(mo) or not (1024 <= mo <= 1_073_741_824):
            errs.append("resource_limits.max_output_bytes must be int in [1024, 1073741824]")
        if "network" in limits:
            net = limits["network"]
            if net == "restricted":
                errs.append(
                    "resource_limits.network='restricted' is rejected for offline Bench-725 runs; use 'none'"
                )
            elif net != "none":
                errs.append("resource_limits.network must be 'none' for offline Bench-725 runs")

    params = job.get("params")
    if not isinstance(params, dict):
        errs.append("params must be an object")
    else:
        if "track" in params and (
            not isinstance(params["track"], str) or params["track"] not in ALLOWED_TRACKS
        ):
            errs.append(f"params.track must be one of {sorted(ALLOWED_TRACKS)}")
        if "tokens_used" in params:
            tu = params["tokens_used"]
            if not is_finite_number(tu) or float(tu) < 0.0:
                errs.append("params.tokens_used must be finite non-negative number")
        if "tokens_estimated" in params:
            te = params["tokens_estimated"]
            if not is_finite_number(te) or float(te) < 0.0:
                errs.append("params.tokens_estimated must be finite non-negative number")

        if runner_kind == "parity_725":
            has_path = "candidate_path" in params
            has_inline = "candidate" in params
            if has_path == has_inline:
                errs.append("params must specify exactly one of 'candidate_path' or 'candidate'")
            if has_path:
                cp = params["candidate_path"]
                if not isinstance(cp, str) or not is_safe_relative_path(cp):
                    errs.append("params.candidate_path must be a safe relative path")
            if has_inline and not isinstance(params["candidate"], dict):
                errs.append("params.candidate must be an object")
            tier = params.get("compute_tier", "lite")
            if not isinstance(tier, str) or tier not in COMPUTE_TIER_MAX_N:
                errs.append(f"params.compute_tier must be one of {sorted(COMPUTE_TIER_MAX_N)}")
            max_n = params.get("max_n")
            if not is_strict_int(max_n) or max_n < 100:
                errs.append("params.max_n must be integer >= 100")
            elif isinstance(tier, str) and tier in COMPUTE_TIER_MAX_N and max_n > COMPUTE_TIER_MAX_N[tier]:
                errs.append(
                    f"params.max_n={max_n} exceeds compute_tier={tier!r} cap ({COMPUTE_TIER_MAX_N[tier]})"
                )
            split = params.get("split", "explore")
            if split not in ("explore", "holdout"):
                errs.append("params.split must be 'explore' or 'holdout'")
        elif runner_kind == "math_core":
            mode = params.get("mode")
            if mode not in MATH_CORE_MODES:
                errs.append(f"params.mode must be one of {list(MATH_CORE_MODES)}")
            tier = params.get("compute_tier", "lite")
            if not isinstance(tier, str) or tier not in COMPUTE_TIER_MAX_N:
                errs.append(f"params.compute_tier must be one of {sorted(COMPUTE_TIER_MAX_N)}")
            n = params.get("n")
            if mode not in ("harman_eval", "verify_farkas"):
                if not is_strict_int(n) or n < 100:
                    errs.append("params.n must be integer >= 100")
                elif isinstance(tier, str) and tier in COMPUTE_TIER_MAX_N and n > COMPUTE_TIER_MAX_N[tier]:
                    errs.append(
                        f"params.n={n} exceeds compute_tier={tier!r} cap ({COMPUTE_TIER_MAX_N[tier]})"
                    )
            if mode == "verify_farkas":
                sp = params.get("spec_path")
                if not isinstance(sp, str) or not is_safe_relative_path(sp):
                    errs.append("params.spec_path must be a safe relative path")
            if mode == "vaughan_check":
                for k in ("u", "v"):
                    if not is_strict_int(params.get(k)) or params[k] < 1:
                        errs.append(f"params.{k} must be integer >= 1")
            if mode == "minor_arc_energy":
                qm = params.get("q_max")
                if not is_strict_int(qm) or not (1 <= qm <= MAX_MAJOR_ARC_Q):
                    errs.append(f"params.q_max must be integer in [1, {MAX_MAJOR_ARC_Q}]")
                if not is_strict_int(params.get("shift_len")) or not (1 <= params["shift_len"] <= 30):
                    errs.append("params.shift_len must be integer in [1, 30]")
            if mode == "harman_eval":
                for k in ("alpha", "beta"):
                    val = params.get(k)
                    if not is_finite_number(val) or not (0.0 < float(val) < 1.0):
                        errs.append(f"params.{k} must be finite number in (0, 1)")
            if mode == "tensor_sandbox":
                dim = params.get("dim", 32)
                if not is_strict_int(dim) or not (8 <= dim <= 128):
                    errs.append("params.dim must be integer in [8, 128]")
            if mode == "dual_rep_eval":
                qm = params.get("q_max", 12)
                if not is_strict_int(qm) or not (1 <= qm <= MAX_MAJOR_ARC_Q):
                    errs.append(f"params.q_max must be integer in [1, {MAX_MAJOR_ARC_Q}]")
        elif runner_kind == "swarm_check":
            for k in ("candidate_path", "witness_path"):
                p = params.get(k)
                if not isinstance(p, str) or not is_safe_relative_path(p):
                    errs.append(f"params.{k} must be a safe relative path")
            if "model_path" in params:
                mp = params["model_path"]
                if not isinstance(mp, str) or not is_safe_relative_path(mp):
                    errs.append("params.model_path must be a safe relative path")
        elif runner_kind in FRONT2_RUNNER_KINDS:
            errs.extend(_FRONT2_DISPATCH.validate_front2_params(runner_kind, params, is_safe_relative_path))
        elif runner_kind in MATH_V2_RUNNER_KINDS:
            errs.extend(_validate_math_v2_params(runner_kind, params))

    for key in (
        "project_id",
        "work_id",
        "bench_id",
        "manifest_version",
        "request_id",
        "capability",
        "environment_id",
        "source_delivery_id",
    ):
        if key in job:
            v = job[key]
            if not is_valid_protocol_identifier(v):
                errs.append(f"invalid {key}")

    for key in ("work_version", "source_version"):
        if key in job:
            v = job[key]
            if not is_strict_int(v) or v < 1:
                errs.append(f"{key} must be integer >= 1")

    if ("source_delivery_id" in job) != ("source_version" in job):
        errs.append("source_delivery_id and source_version must appear together")

    if "input_content_sha256" in job:
        v = job["input_content_sha256"]
        if not isinstance(v, str) or not SHA256_RE.match(v):
            errs.append("invalid input_content_sha256")

    return errs


def validate_result(result: Any, skip_digest: bool = False) -> list[str]:
    errs: list[str] = []
    if not isinstance(result, dict):
        return ["result must be a JSON object"]
    extra = set(result.keys()) - ALLOWED_RESULT_KEYS
    if extra:
        errs.append(f"unexpected result keys: {sorted(extra)}")
    required = {
        "schema_version",
        "job_id",
        "runner_kind",
        "ok",
        "verdict",
        "failure_class",
        "trusted_execution",
        "config_sha256",
        "result_sha256",
        "metrics",
        "artifacts",
        "diagnostics",
    }
    missing = required - set(result.keys())
    if missing:
        errs.append(f"missing required result keys: {sorted(missing)}")

    if result.get("schema_version") != 1 or not is_strict_int(result.get("schema_version")):
        errs.append("schema_version must be integer 1")
    if not is_valid_protocol_identifier(result.get("job_id")):
        errs.append("invalid job_id")
    rk = result.get("runner_kind")
    if not isinstance(rk, str) or not RUNNER_KIND_RE.match(rk):
        errs.append("invalid runner_kind")

    for key in (
        "project_id",
        "work_id",
        "bench_id",
        "manifest_version",
        "request_id",
        "capability",
        "environment_id",
        "source_delivery_id",
    ):
        if key in result and not is_valid_protocol_identifier(result[key]):
            errs.append(f"invalid {key}")
    for key in ("work_version", "source_version"):
        if key in result and (not is_strict_int(result[key]) or result[key] < 1):
            errs.append(f"{key} must be integer >= 1")
    if ("source_delivery_id" in result) != ("source_version" in result):
        errs.append("source_delivery_id and source_version must appear together")

    verdict = result.get("verdict")
    ok = result.get("ok")
    fc = result.get("failure_class")
    trusted = result.get("trusted_execution")
    if verdict == "passed":
        if ok is not True or fc is not None or trusted is not True:
            errs.append("verdict='passed' requires ok=true, failure_class=null, trusted_execution=true")
    elif verdict == "not_run":
        if ok is not False or fc is not None or trusted is not False:
            errs.append("verdict='not_run' requires ok=false, failure_class=null, trusted_execution=false")
    elif verdict == "failed":
        if ok is not False or fc != "proof_rejected" or trusted is not True:
            errs.append("verdict='failed' requires ok=false, failure_class='proof_rejected', trusted_execution=true")
    elif verdict == "infra_fault":
        if ok is not False or fc not in ("resource_limit", "timeout", "environment", "invalid_input"):
            errs.append("verdict='infra_fault' requires ok=false and valid failure_class")
    else:
        errs.append(f"invalid verdict: {verdict!r}")

    for k in ("config_sha256", "result_sha256"):
        v = result.get(k)
        if not isinstance(v, str) or not SHA256_RE.match(v):
            errs.append(f"invalid {k}")

    metrics = result.get("metrics")
    if not isinstance(metrics, dict) or not is_strict_int(metrics.get("duration_ms")) or metrics["duration_ms"] < 0:
        errs.append("metrics must be an object with non-negative integer duration_ms")
    else:
        for mk, mv in metrics.items():
            if not is_finite_number(mv):
                errs.append(f"metrics.{mk} must be a finite number")

    artifacts = result.get("artifacts")
    if not isinstance(artifacts, list) or len(artifacts) > 128:
        errs.append("artifacts must be a list of <= 128 entries")
    else:
        for idx, art in enumerate(artifacts):
            if not isinstance(art, dict) or set(art.keys()) != {"name", "sha256", "bytes", "media_type"}:
                errs.append(f"artifacts[{idx}] has invalid keys")
                continue
            if not isinstance(art["name"], str) or not is_safe_relative_path(art["name"]):
                errs.append(f"artifacts[{idx}].name is unsafe: {art['name']!r}")
            if not isinstance(art["sha256"], str) or not SHA256_RE.match(art["sha256"]):
                errs.append(f"artifacts[{idx}].sha256 is invalid")
            if not is_strict_int(art["bytes"]) or not (0 <= art["bytes"] <= 1_073_741_824):
                errs.append(f"artifacts[{idx}].bytes is invalid")
            if not isinstance(art["media_type"], str) or not MEDIA_TYPE_RE.match(art["media_type"]):
                errs.append(f"artifacts[{idx}].media_type is invalid")

    diag = result.get("diagnostics")
    if not isinstance(diag, str) or len(diag) > MAX_DIAGNOSTICS_LEN:
        errs.append("diagnostics must be a string <= 16384 chars")

    if not skip_digest and not errs:
        expected = compute_result_sha256(result)
        if result["result_sha256"] != expected:
            errs.append(f"result_sha256 mismatch: expected {expected}, got {result['result_sha256']}")
    return errs


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def build_result(
    *,
    job: dict[str, Any] | None,
    raw_input_sha: str,
    verdict: str,
    failure_class: str | None,
    trusted_execution: bool,
    duration_ms: int,
    diagnostics: str,
    artifacts: list[dict[str, Any]] | None = None,
    summary: dict[str, Any] | None = None,
    extra_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config_sha = raw_input_sha
    if job and "schema_version" in job and "params" in job and "runner_kind" in job:
        try:
            config_sha = compute_config_sha256(job)
        except (TypeError, ValueError):
            config_sha = raw_input_sha
    job_id = str(job["job_id"]) if job and is_valid_protocol_identifier(job.get("job_id")) else "invalid-job"
    runner_kind = (
        str(job["runner_kind"])
        if job and isinstance(job.get("runner_kind"), str) and RUNNER_KIND_RE.match(job["runner_kind"])
        else "parity_725"
    )
    metrics: dict[str, Any] = {"duration_ms": max(0, int(duration_ms))}
    if extra_metrics:
        for mk, mv in extra_metrics.items():
            if is_finite_number(mv):
                metrics[mk] = mv
    sorted_artifacts = sorted(artifacts or [], key=lambda a: a["name"])
    result: dict[str, Any] = {
        "schema_version": 1,
        "job_id": job_id,
        "runner_kind": runner_kind,
        "ok": verdict == "passed",
        "verdict": verdict,
        "failure_class": failure_class,
        "trusted_execution": trusted_execution,
        "config_sha256": config_sha,
        "result_sha256": "0" * 64,
        "metrics": metrics,
        "artifacts": sorted_artifacts,
        "diagnostics": diagnostics[:MAX_DIAGNOSTICS_LEN],
    }
    if summary is not None:
        result["summary"] = summary
    if job:
        for key in OPTIONAL_ECHO_KEYS:
            if key in ("source_delivery_id", "source_version"):
                continue
            if key in job:
                if key == "work_version":
                    if is_strict_int(job[key]) and job[key] >= 1:
                        result[key] = job[key]
                elif is_valid_protocol_identifier(job[key]):
                    result[key] = job[key]
        src_del_id = job.get("source_delivery_id")
        src_ver = job.get("source_version")
        if is_valid_protocol_identifier(src_del_id) and is_strict_int(src_ver) and src_ver >= 1:
            result["source_delivery_id"] = src_del_id
            result["source_version"] = src_ver
    result["result_sha256"] = compute_result_sha256(result)
    return result


def result_exit_code(result: dict[str, Any]) -> int:
    verdict = result.get("verdict")
    fc = result.get("failure_class")
    if verdict in ("passed", "not_run"):
        return 0
    if verdict == "failed":
        return 1
    if fc == "invalid_input":
        return 2
    if fc == "timeout":
        return 124
    return 3


def find_lab_binary(explicit: str | None) -> list[str] | None:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return [str(p.resolve())]
        return None
    env_bin = os.environ.get("PM_PARITY_LAB_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return [str(p.resolve())]
        return None
    found = shutil.which("pm-parity-lab")
    if found:
        return [found]
    return None


def extract_extra_metrics(params: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "tokens_used" in params and is_finite_number(params["tokens_used"]):
        out["tokens_used"] = params["tokens_used"]
    return out


def find_math_core_binary(explicit: str | Path | None) -> list[str] | None:
    if explicit is not None:
        p = Path(explicit)
        if p.is_file():
            return [str(p.resolve())]
        return None
    env_bin = os.environ.get("PM_MATH_CORE_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return [str(p.resolve())]
        return None
    target = Path(os.environ.get("CARGO_TARGET_DIR") or REPO_ROOT / "rust" / "target")
    candidate = target / "release" / ("pm-math-core.exe" if os.name == "nt" else "pm-math-core")
    if candidate.is_file():
        return [str(candidate.resolve())]
    found = shutil.which("pm-math-core")
    if found:
        return [found]
    return None


def build_math_v2_cli_args(job: dict[str, Any], out_path: Path) -> list[str]:
    rk = job["runner_kind"]
    p = job["params"]
    timeout = str(job["timeout_secs"])
    if rk == "math_v2_sieve_deficit":
        return [
            "sieve-deficit",
            "--theta",
            str(p["theta"]),
            "--type2-lo",
            str(p["type2_lo"]),
            "--type2-hi",
            str(p["type2_hi"]),
            "--timeout-secs",
            timeout,
            "--out",
            str(out_path),
        ]
    if rk == "math_v2_identity_synth":
        return [
            "identity-synth",
            "--n",
            str(p["n"]),
            "--z",
            str(p["z"]),
            "--k",
            str(p["k"]),
            "--timeout-secs",
            timeout,
            "--out",
            str(out_path),
        ]
    if rk == "math_v2_expander_dispersion":
        return [
            "expander-dispersion",
            "--n",
            str(p["n"]),
            "--p-min",
            str(p["p_min"]),
            "--p-max",
            str(p["p_max"]),
            "--q-max",
            str(p["q_max"]),
            "--u",
            str(p["u"]),
            "--v",
            str(p["v"]),
            "--timeout-secs",
            timeout,
            "--out",
            str(out_path),
        ]
    if rk == "math_v2_inequality_audit":
        return [
            "inequality-audit",
            "--n",
            str(p["n"]),
            "--q-max",
            str(p["q_max"]),
            "--timeout-secs",
            timeout,
            "--out",
            str(out_path),
        ]
    if rk == "math_v3_operator_discovery":
        return [
            "operator-discovery",
            "--n",
            str(p["n"]),
            "--z",
            str(p["z"]),
            "--u",
            str(p["u"]),
            "--v",
            str(p["v"]),
            "--timeout-secs",
            timeout,
            "--out",
            str(out_path),
        ]
    if rk == "math_v3_large_sieve":
        return [
            "large-sieve",
            "--n",
            str(p["n"]),
            "--q-max",
            str(p["q_max"]),
            "--q-split",
            str(p["q_split"]),
            "--q-char",
            str(p["q_char"]),
            "--rough-z",
            str(p["rough_z"]),
            "--u",
            str(p["u"]),
            "--v",
            str(p["v"]),
            "--timeout-secs",
            timeout,
            "--out",
            str(out_path),
        ]
    if rk == "math_v4_exceptional_set":
        return [
            "exceptional-set",
            "--n",
            str(p["n"]),
            "--rough-z",
            str(p["rough_z"]),
            "--linnik-k",
            str(p["linnik_k"]),
            "--timeout-secs",
            timeout,
            "--out",
            str(out_path),
        ]
    if rk == "math_v4_harman_optimize":
        return [
            "harman-optimize",
            "--theta-base",
            str(p["theta_base"]),
            "--grid-steps",
            str(p["grid_steps"]),
            "--bisection-iters",
            str(p["bisection_iters"]),
            "--fixed-width",
            str(p["fixed_width"]),
            "--timeout-secs",
            timeout,
            "--out",
            str(out_path),
        ]
    raise ValueError(f"unsupported runner_kind: {rk}")


def _numeric_only(items: dict[str, Any]) -> dict[str, int | float]:
    return {k: v for k, v in items.items() if is_finite_number(v)}


def extract_math_v2_metrics(
    rk: str,
    payload: dict[str, Any],
) -> tuple[str, str, dict[str, int | float], dict[str, Any]]:
    """Map pm-math-core v2/v3/v4 output into canonical runner-v1 fields.

    Returns `(canonical_verdict, engine_verdict, numeric_metrics, summary_fields)`.
    """
    raw_summary = payload.get("summary")
    summary: dict[str, Any] = dict(raw_summary) if isinstance(raw_summary, dict) else {}
    if rk in {"math_v2_sieve_deficit", "math_v4_harman_optimize"}:
        # Even an older binary must not promote this exploratory proxy.
        if "breaks_parity_wall" in summary:
            summary["proxy_positive"] = summary.pop("breaks_parity_wall")
        summary["v3_eligible"] = False

    summary["evidence_level"] = "numerical"
    summary["content_sha256"] = payload.get("content_sha256")

    if rk == "math_v2_sieve_deficit":
        engine_verdict = "legacy_proxy_only"
        numeric = _numeric_only(
            {
                "chen_lower_constant": (summary.get("chen_1_2") or {}).get("chen_lower_constant"),
                "net_prime_lower_bound": summary.get("net_prime_lower_bound"),
            }
        )
        summary.update(
            {
                "engine_verdict": engine_verdict,
                "certificate_sha256": summary.get("certificate_sha256"),
                "pure_linear_sieve_hits_parity_wall": summary.get("pure_linear_sieve_hits_parity_wall"),
            }
        )
    elif rk == "math_v2_identity_synth":
        hb = summary.get("heath_brown") or {}
        fc = summary.get("farkas_certificate") or {}
        engine_verdict = (
            "certificate_valid"
            if hb.get("identity_domain_valid") and fc.get("valid")
            else "certificate_failed"
        )
        numeric = _numeric_only({"heath_brown_max_abs_err": hb.get("max_abs_err")})
        summary.update(
            {
                "engine_verdict": engine_verdict,
                "report_sha256": summary.get("report_sha256"),
                "farkas_valid": fc.get("valid"),
                "auto_separator": summary.get("auto_separator"),
            }
        )
    elif rk == "math_v2_expander_dispersion":
        exp = summary.get("expander") or {}
        dy = summary.get("dyadic_type2") or {}
        bv = summary.get("bv_dispersion") or {}
        engine_verdict = (
            "diagnostics_verified"
            if is_finite_number(dy.get("conservation_err"))
            and float(dy.get("conservation_err", 1.0)) < 1e-8
            else "conservation_failed"
        )
        numeric = _numeric_only(
            {
                "gap_retention_ratio": exp.get("gap_retention_ratio"),
                "max_ap_diff_lambda_vs_rough_even": bv.get("max_ap_diff_lambda_vs_rough_even"),
                "dyadic_conservation_err": dy.get("conservation_err"),
            }
        )
        summary.update(
            {
                "engine_verdict": engine_verdict,
                "report_sha256": summary.get("report_sha256"),
            }
        )
    elif rk == "math_v2_inequality_audit":
        chains = summary.get("chains") or []
        trap_ok = any(
            isinstance(c, dict)
            and c.get("chain_name") == "circular_parity_reduction_trap"
            and c.get("reachability_status") == "REJECTED_CIRCULAR_PARITY"
            for c in chains
        )
        engine_verdict = "audit_verified" if trap_ok else "audit_failed"
        opt = summary.get("lichtman_dual_opt") or {}
        numeric = _numeric_only(
            {
                "lichtman_optimal_s": opt.get("optimal_weight_s"),
                "lichtman_joint_exponent": opt.get("joint_exponent"),
            }
        )
        summary.update(
            {
                "engine_verdict": engine_verdict,
                "report_sha256": summary.get("report_sha256"),
                "trap_rejected": trap_ok,
            }
        )
    elif rk == "math_v3_operator_discovery":
        ids = summary.get("identities_rediscovered") or []
        all_exact = len(ids) == 2 and all(isinstance(item, dict) and item.get("exact_verified") for item in ids)
        dim_red = bool(summary.get("obstruction_dim_reduced"))
        engine_verdict = (
            "discovery_loop_verified"
            if all_exact and dim_red
            else ("identities_verified_no_admission" if all_exact else "discovery_failed")
        )
        numeric = _numeric_only({"deduplicated_count": summary.get("deduplicated_count")})
        summary.update(
            {
                "engine_verdict": engine_verdict,
                "report_sha256": summary.get("report_sha256"),
                "round1_admitted_operator": summary.get("round1_admitted_operator"),
                "obstruction_dim_reduced": dim_red,
            }
        )
    elif rk == "math_v3_large_sieve":
        add_rows = summary.get("additive_rows") or []
        mul_rows = summary.get("multiplicative_rows") or []
        add_ok = bool(add_rows) and all(isinstance(r, dict) and r.get("bound_holds") for r in add_rows)
        mul_ok = bool(mul_rows) and all(
            isinstance(r, dict)
            and r.get("bound_holds")
            and is_finite_number(r.get("max_parseval_rel_err"))
            and float(r.get("max_parseval_rel_err", 1.0)) < 1e-8
            for r in mul_rows
        )
        engine_verdict = "large_sieve_verified" if add_ok and mul_ok else "large_sieve_failed"
        numeric = _numeric_only(
            {
                "farey_point_count": summary.get("farey_point_count"),
                "odd_prime_moduli_count": summary.get("odd_prime_moduli_count"),
                "lambda_vs_rough_even_char_energy_ratio": summary.get(
                    "lambda_vs_rough_even_char_energy_ratio"
                ),
            }
        )
        summary.update(
            {
                "engine_verdict": engine_verdict,
                "report_sha256": summary.get("report_sha256"),
            }
        )
    elif rk == "math_v4_exceptional_set":
        p_ok = bool(summary.get("parseval_fourth_holds"))
        lin = summary.get("linnik_short_shift") or {}
        l_ok = bool(lin.get("variance_identity_holds"))
        hit_rate = lin.get("nonzero_hit_rate")
        hit_ok = is_finite_number(hit_rate) and float(hit_rate) > 0.01
        th_rows = summary.get("thresholds") or []
        c_ok = len(th_rows) == 3 and all(
            isinstance(r, dict)
            and r.get("chebyshev_bound_holds")
            and r.get("rough_chebyshev_bound_holds")
            for r in th_rows
        )
        engine_verdict = (
            "exceptional_set_verified"
            if p_ok and l_ok and hit_ok and c_ok
            else "exceptional_set_failed"
        )
        numeric = _numeric_only(
            {
                "fourth_moment_rel_err": summary.get("fourth_moment_rel_err"),
                "mean_rel_error_lambda": summary.get("mean_rel_error_lambda"),
                "rough_to_lambda_l2_ratio": summary.get("rough_to_lambda_l2_ratio"),
                "linnik_nonzero_hit_rate": hit_rate,
                "linnik_effective_power_count": lin.get("effective_power_count"),
            }
        )
        summary.update(
            {
                "engine_verdict": engine_verdict,
                "report_sha256": summary.get("report_sha256"),
                "linnik_variance_identity_holds": l_ok,
            }
        )
    elif rk == "math_v4_harman_optimize":
        mono = bool(summary.get("frontier_monotone_nonincreasing"))
        asym = summary.get("asymmetric_window") or {}
        best = summary.get("chen_best")
        if best is None:
            engine_verdict = "harman_opt_infeasible_domain" if mono else "harman_opt_failed"
            chen_const = None
            tier = None
        else:
            c_val = best.get("chen_lower_constant")
            v_val = best.get("v")
            valid_best = (
                is_finite_number(c_val)
                and is_finite_number(v_val)
                and float(v_val) <= 3.0 + 1e-12
            )
            engine_verdict = "harman_opt_proxy_only" if mono and valid_best else "harman_opt_failed"
            chen_const = c_val
            tier = best.get("reachability_tier")
        numeric = _numeric_only(
            {
                "chen_best_constant": chen_const,
                "chen_gain_over_1973": summary.get("chen_gain_over_1973"),
                "asymmetric_gain_over_symmetric": asym.get("gain_over_symmetric"),
            }
        )
        summary.update(
            {
                "engine_verdict": engine_verdict,
                "report_sha256": summary.get("report_sha256"),
                "chen_1973_feasible": summary.get("chen_1973_feasible"),
                "reachability_tier": tier,
                "frontier_monotone_nonincreasing": mono,
                "saturates_proxy_ceiling": asym.get("saturates_proxy_ceiling"),
            }
        )
    else:
        raise ValueError(f"unsupported runner_kind: {rk}")

    canonical_verdict = "failed" if engine_verdict.endswith("_failed") else "passed"
    return canonical_verdict, engine_verdict, numeric, summary


def execute_math_v2_job(
    job: dict[str, Any],
    *,
    raw_sha: str | None = None,
    artifacts_dir: Path | None = None,
    dry_run: bool = False,
    math_core_bin: str | Path | None = None,
    repo_root: Path = REPO_ROOT,
    start: float | None = None,
) -> dict[str, Any]:
    """Execute a `MATH_V2_RUNNER_KINDS` job and return a schema-valid 12-field result dict."""
    t0 = time.monotonic() if start is None else start
    if raw_sha is not None:
        fallback_sha = raw_sha
    else:
        try:
            fallback_sha = sha256_bytes(
                json.dumps(job, sort_keys=True, default=str, allow_nan=True).encode("utf-8")
            )
        except (TypeError, ValueError):
            fallback_sha = sha256_bytes(repr(job).encode("utf-8", errors="replace"))
    errs = validate_job(job)
    if errs or not isinstance(job, dict) or job.get("runner_kind") not in MATH_V2_RUNNER_KINDS:
        if not errs:
            errs = [f"unsupported runner_kind: {job.get('runner_kind')!r}"]
        elapsed = int((time.monotonic() - t0) * 1000)
        return build_result(
            job=job if isinstance(job, dict) else None,
            raw_input_sha=fallback_sha,
            verdict="infra_fault",
            failure_class="invalid_input",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics="invalid job: " + "; ".join(errs),
        )

    rk = job["runner_kind"]
    params = job["params"]
    extra_metrics = extract_extra_metrics(params)

    if dry_run:
        elapsed = int((time.monotonic() - t0) * 1000)
        summary: dict[str, Any] = {
            "evidence_level": "numerical",
            "engine_verdict": "dry_run_unexecuted",
            "compute_tier": params.get("compute_tier", "lite"),
            "note": "dry-run validation only; never marks passed",
        }
        if "tokens_estimated" in params:
            summary["tokens_estimated"] = params["tokens_estimated"]
        return build_result(
            job=job,
            raw_input_sha=fallback_sha,
            verdict="not_run",
            failure_class=None,
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics=f"dry-run validated {rk} job contract without executing pm-math-core",
            artifacts=[],
            summary=summary,
            extra_metrics=extra_metrics,
        )

    cmd_prefix = find_math_core_binary(math_core_bin)
    if cmd_prefix is None:
        elapsed = int((time.monotonic() - t0) * 1000)
        return build_result(
            job=job,
            raw_input_sha=fallback_sha,
            verdict="infra_fault",
            failure_class="environment",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics="pm-math-core binary not found; pass --math-core-bin or set PM_MATH_CORE_BIN",
        )

    clean_env = build_clean_env()
    with tempfile.TemporaryDirectory(prefix="pm_math_v2_") as tmp_dir:
        out_json = Path(tmp_dir) / "engine_out.json"
        cmd = [*cmd_prefix, *build_math_v2_cli_args(job, out_json)]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=int(job["timeout_secs"]) + 5,
                check=False,
            )
        except subprocess.TimeoutExpired:
            elapsed = int((time.monotonic() - t0) * 1000)
            return build_result(
                job=job,
                raw_input_sha=fallback_sha,
                verdict="infra_fault",
                failure_class="timeout",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=f"pm-math-core subprocess exceeded timeout_secs={job['timeout_secs']}",
            )

        elapsed = int((time.monotonic() - t0) * 1000)
        if proc.returncode != 0 or not out_json.is_file():
            err_tail = (proc.stderr or proc.stdout or "").strip()[-2000:]
            return build_result(
                job=job,
                raw_input_sha=fallback_sha,
                verdict="infra_fault",
                failure_class="environment",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=f"pm-math-core exited with {proc.returncode}: {err_tail}",
                extra_metrics={"returncode": proc.returncode},
            )

        max_out = int(job["resource_limits"]["max_output_bytes"])
        report_bytes, read_err = read_bounded_report(out_json, max_out)
        if report_bytes is None:
            return build_result(
                job=job,
                raw_input_sha=fallback_sha,
                verdict="infra_fault",
                failure_class="resource_limit",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=read_err or f"engine output exceeds max_output_bytes={max_out}",
            )

        try:
            payload = json.loads(
                report_bytes.decode("utf-8"),
                object_pairs_hook=validate_no_duplicate_keys,
                parse_constant=lambda c: (_ for _ in ()).throw(
                    ValueError(f"Non-standard JSON constant forbidden: {c}")
                ),
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return build_result(
                job=job,
                raw_input_sha=fallback_sha,
                verdict="infra_fault",
                failure_class="environment",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=f"pm-math-core emitted invalid JSON: {exc}",
            )

        if not isinstance(payload, dict):
            return build_result(
                job=job,
                raw_input_sha=fallback_sha,
                verdict="infra_fault",
                failure_class="environment",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics="pm-math-core output root must be a JSON object",
            )

        artifacts: list[dict[str, Any]] = []
        if artifacts_dir is not None:
            art_name = "math-core-report.json"
            atomic_write_bytes(artifacts_dir / art_name, report_bytes)
            artifacts.append(
                {
                    "name": art_name,
                    "sha256": sha256_bytes(report_bytes),
                    "bytes": len(report_bytes),
                    "media_type": "application/json",
                }
            )

        canonical_verdict, engine_verdict, numeric_metrics, summary_fields = (
            extract_math_v2_metrics(rk, payload)
        )
        merged_metrics: dict[str, Any] = {**numeric_metrics, **extra_metrics}
        if "tokens_estimated" in params:
            summary_fields["tokens_estimated"] = params["tokens_estimated"]

        is_failed = canonical_verdict == "failed"
        return build_result(
            job=job,
            raw_input_sha=fallback_sha,
            verdict=canonical_verdict,
            failure_class="proof_rejected" if is_failed else None,
            trusted_execution=True,
            duration_ms=elapsed,
            diagnostics=(
                f"pm-math-core {rk} completed with engine_verdict={engine_verdict} "
                "(execution-only; does not set PM verification_status=verified)"
            ),
            artifacts=artifacts,
            summary=summary_fields,
            extra_metrics=merged_metrics,
        )


def verify_math_v2_receipt(
    job: dict[str, Any],
    recorded_result: dict[str, Any],
    *,
    binary: Path | None = None,
) -> tuple[bool, list[str]]:
    """Independently re-run `job` and verify bit-identical hashes and verdicts."""
    errs: list[str] = []
    fresh = execute_math_v2_job(job, math_core_bin=binary, dry_run=False)
    if not fresh.get("ok"):
        return False, [f"fresh rerun failed: {fresh.get('verdict')} ({fresh.get('failure_class')})"]
    for key in ("config_sha256", "result_sha256", "verdict"):
        if fresh.get(key) != recorded_result.get(key):
            errs.append(
                f"{key} mismatch: recorded={recorded_result.get(key)!r} vs fresh={fresh.get(key)!r}"
            )
    rec_summary = recorded_result.get("summary")
    fr_summary = fresh.get("summary") or {}
    if not isinstance(rec_summary, dict):
        errs.append("recorded_result.summary must be an object")
        return False, errs
    for skey in ("engine_verdict", "content_sha256"):
        if rec_summary.get(skey) != fr_summary.get(skey):
            errs.append(
                f"summary.{skey} mismatch: recorded={rec_summary.get(skey)!r} vs fresh={fr_summary.get(skey)!r}"
            )
    return len(errs) == 0, errs


def run_math_core_job(
    job: dict[str, Any],
    raw_sha: str,
    out_path: Path,
    artifacts_dir: Path | None,
    dry_run: bool,
    math_core_bin: str | None,
    repo_root: Path,
    start: float,
) -> int:
    params = job["params"]
    mode = params["mode"]
    n = params.get("n")
    compute_tier = params.get("compute_tier", "lite")
    track = params.get("track", "B")
    extra_metrics = extract_extra_metrics(params)

    cli_args: list[str]
    repro_cli_args: list[str]
    if mode == "vaughan_check":
        cli_args = ["vaughan-check", "--n", str(n), "--u", str(params["u"]), "--v", str(params["v"])]
        repro_cli_args = list(cli_args)
    elif mode == "parity_spectrum":
        cli_args = [
            "parity-spectrum",
            "--n",
            str(n),
            "--rough-z",
            str(params.get("rough_z", 10)),
            "--small-cutoff",
            str(params.get("small_cutoff", 7)),
        ]
        repro_cli_args = list(cli_args)
    elif mode == "verify_farkas":
        spec_rel = params["spec_path"]
        try:
            spec_path = resolve_repo_relative(spec_rel, repo_root)
            if not spec_path.is_file():
                raise ValueError(f"spec_path not found: {spec_rel}")
            st = spec_path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SPEC_BYTES:
                raise ValueError(f"spec_path must be regular file <= {MAX_SPEC_BYTES} bytes: {spec_rel}")
        except ValueError as exc:
            elapsed = int((time.monotonic() - start) * 1000)
            res = build_result(
                job=job,
                raw_input_sha=raw_sha,
                verdict="infra_fault",
                failure_class="invalid_input",
                trusted_execution=False,
                duration_ms=elapsed,
                diagnostics=str(exc),
            )
            atomic_write_json(out_path, res)
            return 2
        cli_args = ["verify-farkas", "--spec", str(spec_path)]
        repro_cli_args = ["verify-farkas", "--spec", spec_rel]
    elif mode == "harman_eval":
        cli_args = [
            "harman-eval",
            "--alpha",
            str(params["alpha"]),
            "--beta",
            str(params["beta"]),
            "--grid",
            str(params.get("grid", 256)),
        ]
        repro_cli_args = list(cli_args)
    elif mode == "cegis_eval":
        cli_args = [
            "cegis-eval",
            "--n",
            str(n),
            "--rough-z",
            str(params.get("rough_z", 10)),
            "--u",
            str(params.get("u", 20)),
            "--v",
            str(params.get("v", 25)),
        ]
        repro_cli_args = list(cli_args)
    elif mode == "dual_rep_eval":
        cli_args = [
            "dual-rep-eval",
            "--n",
            str(n),
            "--u",
            str(params.get("u", 15)),
            "--v",
            str(params.get("v", 20)),
            "--q-max",
            str(params.get("q_max", 12)),
            "--rough-z",
            str(params.get("rough_z", 10)),
        ]
        repro_cli_args = list(cli_args)
    elif mode == "tensor_sandbox":
        cli_args = [
            "tensor-sandbox",
            "--n",
            str(n),
            "--dim",
            str(params.get("dim", 32)),
            "--rough-z",
            str(params.get("rough_z", 10)),
        ]
        repro_cli_args = list(cli_args)
    else:
        cli_args = [
            "minor-arc-energy",
            "--n",
            str(n),
            "--q-max",
            str(params["q_max"]),
            "--shift-len",
            str(params["shift_len"]),
        ]
        if "rough_z" in params:
            cli_args.extend(["--rough-z", str(params["rough_z"])])
        repro_cli_args = list(cli_args)
    cli_args.extend(["--timeout-secs", str(job["timeout_secs"])])
    repro_cli_args.extend(["--timeout-secs", str(job["timeout_secs"])])
    repro_cmd = "pm-math-core " + " ".join(repro_cli_args)

    if dry_run:
        elapsed = int((time.monotonic() - start) * 1000)
        summary: dict[str, Any] = {
            "evidence_level": "numerical",
            "compute_tier": compute_tier,
            "track": track,
            "mode": mode,
            "n": n,
            "repro_command": repro_cmd,
        }
        if mode == "verify_farkas":
            summary["spec_path"] = params["spec_path"]
        if "tokens_estimated" in params:
            summary["tokens_estimated"] = params["tokens_estimated"]
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="not_run",
            failure_class=None,
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics="dry-run validated math_core job contract without executing pm-math-core",
            summary=summary,
            extra_metrics=extra_metrics,
        )
        atomic_write_json(out_path, res)
        return 0

    cmd_prefix = find_math_core_binary(math_core_bin)
    if cmd_prefix is None:
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="infra_fault",
            failure_class="environment",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics="pm-math-core binary not found; pass --math-core-bin or set PM_MATH_CORE_BIN",
        )
        atomic_write_json(out_path, res)
        return 3

    with tempfile.TemporaryDirectory(prefix="pm725-mcore-") as work_dir:
        report_tmp = Path(work_dir) / "math-core-report.json"
        clean_env = build_clean_env()
        try:
            proc = subprocess.run(
                [*cmd_prefix, *cli_args, "--out", str(report_tmp)],
                cwd=str(repo_root),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=job["timeout_secs"] + 5,
            )
        except subprocess.TimeoutExpired:
            elapsed = int((time.monotonic() - start) * 1000)
            res = build_result(
                job=job,
                raw_input_sha=raw_sha,
                verdict="infra_fault",
                failure_class="timeout",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=f"pm-math-core exceeded timeout_secs={job['timeout_secs']}",
            )
            atomic_write_json(out_path, res)
            return 124

        if proc.returncode != 0 or not report_tmp.is_file():
            elapsed = int((time.monotonic() - start) * 1000)
            err_tail = (proc.stderr or proc.stdout or "").strip()[-2000:]
            res = build_result(
                job=job,
                raw_input_sha=raw_sha,
                verdict="infra_fault",
                failure_class="environment",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=f"pm-math-core exited with {proc.returncode}: {err_tail}",
            )
            atomic_write_json(out_path, res)
            return 3

        max_out = job["resource_limits"]["max_output_bytes"]
        report_bytes, read_err = read_bounded_report(report_tmp, max_out)
        if report_bytes is None:
            elapsed = int((time.monotonic() - start) * 1000)
            res = build_result(
                job=job,
                raw_input_sha=raw_sha,
                verdict="infra_fault",
                failure_class="resource_limit",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=read_err or f"report exceeded max_output_bytes={max_out}",
            )
            atomic_write_json(out_path, res)
            return 3

        report_obj = json.loads(
            report_bytes.decode("utf-8"),
            object_pairs_hook=validate_no_duplicate_keys,
            parse_constant=lambda c: (_ for _ in ()).throw(
                ValueError(f"Non-standard JSON constant forbidden: {c}")
            ),
        )
        report_sha = sha256_bytes(report_bytes)
        artifacts: list[dict[str, Any]] = []
        if artifacts_dir is not None:
            art_name = "math-core-report.json"
            atomic_write_bytes(artifacts_dir / art_name, report_bytes)
            artifacts.append(
                {
                    "name": art_name,
                    "sha256": report_sha,
                    "bytes": len(report_bytes),
                    "media_type": "application/json",
                }
            )
        summary = {
            "evidence_level": "numerical",
            "compute_tier": compute_tier,
            "track": track,
            "mode": mode,
            "n": n,
            "report_content_sha256": report_obj.get("content_sha256"),
            "repro_command": repro_cmd,
        }
        if "tokens_estimated" in params:
            summary["tokens_estimated"] = params["tokens_estimated"]

        verdict = "passed"
        failure_class: str | None = None
        exit_code = 0
        if mode == "verify_farkas":
            cert = (report_obj.get("summary") or {}).get("certificate") or {}
            cert_valid = cert.get("valid") is True
            summary["spec_path"] = params["spec_path"]
            summary["certificate_valid"] = cert_valid
            summary["certificate"] = cert
            if not cert_valid:
                verdict = "failed"
                failure_class = "proof_rejected"
                exit_code = 1

        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict=verdict,
            failure_class=failure_class,
            trusted_execution=True,
            duration_ms=elapsed,
            diagnostics=(
                f"pm-math-core executed mode={mode} n={n} verdict={verdict} "
                "(execution-only; does not set PM verification_status=verified)"
            ),
            artifacts=artifacts,
            summary=summary,
            extra_metrics=extra_metrics,
        )
        atomic_write_json(out_path, res)
        return exit_code


def run_swarm_check_job(
    job: dict[str, Any],
    raw_sha: str,
    out_path: Path,
    artifacts_dir: Path | None,
    dry_run: bool,
    repo_root: Path,
    start: float,
) -> int:
    params = job["params"]
    cand_rel = params["candidate_path"]
    wit_rel = params["witness_path"]
    extra_metrics = extract_extra_metrics(params)
    try:
        cand_path = resolve_repo_relative(cand_rel, repo_root)
        wit_path = resolve_repo_relative(wit_rel, repo_root)
    except ValueError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="infra_fault",
            failure_class="invalid_input",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics=str(exc),
        )
        atomic_write_json(out_path, res)
        return 2

    repro_cmd = f"python3 research/swarm/swarm_cli.py check-witness --candidate {cand_rel} --witness {wit_rel}"
    if dry_run:
        elapsed = int((time.monotonic() - start) * 1000)
        summary: dict[str, Any] = {
            "evidence_level": "numerical",
            "track": params.get("track", "F"),
            "candidate_path": cand_rel,
            "witness_path": wit_rel,
            "repro_command": repro_cmd,
        }
        if "tokens_estimated" in params:
            summary["tokens_estimated"] = params["tokens_estimated"]
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="not_run",
            failure_class=None,
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics="dry-run validated swarm_check contract without running witness checker",
            summary=summary,
            extra_metrics=extra_metrics,
        )
        atomic_write_json(out_path, res)
        return 0

    swarm_cli = repo_root / "research" / "swarm" / "swarm_cli.py"
    if not swarm_cli.is_file():
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="infra_fault",
            failure_class="environment",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics="research/swarm/swarm_cli.py not installed (optional submod disabled)",
        )
        atomic_write_json(out_path, res)
        return 3

    with tempfile.TemporaryDirectory(prefix="pm725-swarm-") as work_dir:
        rep_tmp = Path(work_dir) / "swarm-verdict.json"
        cmd = [
            sys.executable,
            str(swarm_cli),
            "check-witness",
            "--candidate",
            str(cand_path),
            "--witness",
            str(wit_path),
            "--out",
            str(rep_tmp),
        ]
        if "model_path" in params:
            try:
                mp = params["model_path"]
                if not isinstance(mp, str):
                    raise ValueError("params.model_path must be a string")
                model_path = resolve_repo_relative(mp, repo_root)
            except ValueError as exc:
                elapsed = int((time.monotonic() - start) * 1000)
                res = build_result(
                    job=job,
                    raw_input_sha=raw_sha,
                    verdict="infra_fault",
                    failure_class="invalid_input",
                    trusted_execution=False,
                    duration_ms=elapsed,
                    diagnostics=str(exc),
                )
                atomic_write_json(out_path, res)
                return 2
            cmd.extend(["--model", str(model_path)])
        clean_env = build_clean_env(python_child=True)
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=job["timeout_secs"] + 5,
            )
        except subprocess.TimeoutExpired:
            elapsed = int((time.monotonic() - start) * 1000)
            res = build_result(
                job=job,
                raw_input_sha=raw_sha,
                verdict="infra_fault",
                failure_class="timeout",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=f"swarm_cli exceeded timeout_secs={job['timeout_secs']}",
            )
            atomic_write_json(out_path, res)
            return 124
        if proc.returncode != 0 or not rep_tmp.is_file():
            elapsed = int((time.monotonic() - start) * 1000)
            res = build_result(
                job=job,
                raw_input_sha=raw_sha,
                verdict="infra_fault",
                failure_class="environment",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=f"swarm_cli exited with {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-2000:]}",
            )
            atomic_write_json(out_path, res)
            return 3
        max_out = job["resource_limits"]["max_output_bytes"]
        rep_bytes, read_err = read_bounded_report(rep_tmp, max_out)
        if rep_bytes is None:
            elapsed = int((time.monotonic() - start) * 1000)
            res = build_result(
                job=job,
                raw_input_sha=raw_sha,
                verdict="infra_fault",
                failure_class="resource_limit",
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=read_err or f"report exceeded max_output_bytes={max_out}",
            )
            atomic_write_json(out_path, res)
            return 3
        rep_obj = json.loads(rep_bytes.decode("utf-8"))
        artifacts: list[dict[str, Any]] = []
        if artifacts_dir is not None:
            atomic_write_bytes(artifacts_dir / "swarm-verdict.json", rep_bytes)
            artifacts.append(
                {
                    "name": "swarm-verdict.json",
                    "sha256": sha256_bytes(rep_bytes),
                    "bytes": len(rep_bytes),
                    "media_type": "application/json",
                }
            )
        summary = {
            "evidence_level": "numerical",
            "track": params.get("track", "F"),
            "swarm_verdict": rep_obj.get("verdict"),
            "candidate_digest": rep_obj.get("candidate_digest"),
            "repro_command": repro_cmd,
        }
        if "tokens_estimated" in params:
            summary["tokens_estimated"] = params["tokens_estimated"]
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="passed",
            failure_class=None,
            trusted_execution=True,
            duration_ms=elapsed,
            diagnostics=f"swarm_check completed (verdict={rep_obj.get('verdict')}; pure-data checker; not PM verified)",
            artifacts=artifacts,
            summary=summary,
            extra_metrics=extra_metrics,
        )
        atomic_write_json(out_path, res)
        return 0


def run_job(
    job_path: Path,
    out_path: Path,
    artifacts_dir: Path | None,
    dry_run: bool,
    lab_bin: str | None,
    repo_root: Path,
    math_core_bin: str | None = None,
) -> int:
    start = time.monotonic()
    raw_sha = "0" * 64
    job: dict[str, Any] | None = None
    try:
        raw, parsed = load_strict_json(job_path)
        raw_sha = sha256_bytes(raw)
        if isinstance(parsed, dict):
            job = parsed
    except Exception as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=None,
            raw_input_sha=raw_sha,
            verdict="infra_fault",
            failure_class="invalid_input",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics=f"failed to parse job JSON: {exc}",
        )
        atomic_write_json(out_path, res)
        return 2

    errs = validate_job(job)
    if errs:
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="infra_fault",
            failure_class="invalid_input",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics="invalid job: " + "; ".join(errs),
        )
        atomic_write_json(out_path, res)
        return 2

    assert job is not None
    if job["runner_kind"] == "swarm_check":
        return run_swarm_check_job(
            job=job,
            raw_sha=raw_sha,
            out_path=out_path,
            artifacts_dir=artifacts_dir,
            dry_run=dry_run,
            repo_root=repo_root,
            start=start,
        )
    if job["runner_kind"] == "math_core":
        return run_math_core_job(
            job=job,
            raw_sha=raw_sha,
            out_path=out_path,
            artifacts_dir=artifacts_dir,
            dry_run=dry_run,
            math_core_bin=math_core_bin,
            repo_root=repo_root,
            start=start,
        )
    if job["runner_kind"] in MATH_V2_RUNNER_KINDS:
        res = execute_math_v2_job(
            job,
            raw_sha=raw_sha,
            artifacts_dir=artifacts_dir,
            dry_run=dry_run,
            math_core_bin=math_core_bin,
            repo_root=repo_root,
            start=start,
        )
        atomic_write_json(out_path, res)
        return result_exit_code(res)
    if job["runner_kind"] in FRONT2_RUNNER_KINDS:
        return _FRONT2_DISPATCH.run_front2_job(
            job=job,
            raw_sha=raw_sha,
            out_path=out_path,
            artifacts_dir=artifacts_dir,
            dry_run=dry_run,
            repo_root=repo_root,
            start=start,
            adapter_mod=sys.modules[__name__],
        )
    if job["runner_kind"] != "parity_725":
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="infra_fault",
            failure_class="environment",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics=(
                f"unsupported runner_kind={job['runner_kind']!r} "
                "(expected 'parity_725', 'math_core', 'swarm_check', "
                "front2_* or math_v2/v3/v4_*)"
            ),
        )
        atomic_write_json(out_path, res)
        return 3

    params = job["params"]
    max_n = params["max_n"]
    split = params.get("split", "explore")
    compute_tier = params.get("compute_tier", "lite")
    track = params.get("track", "B")
    extra_metrics = extract_extra_metrics(params)

    try:
        if "candidate_path" in params:
            candidate_path = resolve_repo_relative(params["candidate_path"], repo_root)
            if not candidate_path.is_file():
                raise ValueError(f"candidate_path not found: {params['candidate_path']}")
            candidate_rel = params["candidate_path"]
            temp_candidate_file = None
        else:
            temp_dir = Path(tempfile.mkdtemp(prefix="pm725-cand-"))
            temp_candidate_file = temp_dir / "candidate.v02.json"
            temp_candidate_file.write_bytes(canonical_json_bytes(params["candidate"]))
            candidate_path = temp_candidate_file
            candidate_rel = "<inline>"
    except ValueError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="infra_fault",
            failure_class="invalid_input",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics=str(exc),
        )
        atomic_write_json(out_path, res)
        return 2

    repro_cmd = (
        f"pm-parity-lab run {candidate_rel} "
        f"--max-n {max_n} --split {split} --timeout-secs {job['timeout_secs']}"
    )

    if dry_run:
        summary: dict[str, Any] = {
            "evidence_level": "numerical",
            "compute_tier": compute_tier,
            "track": track,
            "split": split,
            "max_n": max_n,
            "candidate_path": candidate_rel,
            "repro_command": repro_cmd,
        }
        if "model_id" in params:
            summary["model_id"] = str(params["model_id"])
        if "tokens_estimated" in params:
            summary["tokens_estimated"] = params["tokens_estimated"]
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="not_run",
            failure_class=None,
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics="dry-run validated job contract without executing pm-parity-lab",
            summary=summary,
            extra_metrics=extra_metrics,
        )
        atomic_write_json(out_path, res)
        if temp_candidate_file:
            shutil.rmtree(temp_candidate_file.parent, ignore_errors=True)
        return 0

    cmd_prefix = find_lab_binary(lab_bin)
    if cmd_prefix is None:
        if temp_candidate_file:
            shutil.rmtree(temp_candidate_file.parent, ignore_errors=True)
        elapsed = int((time.monotonic() - start) * 1000)
        res = build_result(
            job=job,
            raw_input_sha=raw_sha,
            verdict="infra_fault",
            failure_class="environment",
            trusted_execution=False,
            duration_ms=elapsed,
            diagnostics="pm-parity-lab binary not found; pass --lab-bin or set PM_PARITY_LAB_BIN",
        )
        atomic_write_json(out_path, res)
        return 3

    try:
        with tempfile.TemporaryDirectory(prefix="pm725-run-") as work_dir:
            report_tmp = Path(work_dir) / "parity-report.json"
            cmd = [
                *cmd_prefix,
                "run",
                str(candidate_path),
                "--max-n",
                str(max_n),
                "--split",
                split,
                "--timeout-secs",
                str(job["timeout_secs"]),
                "--out",
                str(report_tmp),
            ]
            clean_env = build_clean_env()
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(repo_root),
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=job["timeout_secs"] + 5,
                )
            except subprocess.TimeoutExpired:
                elapsed = int((time.monotonic() - start) * 1000)
                res = build_result(
                    job=job,
                    raw_input_sha=raw_sha,
                    verdict="infra_fault",
                    failure_class="timeout",
                    trusted_execution=True,
                    duration_ms=elapsed,
                    diagnostics=f"pm-parity-lab exceeded timeout_secs={job['timeout_secs']}",
                )
                atomic_write_json(out_path, res)
                return 124

            if proc.returncode != 0 or not report_tmp.is_file():
                elapsed = int((time.monotonic() - start) * 1000)
                err_tail = (proc.stderr or proc.stdout or "").strip()[-2000:]
                res = build_result(
                    job=job,
                    raw_input_sha=raw_sha,
                    verdict="infra_fault",
                    failure_class="environment",
                    trusted_execution=True,
                    duration_ms=elapsed,
                    diagnostics=f"pm-parity-lab exited with {proc.returncode}: {err_tail}",
                )
                atomic_write_json(out_path, res)
                return 3

            max_out = job["resource_limits"]["max_output_bytes"]
            report_bytes, read_err = read_bounded_report(report_tmp, max_out)
            if report_bytes is None:
                elapsed = int((time.monotonic() - start) * 1000)
                res = build_result(
                    job=job,
                    raw_input_sha=raw_sha,
                    verdict="infra_fault",
                    failure_class="resource_limit",
                    trusted_execution=True,
                    duration_ms=elapsed,
                    diagnostics=read_err or f"report exceeded max_output_bytes={max_out}",
                )
                atomic_write_json(out_path, res)
                return 3

            report_obj = json.loads(report_bytes.decode("utf-8"))
            report_sha = sha256_bytes(report_bytes)

            artifacts: list[dict[str, Any]] = []
            if artifacts_dir is not None:
                art_name = "parity-report.json"
                dest = artifacts_dir / art_name
                atomic_write_bytes(dest, report_bytes)
                artifacts.append(
                    {
                        "name": art_name,
                        "sha256": report_sha,
                        "bytes": len(report_bytes),
                        "media_type": "application/json",
                    }
                )

            summary = {
                "evidence_level": "numerical",
                "compute_tier": compute_tier,
                "track": track,
                "split": split,
                "max_n": max_n,
                "candidate_id": report_obj.get("candidate_id"),
                "candidate_config_sha256": report_obj.get("config_sha256"),
                "parity_report_sha256": report_obj.get("report_sha256"),
                "proof_status": report_obj.get("proof_status"),
                "rough_control_verdict": report_obj.get("rough_control_verdict"),
                "missing_inputs": report_obj.get("missing_inputs"),
                "repro_command": repro_cmd,
            }
            if "model_id" in params:
                summary["model_id"] = str(params["model_id"])
            if "tokens_estimated" in params:
                summary["tokens_estimated"] = params["tokens_estimated"]

            elapsed = int((time.monotonic() - start) * 1000)
            res = build_result(
                job=job,
                raw_input_sha=raw_sha,
                verdict="passed",
                failure_class=None,
                trusted_execution=True,
                duration_ms=elapsed,
                diagnostics=(
                    f"pm-parity-lab executed candidate {report_obj.get('candidate_id')} "
                    f"(rough_control_verdict={report_obj.get('rough_control_verdict')}; "
                    "execution-only; does not set PM verification_status=verified)"
                ),
                artifacts=artifacts,
                summary=summary,
                extra_metrics=extra_metrics,
            )
            atomic_write_json(out_path, res)
            return 0
    finally:
        if temp_candidate_file:
            shutil.rmtree(temp_candidate_file.parent, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lab Runner Contract v1 adapter for parity-725")
    parser.add_argument("--job", type=Path, help="Path to runner-v1 job JSON")
    parser.add_argument("--out", type=Path, help="Path to output runner-v1 result JSON")
    parser.add_argument("--artifacts-dir", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--lab-bin", default=None, help="Path to pm-parity-lab binary")
    parser.add_argument("--math-core-bin", default=None, help="Path to pm-math-core binary")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--validate-job", type=Path, help="Validate a job JSON file and exit")
    parser.add_argument("--validate-result", type=Path, help="Validate a result JSON file and exit")
    parser.add_argument("--skip-digest", action="store_true")
    args = parser.parse_args(argv)

    if args.validate_job:
        try:
            _, data = load_strict_json(args.validate_job)
        except Exception as exc:
            print(f"INVALID job JSON: {exc}", file=sys.stderr)
            return 2
        errs = validate_job(data)
        if errs:
            print("INVALID job:\n  - " + "\n  - ".join(errs), file=sys.stderr)
            return 2
        print("OK job valid")
        return 0

    if args.validate_result:
        try:
            _, data = load_strict_json(args.validate_result)
        except Exception as exc:
            print(f"INVALID result JSON: {exc}", file=sys.stderr)
            return 2
        errs = validate_result(data, skip_digest=args.skip_digest)
        if errs:
            print("INVALID result:\n  - " + "\n  - ".join(errs), file=sys.stderr)
            return 2
        print("OK result valid")
        return 0

    if not args.job or not args.out:
        parser.error("--job and --out are required unless using --validate-job/--validate-result")

    return run_job(
        job_path=args.job,
        out_path=args.out,
        artifacts_dir=args.artifacts_dir,
        dry_run=args.dry_run,
        lab_bin=args.lab_bin,
        repo_root=args.repo_root,
        math_core_bin=args.math_core_bin,
    )


if __name__ == "__main__":
    raise SystemExit(main())
