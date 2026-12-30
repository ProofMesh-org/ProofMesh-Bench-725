"""Disposable knowledge repositories and HTTP requests for gateway tests."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _make_kb_repo(base: Path) -> Path:
    for rel in (
        "blackboard",
        "tools",
        "kb/v3/lemmas",
        "kb/v3/routes",
        "kb/v3/barriers",
        "kb/v3/counterexamples",
        "kb/v3/handoffs",
        "kb/v3/_drafts",
    ):
        (base / rel).mkdir(parents=True, exist_ok=True)
    (base / "kb/v3/lemmas/lem-base.json").write_text(
        json.dumps(
            {
                "entry_id": "lem-base",
                "title": "基础引理",
                "trust_state": "reviewed",
                "depends_on": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (base / "kb/v3/routes/route-dep.json").write_text(
        json.dumps(
            {
                "entry_id": "route-dep",
                "title": "依赖基础引理的路线",
                "trust_state": "reviewed",
                "depends_on": ["lem-base"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (base / "blackboard/state.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    (base / "blackboard/bounties.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "bounties": [
                    {
                        "id": "bty-race-1",
                        "title": "并发抢单测试悬赏",
                        "role": "explorer",
                        "priority": "P0",
                        "status": "open",
                        "claimed_by": None,
                    },
                    {
                        "id": "bty-exp-1",
                        "title": "过期租约测试悬赏",
                        "role": "refuter",
                        "priority": "P1",
                        "status": "claimed",
                        "claimed_by": "ghost-agent",
                        "claimed_role": "refuter",
                        "claimed_at": "2020-01-01T00:00:00Z",
                        "lease_expires_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (base / "tools/registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
    return base


def _http_json(url: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        with exc:
            raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(raw) if raw.startswith("{") else {"raw": raw}
