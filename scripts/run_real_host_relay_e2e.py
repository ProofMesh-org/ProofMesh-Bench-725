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

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "contracts/bench-1227"
CLI = BENCH / "workbench_cli.py"
sys.path[:0] = [str(BENCH), str(ROOT / "contracts/pm-bridge")]
import client as bridge
from atlas_client import ResidentAtlasClient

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


@contextmanager
def _fixture_signals():
    """Unwind the live stack on termination even when unittest imported it."""
    tearing_down = False
    interrupted = False
    pending = None

    def defer():
        nonlocal tearing_down
        tearing_down = True

    def interrupt(signum, frame):
        nonlocal interrupted, pending
        if interrupted:
            return
        interrupted = True
        if not tearing_down:
            raise KeyboardInterrupt(signal.Signals(signum).name)
        pending = signal.Signals(signum).name

    def propagate():
        if pending is not None:
            raise KeyboardInterrupt(pending)

    with ExitStack() as restore:
        restore.callback(propagate)  # LIFO: restore both handlers before raising.
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, interrupt)
            restore.callback(signal.signal, sig, previous)
        yield defer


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


@contextmanager
def refused(status, error):
    try:
        yield
    except bridge.BridgeError as exc:
        check((exc.status_code, exc.error_code) == (status, error), str(exc))
        check(exc.__cause__.closed, "HTTP error response left open")
        emit("HTTP rejection", status=status, error=error)
    else:
        raise AssertionError(f"expected HTTP {status} {error}")


class Agent:
    """One account, one real stdio MCP process and one local outbox."""

    def __init__(self, name, env):
        self.name, self.env = name, env
        self.directory = Path(env["HOME"])
        self.calls = []
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-B", CLI, "mcp"],
            env=env,
            cwd=self.directory,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def __enter__(self):
        try:
            info = self.rpc(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": self.name, "version": "1.0"},
                },
            )
            matches(info["serverInfo"], name="proofmesh-research-1227", version="3.0.0")
            self.proc.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            self.proc.stdin.flush()
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        finally:
            stop(self.proc)
            self.proc.stdout.close()

    def __exit__(self, *_):
        self.close()

    def rpc(self, method, params):
        rid = len(self.calls)
        message = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        check(select.select([self.proc.stdout], [], [], 190)[0], f"{method} timed out")
        reply = json.loads(self.proc.stdout.readline())
        matches(reply, jsonrpc="2.0", id=rid)
        return reply["result"]

    def call(self, tool, *, error=None, **args):
        if tool.startswith("pm_"):
            args["project_id"] = PROJECT
        self.calls.append(tool)
        result = self.rpc("tools/call", {"name": "pm1227_" + tool, "arguments": args})
        data = json.loads(result["content"][0]["text"])
        if result["isError"] or error:
            check(result["isError"] and error and data["error"] == error, f"{self.name} {tool}: {data}")
            emit("MCP rejection", agent=self.name, tool=tool, error=error)
        return data

    def work(self, name):
        return self.call("pm_get_work", work_id=name)

    def delivery(self, work):
        return self.call("pm_get_delivery", delivery_id=work["delivery_id"])

    def create(self, name, *, bench=RESEARCH, spec=None, **options):
        return self.call(
            "pm_create_work",
            work_id=name,
            bench_id=bench,
            manifest_version=VERSIONS[bench],
            title=name,
            spec=spec or {},
            kind="theorem_node" if bench == LEAN else "research_explore",
            **options,
        )

    def claim(self, name, *, error=None):
        work = self.work(name)
        result = self.call(
            "pm_claim", work_id=name, work_version=work["work_version"], expected_epoch=work["lease_epoch"], error=error
        )
        if not error:
            matches(
                result,
                holder_id=self.name,
                work_version=work["work_version"],
                lease_epoch=work["lease_epoch"] + 1,
                bench_id=work["bench_id"],
            )
        return result

    def submission(self, lease, entry, findings, *, artifacts=None, **fields):
        files = artifacts or {"finding.txt": findings + "\n"}
        hashes = {}
        for file, raw in files.items():
            relative = f"{entry}/{file}"
            path = self.directory / relative
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(raw.encode())
            hashes[relative] = digest(path.read_bytes())
        handoff = {
            "goal": lease["work_id"],
            "findings": findings,
            "assumptions": [],
            "evidence": list(hashes),
            "barriers": "Finite evidence only.",
            "next_steps": ["Check the square boundary."],
            "author_id": self.name,
            "artifact_paths": list(hashes),
            "artifact_hashes": hashes,
            "extra": {
                "artifacts": {f"{entry}/{k}": v for k, v in files.items()},
                "work": {
                    k: lease[k]
                    for k in ("project_id", "work_id", "work_version", "bench_id", "manifest_version", "lease_epoch")
                },
            },
        }
        handoff.update(fields)
        return {
            "work_id": lease["work_id"],
            "work_version": lease["work_version"],
            "lease_epoch": lease["lease_epoch"],
            "entry_id": entry,
            "request_id": "submit-" + entry,
            "handoff": handoff,
        }

    def submit(self, *args, **fields):
        submission = self.submission(*args, **fields)
        out = self.call("pm_submit_handoff", **submission)
        matches(out, ok=True, trust_state="draft", entry_id=submission["entry_id"])
        matches(
            out["receipt"],
            author_id=self.name,
            work_id=submission["work_id"],
            version=submission["work_version"],
            request_id=submission["request_id"],
        )
        emit("pm_submit_handoff", agent=self.name, entry=out["entry_id"], **out["receipt"])
        return out["receipt"]

    def review(self, delivery, note, *, decision="accepted", lean=None, entry=None, error=None):
        original = json.loads(delivery["content"])
        out = self.call(
            "pm_review",
            delivery_id=delivery["delivery_id"],
            version=delivery["version"],
            reviewer_id=self.name,
            author_id=delivery["author_id"],
            note=note,
            decision=decision,
            entry_id=entry or original["id"],
            sync_knowledge=True,
            refresh_atlas=True,
            lean_receipt=lean,
            error=error,
        )
        if error:
            return out
        matches(
            out,
            review_status=decision,
            reviewer_id=self.name,
            delivery_id=delivery["delivery_id"],
            version=delivery["version"],
        )
        if decision == "needs_revision":
            state = "refuted" if note.startswith("STATEMENT_FALSE:") else "draft"
        else:
            state = (
                "verified"
                if delivery["bench_id"] == LEAN and self.delivery(delivery)["verification_status"] == "verified"
                else "reviewed"
            )
        path = Path(out["promoted_path"])
        category = {"refuted": "barriers", "draft": "_drafts"}.get(state, original["category"])
        check(
            path == Path(self.env["PM1227_KB_V3_ROOT"]) / category / (original["id"] + ".json"),
            "wrong review destination",
        )
        matches(read(path), trust_state=state)
        matches(out["atlas_stats"], ok=True)
        check(("knowledge_receipt" in out) == (state != "draft"), "wrong knowledge gate")
        emit("pm_review", agent=self.name, entry=original["id"], decision=decision, state=state)
        return read(path)

    def hit(self, entry, **options):
        data = self.call("atlas_query", query=entry, **options)
        matches(data, ok=True)
        return next((hit for hit in data["hits"] if hit["doc_id"] == entry), None)


@contextmanager
def lose_ack(stack, suffix="/deliveries", *, before_forward=False):
    """Drop a POST connection before forwarding or after the real Host committed."""
    lost = {}

    class Forwarder(http.server.BaseHTTPRequestHandler):
        def forward(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            target = self.command == "POST" and self.path.endswith(suffix)
            if target and before_forward:
                lost.update(payload=json.loads(body), files=list(stack.kb.rglob("*.json")))
                self.close_connection = True
                return
            conn = http.client.HTTPConnection(LOOPBACK, stack.port, timeout=10)
            try:
                conn.request(
                    self.command,
                    self.path,
                    body,
                    {"Authorization": self.headers["Authorization"], "Content-Type": "application/json"},
                )
                response = conn.getresponse()
                raw = response.read()
            finally:
                conn.close()
            if target and response.status == 200:
                lost.update(receipt=json.loads(raw), payload=json.loads(body), files=list(stack.kb.rglob("*.json")))
                self.close_connection = True
                return
            self.send_response(response.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = forward

        def log_message(self, *_):
            pass

    with http.server.HTTPServer((LOOPBACK, 0), Forwarder) as endpoint:
        thread = threading.Thread(target=endpoint.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield f"http://{LOOPBACK}:{endpoint.server_port}", lost
        finally:
            endpoint.shutdown()
            thread.join()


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


def fresh(stack, name, stage):
    env = stack.actor_env(name)
    subprocess.run(
        [sys.executable, "-I", "-B", Path(__file__).resolve(), "--stage", stage],
        cwd=env["HOME"],
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=300,
        check=True,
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


def knowledge_ids(stack):
    result = stack.admin.list_knowledge(PROJECT, limit=50)
    matches(result, next_after=None)
    return {item["entry_id"] for item in result["items"]}


def research(stack, c, first):
    check(not knowledge_ids(stack), "unreviewed A in knowledge")
    for actor, status, error in [
        ("reader", 403, "planner role required"),
        ("outsider", 404, "project_resource_not_found"),
    ]:
        with refused(status, error):
            stack.client(actor).record_knowledge(
                project_id=PROJECT, entry_id="unsolicited", kind="handoff", title="draft", content=first["content"]
            )
    with refused(404, "project_resource_not_found"):
        stack.client("outsider").list_knowledge(PROJECT)
    c.create("pendinglink", source=pointer(first), error="accepted_source_version_required")
    c.review(first, "Accept the finite comparison only.")
    with refused(409, "dispatch_target_not_current"):
        stack.admin.acquire_dispatch_guard(**guard_args(c.work("survey"), first))
    fresh(stack, "agent-b", "continue")
    pending = {name: c.delivery(c.work(name)) for name in ("squareedge", "oddomega", "pairrule", "repair")}
    for item in pending.values():
        matches(item, author_id="agent-b", review_status="pending")
    # Real PM commits a review independently of entry_id. A mismatch must be
    # detected before sending that irreversible review or writing either KB.
    c.review(pending["oddomega"], "wrong draft", entry="repair", error="ValueError")
    matches(c.delivery(c.work("oddomega")), review_status="pending")
    check(knowledge_ids(stack) == {"roughsurvey"}, "a pending draft escaped review")
    c.review(pending["repair"], "Specify a strict upper endpoint and quantify p and k.", decision="needs_revision")
    check(not c.hit("repair"), "ordinary revision surfaced in Atlas")
    for entry in ("oddomega", "pairrule"):
        c.review(pending[entry], "Accept only as a conditional implication.")
        matches(c.hit(entry), needs_recheck=False, invalidated_by=[], trust_state="reviewed")
    with ResidentAtlasClient(atlas_bin=stack.atlas, kb_roots=[stack.kb], include_ledger=False) as atlas:
        before = atlas.impact("squareedge")
        resident = atlas._proc
        matches(before, ok=True, impacted_count=2)
        check(all(not h["needs_recheck"] for h in before["impacted"]), "premature invalidation")
        # Use only the Host's reserved prefix, with no separate statement_false flag.
        c.review(
            pending["squareedge"], "STATEMENT_FALSE: 25 = 5*5 survives 2,3 but has Ω = 2.", decision="needs_revision"
        )
        bad = c.delivery(pending["squareedge"])
        check(bad["review_note"].startswith("STATEMENT_FALSE:"), "missing PM prefix")
        matches(atlas.refresh(), ok=True)
        after = atlas.impact("squareedge")
        check(atlas._proc is resident and resident.poll() is None, "Atlas process restarted")
        matches(after, ok=True, impacted_count=2, needs_recheck=True, invalidated_by=["squareedge"])
        check(
            {h["doc_id"]: h["relation"] for h in after["impacted"]}
            == {"oddomega": "depends_on", "pairrule": "derived_from"},
            "wrong impact graph",
        )
        for h in after["impacted"]:
            matches(h, needs_recheck=True, invalidated_by=["squareedge"])
            matches(c.hit(h["doc_id"]), needs_recheck=True, invalidated_by=["squareedge"])
            check(not c.hit(h["doc_id"], unconditional_only=True), "invalidated hit trusted")
        emit("impact", before=before, after=after)
    fresh(stack, "agent-b", "revise")
    revision = c.delivery(c.work("repair"))
    matches(revision, version=2, author_id="agent-b", review_status="pending")
    c.review(revision, "The strict inequality fixes the endpoint. Ready for Lean.")
    c.create(
        "wrongversion",
        sources=[dict(pointer(revision), version=1)],
        bench=LEAN,
        error="accepted_source_version_required",
    )
    return revision


def trusted_receipt(stack, delivery, source, *, expected_outcome="passed"):
    """Correlate the Host's actual v4 delivery and trusted L1 request (different hashes)."""
    delivery_id = uuid.UUID(delivery["delivery_id"])
    query = f"""
        SELECT json_build_object('status',verification_status,'state',dispatch_state,
            'delivery_sha',delivery_content_sha256,'source_sha',verifier_content_sha256,
            'id',verifier_request_id,'request',verifier_request_json::jsonb,
            'receipt',receipt_json,'outcome',outcome)
        FROM pm_delivery_verifications WHERE delivery_id='{delivery_id}'
    """

    def changed(state):
        row = json.loads(stack.sql(query))
        return row if row["state"] != state else None

    before = until(lambda: changed("pending_dispatch"), "Host L1 dispatch")
    matches(before, state="dispatched", status="unverified", receipt=None)
    run([stack.worker, "--service-once"], cwd=stack.root, env=stack.worker_env)
    row = until(lambda: changed("dispatched"), "Host signed L1 reconciliation")
    check(expected_outcome in ("passed", "failed"), "invalid expected outcome")
    passed = expected_outcome == "passed"
    matches(
        row,
        state="completed",
        status="verified" if passed else "unverified",
        outcome=expected_outcome,
        delivery_sha=delivery["content_sha256"],
        source_sha=digest(source),
    )
    request = row["request"]
    check(len(request) == 11 and request["request_id"], "incomplete L1 request")
    matches(
        request,
        schema_version=1,
        bench_id=LEAN,
        manifest_version=VERSIONS[LEAN],
        project_id=PROJECT,
        work_id=delivery["work_id"],
        work_version=delivery["version"],
        delivery_id=str(delivery_id),
        capability="lean4:l1",
        environment_id="lean436:l1",
        request_id=row["id"],
        content_sha256=digest(source),
    )
    receipt = row["receipt"]
    matches(
        receipt,
        **request,
        worker_id="relay-l1",
        trusted=True,
        outcome=expected_outcome,
        failure_class=None if passed else "proof_rejected",
    )
    check(receipt["epoch"] > 0 and receipt["attempt"] > 0 and receipt["lease_id"], "missing worker lease")
    emit(
        "trusted L1",
        **request,
        delivery_sha256=row["delivery_sha"],
        worker_ms=row["receipt"]["elapsed_ms"],
        outcome=row["outcome"],
        verification_status=row["status"],
    )


def guard_args(work, delivery):
    return {
        "project_id": PROJECT,
        "work_id": work["work_id"],
        "bench_id": work["bench_id"],
        "work_version": work["work_version"],
        "manifest_version": work["manifest_version"],
        "lease_epoch": work["lease_epoch"],
        "delivery_id": delivery["delivery_id"],
        "evidence_level": delivery["evidence_level"],
        "kind": work["kind"],
        "ttl_secs": 120,
        "content_sha256": delivery["content_sha256"],
        "guard_id": str(uuid.uuid4()),
    }


def verify_leaf(stack, c, name):
    fresh(stack, "agent-d", name)
    work = c.work(name)
    delivery = c.delivery(work)
    matches(delivery, verification_status="unverified", review_status="pending", author_id="agent-d", kind="leaf_proof")
    doc = json.loads(delivery["content"])
    source = lean_source(work["spec"]["frozen_statement"], doc["proof_body"])
    check(doc["extra"]["artifacts"][name + "/original.lean"] == source, "frozen theorem drift")
    check(not c.hit(name), "unreviewed Lean draft is visible")
    trusted_receipt(stack, delivery, source)
    matches(c.delivery(work), verification_status="verified", review_status="pending")
    check(name not in knowledge_ids(stack), "L1 alone must not publish")
    guard = guard_args(work, delivery)
    with refused(409, "dispatch_target_not_current"):
        stack.admin.acquire_dispatch_guard(**guard)
    # C independently checks the exact Host-assembled source, without trusting D's JSON.
    receipt = c.call("lean_verify", source=source, declaration="roughSquare")
    check_kernel(receipt, "roughSquare")
    receipt.pop("command")
    receipt["source_sha256"] = digest(source)
    promoted = c.review(delivery, "Independent replay of the frozen strict bound.", lean=receipt)
    # The promotion performs its own kernel run. Its measured duration can differ.
    checked = promoted["review"]["lean_receipt"]
    check_kernel(checked, "roughSquare")
    matches(
        checked,
        **pointer(delivery),
        content_sha256=delivery["content_sha256"],
        source_sha256=receipt["source_sha256"],
        axioms=receipt["axioms"],
    )
    matches(c.hit(name, unconditional_only=True), trust_state="verified", needs_recheck=False)
    return work, delivery


def guard_checks(stack, work, delivery):
    admin = stack.admin
    guard = guard_args(work, delivery)
    release = (PROJECT, work["work_id"], guard["guard_id"])
    with refused(409, "dispatch_target_not_current"):
        admin.acquire_dispatch_guard(**dict(guard, content_sha256=digest("other bytes")))
    first = admin.acquire_dispatch_guard(**guard)
    matches(first, active=True, guard_id=guard["guard_id"])
    check(first["expires_at"] and first == admin.acquire_dispatch_guard(**guard), "guard replay drift")
    matches(
        admin.get_work(PROJECT, work["work_id"])["active_dispatch_guard"],
        guard_id=guard["guard_id"],
        delivery_id=delivery["delivery_id"],
        expires_at=first["expires_at"],
    )
    with refused(409, "dispatch_guard_active"):
        admin.bind_bench(project_id=PROJECT, bench_id=LEAN, expected_revision=1, enabled=False)
    matches(admin.release_dispatch_guard(*release), active=False, guard_id=guard["guard_id"])
    matches(admin.release_dispatch_guard(*release), active=False)
    matches(admin.get_work(PROJECT, work["work_id"]), active_dispatch_guard=None)
    with refused(409, "dispatch_guard_id_reused"):
        admin.acquire_dispatch_guard(**guard)
    early = str(uuid.uuid4())
    matches(admin.release_dispatch_guard(PROJECT, work["work_id"], early), active=False)
    with refused(409, "dispatch_guard_id_released"):
        admin.acquire_dispatch_guard(**dict(guard, guard_id=early))
    emit("guard", active_replay=True, pause_blocked=True, release_replay=True, tombstone=True)


def pause(stack, c, bench, waiting):
    stack.bind(bench, 1, False)
    stack.bindings(paused=bench)
    c.create("blocked-" + waiting, bench=bench, error="bench_paused")
    c.claim(waiting, error="bench_paused")
    matches(c.work(waiting), status="OPEN", lease_epoch=0, enabled=False)
    check(
        waiting not in {w["work_id"] for w in stack.admin.list_work(PROJECT, claimable=True)["items"]},
        "paused work is still claimable",
    )


def cross_bench(stack, c, revised):
    c.create("backlink", source=pointer(revised))
    pause(stack, c, RESEARCH, "backlink")
    work, delivery = verify_leaf(stack, c, "leaf")
    guard_checks(stack, work, delivery)
    stack.bindings(paused=RESEARCH)
    stack.bind(RESEARCH, 2)
    stack.bindings()
    # The standing job must recover with its original manifest and lease epoch.
    c.create("replayleaf", bench=LEAN, spec=work["spec"], sources=list(map(pointer, work["sources"])))
    pause(stack, c, LEAN, "replayleaf")
    with Agent("agent-b", stack.actor_env("agent-b")) as b:
        b.create("merge", sources=[pointer(delivery), pointer(revised)])
        for name, finding in [
            ("backlink", "Strict bound recovered after research resumed."),
            ("merge", "The Lean leaf proves the strict square exclusion only."),
        ]:
            rec = b.submit(b.claim(name), name, finding, derived_from=["strictwindow"])
            matches(rec, lease_epoch=1, manifest_version=VERSIONS[RESEARCH])
            c.review(c.delivery(rec), "Checked source versions and scope.")
    stack.bind(LEAN, 2)
    stack.bindings()
    verify_leaf(stack, c, "replayleaf")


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
