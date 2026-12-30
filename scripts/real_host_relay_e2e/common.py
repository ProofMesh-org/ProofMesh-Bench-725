"""Shared paths, protocol constants, checks and process helpers."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "contracts/bench-1227"
CLI = BENCH / "workbench_cli.py"

PROJECT = "parity-relay"
RESEARCH, LEAN = "research-1227", "lean4-proof"
VERSIONS = {RESEARCH: "3.0.0", LEAN: "0.1.0"}
LEAN_MANIFEST_SHA = "121a585cdb378a2e12ceca8f25d62edcf9e48e889b6b3518299f67572c65de27"
ROLES = {
    "project-admin": "admin",
    "agent-a": "planner",
    "agent-b": "planner",
    "agent-c": "planner",
    "agent-d": "planner",
    "reader": "prover",
    "outsider": "planner",
}
LOOPBACK = "127.0.0.1"


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def matches(actual, **expected):
    check(isinstance(actual, dict), f"expected an object with fields {list(expected)}")
    for key, value in expected.items():
        if key not in actual or actual[key] != value:
            raise AssertionError(f"{key}: {actual.get(key)!r} != {value!r}")


def digest(raw):
    return hashlib.sha256(raw.encode() if isinstance(raw, str) else raw).hexdigest()


def file_sha(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def emit(step, **fields):
    ts = datetime.now(UTC).isoformat(timespec="milliseconds")
    print(json.dumps(dict(ts=ts, step=step, **fields), ensure_ascii=False), flush=True)


def port():
    with socket.socket() as listener:
        listener.bind((LOOPBACK, 0))
        return listener.getsockname()[1]


def until(probe, description, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        threading.Event().wait(0.1)
    raise TimeoutError(description)


def run(cmd, **kwargs):
    return subprocess.run(cmd, check=True, text=True, stdout=subprocess.PIPE, timeout=60, **kwargs).stdout.strip()


def clean_env(directory):
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(directory),
        "TMPDIR": str(directory),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
