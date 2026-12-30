"""MCP agent sessions, Host rejections and lost-acknowledgement simulation."""

from __future__ import annotations

import http.client
import http.server
import json
import select
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import client as bridge

from .common import (
    CLI, LEAN, LOOPBACK, PROJECT, RESEARCH, VERSIONS,
    check, digest, emit, matches, read, stop,
)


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
