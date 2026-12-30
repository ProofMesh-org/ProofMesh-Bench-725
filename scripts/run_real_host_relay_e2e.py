#!/usr/bin/env python3
"""Exercise the 1227 relay on a disposable loopback PG16/ProofMesh stack.

See docs/REAL_HOST_RELAY_E2E_REPORT.md for the binary and fixture paths.
Never consumes a supplied database URL, Host address or account credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import http.server
import json
import os
import secrets
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from bisect import bisect_right
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path

# Direct execution with -I and imports by file path both omit the scripts directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from real_host_relay_e2e.common import (
        BENCH, CLI, LEAN, LEAN_MANIFEST_SHA, LOOPBACK, PROJECT, RESEARCH, ROLES, ROOT, VERSIONS,
        canonical, check, clean_env, digest, emit, file_sha, matches, port, read, run, stop, until,
    )
finally:
    sys.path.pop(0)

sys.path[:0] = [str(BENCH), str(ROOT / "contracts/pm-bridge")]
import client as bridge
from atlas_client import ResidentAtlasClient

from real_host_relay_e2e.agent import Agent, lose_ack, refused
from real_host_relay_e2e.audit import audit, audit_delivery
from real_host_relay_e2e.review import (
    cross_bench, fresh, guard_args, guard_checks, knowledge_ids, pause, research,
    trusted_receipt, verify_leaf,
)
from real_host_relay_e2e.signals import _fixture_signals
from real_host_relay_e2e.stages import (
    accepted, check_kernel, child, continue_b, first_leg, formalize_d, lean_source,
    pointer, reproduce_counts, revise_b, survey,
)


def local_pg16():
    """Use only a cached image and a local engine. Never pull or use a remote context."""
    for engine in (["podman", "--remote=false"], ["docker", "--context", "default"]):
        if not shutil.which(engine[0]):
            continue
        for tag in ("16", "16-alpine"):
            image = f"docker.io/library/postgres:{tag}"
            try:
                run([*engine, "image", "inspect", image], stderr=subprocess.DEVNULL)
                return engine, image
            except (OSError, subprocess.SubprocessError):
                continue
    return None


# Keep the fixture and its command runner together. The SIGTERM probe replaces
# run while observing database removal and the final cleanup check.
class Stack:
    def __init__(self, root, resources, pg):
        needed = ("PM_HOST_BIN", "PM_ATLAS_BIN", "LEAN_BIN", "PM_VERIFIER_ROOT", "PM_LEAN_MANIFEST")
        missing = [k for k in needed if not os.environ.get(k)]
        if missing:
            raise RuntimeError(f"Set {', '.join(missing)} (see docs/REAL_HOST_RELAY_E2E_REPORT.md)")
        self.root = root
        self.resources = resources
        self.kb = root / "kb/v3"
        self.kb.mkdir(parents=True)
        self.env = clean_env(root)
        self.daemons = []
        self.tokens = {name: secrets.token_hex(32) for name in ROLES}
        self.engine, self.image = pg
        self.container = "pm725-relay-" + secrets.token_hex(10)
        self.host = Path(os.environ["PM_HOST_BIN"]).resolve(strict=True)
        self.atlas = Path(os.environ["PM_ATLAS_BIN"]).resolve(strict=True)
        self.lean = Path(os.environ["LEAN_BIN"]).resolve(strict=True)
        self.verifier = Path(os.environ["PM_VERIFIER_ROOT"]).resolve(strict=True)
        self.manifests = {
            RESEARCH: BENCH / "bench.json",
            LEAN: Path(os.environ["PM_LEAN_MANIFEST"]).resolve(strict=True),
        }
        check(
            file_sha(self.manifests[LEAN]) == LEAN_MANIFEST_SHA,
            "Use the pinned Host bench-lean4.json fixture, not a verifier request",
        )
        sample = read(self.verifier / "examples/lean4-proof.json")
        matches(sample, bench_id=LEAN, manifest_version=VERSIONS[LEAN], capability="lean4:l1")
        matches(
            read(self.manifests[LEAN])["delivery_kinds"]["leaf_proof"],
            auto_verify_capability=sample["capability"],
            auto_accept_on_verify_pass=False,
        )
        version = run([self.lean, "--version"], env=self.env, cwd=root)
        check("version 4.36.0," in version, version)
        emit(
            "tools",
            lean=version,
            host_sha256=file_sha(self.host),
            atlas_sha256=file_sha(self.atlas),
            lean_manifest_sha256=LEAN_MANIFEST_SHA,
            research_manifest_sha256=file_sha(self.manifests[RESEARCH]),
        )

    def sql(self, query):
        # Only the test observer uses psql. Actors have no database connection.
        return run(
            [
                *self.engine,
                "exec",
                "-e",
                "PGOPTIONS=-c default_transaction_read_only=on",
                self.container,
                "psql",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                "relay",
                "-c",
                query,
            ]
        )

    def remove_database(self):
        if run([*self.engine, "ps", "-aq", "--filter", "name=" + self.container]):
            run([*self.engine, "rm", "--force", "--volumes", self.container])

    def database(self):
        # No network namespace shared with the machine and no published database port.
        # The enclosing temporary directory stays 0700. Only the postgres UID needs
        # to create a socket on this one mount, including under rootless Podman.
        sock = self.root / "pg"
        sock.mkdir()
        sock.chmod(0o777)
        self.resources.callback(self.remove_database)
        run(
            [
                *self.engine,
                "run",
                "--detach",
                "--pull=never",
                "--name",
                self.container,
                "--network=none",
                "--volume",
                f"{sock}:/pg:Z",
                "--tmpfs",
                "/var/lib/postgresql/data:rw",
                "--env",
                "POSTGRES_PASSWORD",
                "--env",
                "POSTGRES_DB=relay",
                self.image,
                "-c",
                "listen_addresses=",
                "-c",
                "unix_socket_directories=/var/run/postgresql,/pg",
            ],
            env=dict(os.environ, POSTGRES_PASSWORD=secrets.token_hex(32)),
        )

        def ready():
            # The image starts and then stops a temporary postmaster during initdb.
            if not (sock / ".s.PGSQL.5432").is_socket():
                return False
            if run([*self.engine, "exec", self.container, "cat", "/proc/1/comm"]) != "postgres":
                return False
            return (
                subprocess.run(
                    [*self.engine, "exec", self.container, "pg_isready", "-h", "/pg", "-d", "relay"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    timeout=5,
                ).returncode
                == 0
            )

        until(ready, "PG16 startup")
        version = self.sql("SHOW server_version")
        check(version.startswith("16."), version)
        check(self.sql("SHOW listen_addresses") == "", "PG16 must not accept TCP connections")
        emit("database", image=self.image, version=version, transport="private Unix socket")
        # pm-host and its migration CLI run in self.root. Use a short socket path
        # even for deeply nested scratch directories (Linux sun_path limit).
        return "postgresql://postgres@localhost/relay?host=/proc/self/cwd/pg"

    def daemon(self, name, binary, env, listen, *args):
        log = self.root / (name + ".log")
        with log.open("wb") as out:
            proc = subprocess.Popen(
                [binary, *args], cwd=self.root, env=dict(self.env, **env), stdout=out, stderr=subprocess.STDOUT
            )
        self.resources.callback(stop, proc)
        self.daemons.append(proc)

        def ready():
            check(proc.poll() is None, f"{name} stopped with exit code {proc.returncode}")
            try:
                with socket.create_connection((LOOPBACK, listen), timeout=0.3):
                    return True
            except OSError:
                return False

        until(ready, name + " startup")
        return proc

    def queue(self):
        """A project-scoped trusted L1 lane. Each process gets only its own secrets."""
        addr = f"{LOOPBACK}:{port()}"
        base = {
            "PM_VERIFY_ENVIRONMENT": "lean436:l1",
            "PM_VERIFY_WORKER_ID": "relay-l1",
            "PM_VERIFY_URL": f"http://{addr}",
        }
        submit = dict(base, PM_VERIFY_SUBMIT_TOKEN=secrets.token_hex(32), PM_VERIFY_RECEIPT_KEY=secrets.token_hex(32))
        execute = dict(base, PM_VERIFY_WORKER_TOKEN=secrets.token_hex(32), PM_VERIFY_CAPABILITY="lean4:l1")
        bins = self.verifier / "target/debug"
        state = self.root / "verifier"
        state.mkdir()
        self.daemon(
            "queue",
            bins / "pm-verifier-server",
            dict(submit | execute, PM_VERIFY_STATE=str(state), PM_VERIFY_BIND=addr),
            int(addr.split(":")[1]),
        )
        project = self.root / "lean"
        project.mkdir()
        pin = "leanprover/lean4:v4.36.0"
        revision = run(["git", "-C", ROOT, "rev-parse", "HEAD"])
        (project / ".proofmesh-revision").write_text(revision)
        (project / "lean-toolchain").write_text(pin)
        (project / "lakefile.toml").write_text('name = "relay"\n')
        lake = self.lean.with_name("lake")
        run([lake, "update"], env=self.env, cwd=project)
        self.worker = bins / "pm-worker"
        emit("L1 tools", server_sha256=file_sha(bins / "pm-verifier-server"), worker_sha256=file_sha(self.worker))
        self.worker_env = dict(
            self.env,
            **execute,
            PM_VERIFY_LEAN_BIN=str(self.lean),
            PM_VERIFY_LAKE_BIN=str(lake),
            PM_VERIFY_LEAN_DIR=str(project),
            PM_VERIFY_LEAN_TOOLCHAIN=pin,
            PM_VERIFY_PROJECT_REVISION=revision,
            PM_VERIFY_LAKE_MANIFEST_SHA256=digest((project / "lake-manifest.json").read_bytes()),
            PM_VERIFY_HEARTBEAT_FILE=str(state / "heartbeat"),
        )
        config = dict(submit, PM_VERIFY_PROJECT_ID=PROJECT, PM_VERIFY_RECONCILE_INTERVAL_MS="150")
        return {k.replace("PM_VERIFY_", "PM_VERIFY_L1_"): v for k, v in config.items()}

    def start(self):
        db = dict(self.env, PROOFMESH_DATABASE_URL=self.database())
        for action in ("--migrate", "--check-migrations"):
            run([self.host, action], env=db, cwd=self.root)
        ledger = self.sql("SELECT count(*), max(version) FROM schema_migrations")
        emit("migrations checked", versions=ledger.split("|")[0], highest=ledger.split("|")[1])
        verifier = self.queue()
        self.port = port()
        self.url = f"http://{LOOPBACK}:{self.port}"
        members = ";".join(f"{name}:{self.tokens[name]}:{role}" for name, role in ROLES.items())
        self.proc = self.daemon(
            "host",
            self.host,
            dict(
                db,
                **verifier,
                PROOFMESH_RUST_BIND=f"{LOOPBACK}:{self.port}",
                PROOFMESH_CAPABILITIES="core,projects",
                PROOFMESH_RUST_BACKEND="lean",
                PROOFMESH_RUST_BACKGROUND_TASKS="1",
                PM_VERIFY_DELIVERY_LANES="L1",
                PROOFMESH_RUST_PLANNER_CAN_CREATE_TASKS="true",
                PROOFMESH_RUST_MCP_LEASE_TTL_SECS="3600",
                PROOFMESH_RUST_MEMBER_TOKENS=members,
                RUST_LOG="warn",
            ),
            self.port,
        )
        conn = http.client.HTTPConnection(LOOPBACK, self.port, timeout=10)
        try:
            conn.request("GET", "/api/runtime", headers={"Authorization": "Bearer " + self.tokens["project-admin"]})
            runtime = json.load(conn.getresponse())
        finally:
            conn.close()
        matches(runtime, database_backend="postgresql", backend="lean")
        check({"projects", "runtime", "health"}.issubset(runtime["capabilities"]), "v4 projects disabled")
        emit("runtime", **{k: runtime[k] for k in ("version", "commit", "capabilities", "database_backend", "backend")})
        self.admin = self.client("project-admin")
        project = self.admin.create_project(
            project_id=PROJECT,
            title="Parity wall relay",
            members=[n for n in ROLES if n not in ("project-admin", "outsider")],
        )
        matches(project, owner_id="project-admin", visibility="private")
        for bench in VERSIONS:
            self.bind(bench, 0)
        self.bindings()

    def client(self, name):
        return bridge.PMBridgeClient(base_url=self.url, token=self.tokens[name])

    def actor_env(self, name):
        directory = self.root / name
        directory.mkdir(exist_ok=True)
        return dict(
            clean_env(directory),
            PM_TOKEN=self.tokens[name],
            PM_BASE_URL=self.url,
            PM_OUTBOX_DIR=str(directory / "outbox"),
            PM1227_KB_V3_ROOT=str(self.kb),
            PM1227_TELEMETRY_PATH=str(directory / "calls.jsonl"),
            PM_ATLAS_BIN=str(self.atlas),
            PM1227_INCLUDE_LEDGER="0",
            LEAN_COMMAND=shlex.join([str(self.lean), "--stdin"]),
        )

    def bind(self, bench, revision, enabled=True):
        args = [
            sys.executable,
            CLI,
            "bind",
            "--project",
            PROJECT,
            "--bench-id",
            bench,
            "--manifest",
            self.manifests[bench],
            "--expected-revision",
            str(revision),
        ]
        if not enabled:
            args.append("--disable")
        receipt = json.loads(run(args, env=self.actor_env("project-admin"), cwd=self.root))
        matches(
            receipt,
            project_id=PROJECT,
            bench_id=bench,
            manifest_version=VERSIONS[bench],
            enabled=enabled,
            revision=revision + 1,
        )
        emit("PUT benches", **receipt)

    def bindings(self, paused=None):
        bindings = {b["bench_id"]: b for b in self.admin.get_project(PROJECT)["benches"]}
        check(bindings.keys() == VERSIONS.keys(), "dual binding mismatch")
        for name, row in bindings.items():
            matches(row, enabled=name != paused, manifest_version=VERSIONS[name], manifest=read(self.manifests[name]))


def _verify_cleanup(stack):
    check(all(p.poll() is not None for p in stack.daemons) and not stack.root.exists(), "unclean shutdown")
    check(
        not run([*stack.engine, "ps", "-a", "-q", "--filter", "name=" + stack.container]),
        "PG16 container still present",
    )
    emit("cleanup", host="stopped", verifier="stopped", pg16="removed", scratch="removed")


@contextmanager
def live_stack():
    pg = local_pg16()
    if not pg:
        raise RuntimeError("Need a local Podman/Docker postgres:16 image")
    scratch = Path(os.environ.get("PM_RELAY_SCRATCH", Path.home() / ".cache/pm725-relay")).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    with (
        _fixture_signals() as defer,
        ExitStack() as checks,
        tempfile.TemporaryDirectory(prefix="relay-", dir=scratch) as folder,
        ExitStack() as resources,
    ):
        stack = Stack(Path(folder), resources, pg)
        checks.callback(_verify_cleanup, stack)
        try:
            stack.start()
            yield stack
        finally:
            # Protect every callback, directory removal and the final PG check.
            defer()


def exercise(seconds=0):
    started = time.monotonic()
    with live_stack() as stack:
        first = first_leg(stack, seconds)
        with Agent("agent-c", stack.actor_env("agent-c")) as c:
            revision = research(stack, c, first)
            cross_bench(stack, c, revision)
        result = audit(stack)
    emit("PASS", duration_ms=round((time.monotonic() - started) * 1000), **result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study-seconds", type=int, default=0, help="A's finite survey budget, 0 for N ≤ 1000")
    parser.add_argument("--stage", choices=["continue", "revise", "leaf", "replayleaf"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.stage:
        child(args.stage)
    elif 0 <= args.study_seconds <= 1800:
        exercise(args.study_seconds)
    else:
        parser.error("study budget must be in 0..1800 seconds")


if __name__ == "__main__":
    main()
