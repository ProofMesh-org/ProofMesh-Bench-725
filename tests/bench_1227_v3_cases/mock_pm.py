"""In-memory ProofMesh v4 project state and HTTP handler."""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

from .support import pm_bridge


class _MockPMV4State:
    """严格模拟 ProofMesh `/api/v4/projects` 状态机（含双台并存与扇出/合并）。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.projects: dict[str, dict] = {}
        self.benches: dict[tuple[str, str], dict] = {}
        self.works: dict[tuple[str, str], dict] = {}
        self.deliveries: dict[tuple[str, str], dict] = {}
        self.req_index: dict[tuple[str, str, str, str], tuple[dict, dict]] = {}
        self.knowledge: dict[tuple[str, str], dict] = {}
        self.guards: dict[tuple[str, str, str], dict] = {}
        self.del_seq = 0


def _make_v4_handler(state: _MockPMV4State):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _actor(self) -> str:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer tok-"):
                return auth[len("Bearer tok-"):]
            return "anon"

        def _send(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            qs = parse_qs(parsed.query)
            if parts[:3] != ["api", "v4", "projects"]:
                self._send(404, {"error": "project_route_not_found"})
                return
            rest = parts[3:]
            with state.lock:
                if not rest:
                    self._send(200, {"items": list(state.projects.values()), "next_after": None})
                    return
                pid = rest[0]
                if pid not in state.projects:
                    self._send(404, {"error": "project_resource_not_found"})
                    return
                if len(rest) == 1:
                    benches = [b for (p, _), b in state.benches.items() if p == pid]
                    self._send(200, {**state.projects[pid], "benches": benches})
                    return
                if len(rest) == 2 and rest[1] == "work":
                    claimable = qs.get("claimable", ["false"])[0] == "true"
                    items = [w for (p, _), w in state.works.items() if p == pid]
                    if claimable:
                        items = [w for w in items if w["status"] == "OPEN"]
                    self._send(200, {"items": sorted(items, key=lambda x: x["work_id"]), "next_after": None})
                    return
                if len(rest) == 3 and rest[1] == "work":
                    w = state.works.get((pid, rest[2]))
                    if w is None:
                        self._send(404, {"error": "project_resource_not_found"})
                    else:
                        self._send(200, w)
                    return
                if len(rest) == 2 and rest[1] == "deliveries":
                    pending = qs.get("pending", ["false"])[0] == "true"
                    items = [d for (p, _), d in state.deliveries.items() if p == pid]
                    if pending:
                        items = [d for d in items if d["review_status"] == "pending"]
                    self._send(200, {"items": items, "next_after": None})
                    return
                if len(rest) == 3 and rest[1] == "deliveries":
                    d = state.deliveries.get((pid, rest[2]))
                    if d is None:
                        self._send(404, {"error": "project_resource_not_found"})
                    else:
                        self._send(200, d)
                    return
                if len(rest) == 2 and rest[1] == "knowledge":
                    items = [k for (p, _), k in state.knowledge.items() if p == pid]
                    kind = qs.get("kind", [None])[0]
                    tag = qs.get("tag", [None])[0]
                    q = qs.get("q", [None])[0]
                    if kind:
                        items = [k for k in items if k["kind"] == kind]
                    if tag:
                        items = [k for k in items if tag in k["tags"]]
                    if q:
                        ql = q.lower()
                        items = [k for k in items if ql in (k["title"] + " " + k["content"]).lower()]
                    self._send(200, {"items": items, "next_after": None})
                    return
                if len(rest) == 3 and rest[1] == "knowledge":
                    k = state.knowledge.get((pid, rest[2]))
                    if k is None:
                        self._send(404, {"error": "project_resource_not_found"})
                    else:
                        self._send(200, k)
                    return
                self._send(404, {"error": "project_route_not_found"})

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) == 6 and parts[:3] == ["api", "v4", "projects"] and parts[4] == "benches":
                pid, bid = parts[3], parts[5]
                body = self._read_json()
                with state.lock:
                    if pid not in state.projects:
                        self._send(404, {"error": "project_resource_not_found"})
                        return
                    cur = state.benches.get((pid, bid))
                    cur_rev = cur["revision"] if cur else 0
                    if body["expected_revision"] != cur_rev:
                        self._send(409, {"error": "binding_revision_changed"})
                        return
                    manifest = body.get("manifest") if body.get("manifest") is not None else (cur["manifest"] if cur else None)
                    if manifest is None:
                        self._send(400, {"error": "invalid_project_request"})
                        return
                    pm_bridge.validate_bench_manifest(manifest, bid)
                    rec = {
                        "project_id": pid,
                        "bench_id": bid,
                        "revision": cur_rev + 1,
                        "enabled": body["enabled"],
                        "manifest_version": manifest["version"],
                        "manifest": manifest,
                    }
                    state.benches[(pid, bid)] = rec
                    self._send(
                        200,
                        {
                            "project_id": pid,
                            "bench_id": bid,
                            "revision": rec["revision"],
                            "enabled": rec["enabled"],
                            "manifest_version": rec["manifest_version"],
                        },
                    )
                    return
            self._send(404, {"error": "project_route_not_found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            if parts[:3] != ["api", "v4", "projects"]:
                self._send(404, {"error": "project_route_not_found"})
                return
            rest = parts[3:]
            actor = self._actor()
            body = self._read_json()

            with state.lock:
                # 创建项目
                if not rest:
                    pid = body["project_id"]
                    state.projects[pid] = {
                        "project_id": pid,
                        "title": body["title"],
                        "owner_id": actor,
                        "visibility": body.get("visibility", "private"),
                    }
                    self._send(200, state.projects[pid])
                    return

                pid = rest[0]
                if pid not in state.projects:
                    self._send(404, {"error": "project_resource_not_found"})
                    return

                # 建工单
                if len(rest) == 2 and rest[1] == "work":
                    bid = body["bench_id"]
                    bench = state.benches.get((pid, bid))
                    if bench is None or not bench["enabled"]:
                        self._send(409, {"error": "bench_paused"})
                        return
                    if body["kind"] not in bench["manifest"]["work_kinds"]:
                        self._send(409, {"error": "unsupported_work_kind"})
                        return
                    sources = [body["source"]] if body.get("source") else list(body.get("sources") or [])
                    for src in sources:
                        d = state.deliveries.get((pid, src["delivery_id"]))
                        if d is None or d["version"] != src["version"] or d["review_status"] != "accepted":
                            self._send(409, {"error": "accepted_source_version_required"})
                            return
                    wid = body["work_id"]
                    rec = {
                        "project_id": pid,
                        "work_id": wid,
                        "bench_id": bid,
                        "manifest_version": body["manifest_version"],
                        "kind": body["kind"],
                        "title": body["title"],
                        "spec": body["spec"],
                        "status": "OPEN",
                        "work_version": 1,
                        "lease_epoch": 0,
                        "source": sources[0] if sources else None,
                        "sources": sources,
                        "verification_status": "unverified",
                    }
                    state.works[(pid, wid)] = rec
                    self._send(
                        200,
                        {
                            "project_id": pid,
                            "work_id": wid,
                            "bench_id": bid,
                            "manifest_version": rec["manifest_version"],
                            "source": rec["source"],
                            "sources": sources,
                        },
                    )
                    return

                # 认领
                if len(rest) == 4 and rest[1] == "work" and rest[3] == "claim":
                    wid = rest[2]
                    w = state.works.get((pid, wid))
                    if w is None:
                        self._send(404, {"error": "project_resource_not_found"})
                        return
                    if w["work_version"] != body["work_version"] or w["lease_epoch"] != body["expected_epoch"]:
                        self._send(409, {"error": "stale_work_or_lease"})
                        return
                    w["status"] = "LEASED"
                    w["lease_epoch"] += 1
                    w["holder_id"] = actor
                    self._send(
                        200,
                        {
                            "project_id": pid,
                            "work_id": wid,
                            "bench_id": w["bench_id"],
                            "manifest_version": w["manifest_version"],
                            "work_version": w["work_version"],
                            "holder_id": actor,
                            "lease_epoch": w["lease_epoch"],
                            "expires_at": "2099-01-01T00:00:00Z",
                        },
                    )
                    return

                # 交付
                if len(rest) == 4 and rest[1] == "work" and rest[3] == "deliveries":
                    wid = rest[2]
                    w = state.works.get((pid, wid))
                    if w is None:
                        self._send(404, {"error": "project_resource_not_found"})
                        return
                    bench = state.benches[(pid, w["bench_id"])]
                    if body["kind"] not in bench["manifest"]["delivery_kinds"]:
                        self._send(409, {"error": "unsupported_delivery_kind"})
                        return
                    rkey = (pid, wid, actor, body["request_id"])
                    if rkey in state.req_index:
                        old_body, old_receipt = state.req_index[rkey]
                        if old_body != body:
                            self._send(409, {"error": "request_id_conflict"})
                        else:
                            self._send(200, old_receipt)
                        return
                    if w["work_version"] != body["work_version"] or w["lease_epoch"] != body["lease_epoch"]:
                        self._send(409, {"error": "stale_work_or_lease"})
                        return
                    state.del_seq += 1
                    did = f"del-{state.del_seq}"
                    sha = hashlib.sha256(body["content"].encode("utf-8")).hexdigest()
                    receipt = {
                        "project_id": pid,
                        "work_id": wid,
                        "bench_id": w["bench_id"],
                        "manifest_version": w["manifest_version"],
                        "work_version": w["work_version"],
                        "lease_epoch": w["lease_epoch"],
                        "request_id": body["request_id"],
                        "author_id": actor,
                        "delivery_id": did,
                        "version": w["work_version"],
                        "content_sha256": sha,
                    }
                    state.deliveries[(pid, did)] = {
                        **receipt,
                        "kind": body["kind"],
                        "evidence_level": body["evidence_level"],
                        "content": body["content"],
                        "review_status": "pending",
                        "review_failure_class": None,
                        "verification_status": "unverified",
                    }
                    state.req_index[rkey] = (body, receipt)
                    w["status"] = "SUBMITTED"
                    self._send(200, receipt)
                    return

                # 复核
                if len(rest) == 4 and rest[1] == "deliveries" and rest[3] == "review":
                    did = rest[2]
                    d = state.deliveries.get((pid, did))
                    if d is None:
                        self._send(404, {"error": "project_resource_not_found"})
                        return
                    if actor == d["author_id"]:
                        self._send(403, {"error": "self_review_forbidden"})
                        return
                    d["review_status"] = body["decision"]
                    d["reviewer_id"] = actor
                    d["review_note"] = body["note"]
                    if body["decision"] == "needs_revision" and (
                        body["note"] == "STATEMENT_FALSE" or body["note"].startswith("STATEMENT_FALSE:")
                    ):
                        d["review_failure_class"] = "STATEMENT_FALSE"
                    w = state.works[(pid, d["work_id"])]
                    if body["decision"] == "accepted":
                        w["status"] = "ACCEPTED"
                    else:
                        w["status"] = "OPEN"
                        w["work_version"] += 1
                    self._send(
                        200,
                        {
                            "delivery_id": did,
                            "version": d["version"],
                            "review_status": d["review_status"],
                            "review_failure_class": d["review_failure_class"],
                            "reviewer_id": actor,
                        },
                    )
                    return

                # 知识库写入
                if len(rest) == 2 and rest[1] == "knowledge":
                    eid = body["entry_id"]
                    rec = {
                        "project_id": pid,
                        "entry_id": eid,
                        "kind": body["kind"],
                        "title": body["title"],
                        "content": body["content"],
                        "tags": body.get("tags", []),
                        "metadata": body.get("metadata", {}),
                        "created_by": actor,
                    }
                    prev = state.knowledge.get((pid, eid))
                    if prev is not None and prev != rec:
                        self._send(409, {"error": "knowledge_entry_conflict"})
                        return
                    state.knowledge[(pid, eid)] = rec
                    self._send(200, rec)
                    return

                # 派发守卫（迁移 0031）
                if len(rest) == 4 and rest[1] == "work" and rest[3] == "dispatch-guard":
                    key = (pid, rest[2], body["guard_id"])
                    prev = state.guards.get(key)
                    if prev is not None and prev != body:
                        self._send(409, {"error": "guard_conflict"})
                        return
                    state.guards[key] = body
                    self._send(200, {"guard_id": body["guard_id"], "active": True})
                    return

                if len(rest) == 5 and rest[1] == "work" and rest[3] == "dispatch-guard" and rest[4] == "release":
                    key = (pid, rest[2], body["guard_id"])
                    state.guards.pop(key, None)
                    self._send(200, {"guard_id": body["guard_id"], "active": False})
                    return

            self._send(404, {"error": "project_route_not_found"})

    return Handler
