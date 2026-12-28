"""Standard-library-only observability helpers for M4 relay seals."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_tokens", "total_tokens", "telemetry_source")


def normalize_token_telemetry(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != set(TOKEN_FIELDS):
        raise ValueError("token_telemetry requires five fields")
    if any(type(value[k]) is not int or value[k] < 0 for k in TOKEN_FIELDS[:4]):
        raise ValueError("invalid token telemetry counts")
    if value["total_tokens"] != value["input_tokens"] + value["output_tokens"]:
        raise ValueError("total_tokens mismatch")
    if value["cached_tokens"] > value["input_tokens"]:
        raise ValueError("cached_tokens exceeds input_tokens")
    if not isinstance(value["telemetry_source"], str) or not value["telemetry_source"].strip():
        raise ValueError("telemetry_source must be nonempty")
    return dict(value)


def token_telemetry_coverage(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(rows)
    reported = [row for row in rows if row.get("token_telemetry") is not None]
    return {"reported": len(reported), "total": len(rows),
            "coverage": len(reported) / len(rows) if rows else None,
            "missing_batons": [row.get("baton_id") for row in rows if row.get("token_telemetry") is None]}


def blocked_heartbeat_alert(phase: Any = None, *, heartbeat: dict[str, Any] | None = None) -> dict[str, Any]:
    if heartbeat is not None:
        if not isinstance(heartbeat, dict):
            raise ValueError("heartbeat must be an object")
        phase = heartbeat.get("phase", heartbeat.get("heartbeat_phase", phase))
    if phase is not None and (not isinstance(phase, str) or not phase.strip()):
        raise ValueError("heartbeat phase must be nonempty")
    blocked = phase == "blocked"
    return {"alert": blocked, "phase": phase, "severity": "critical" if blocked else "none",
            "code": "heartbeat_blocked" if blocked else None}


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid telemetry JSONL line {number}") from exc
        if not isinstance(item, dict):
            raise ValueError("telemetry record must be an object")
        rows.append(item)
    return rows


def atlas_query_contribution(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(rows)
    queries = [q for row in rows for q in (row.get("atlas_queries") or [])]
    hit_ids = set().union(*(set(q.get("hit_card_ids", [])) for q in queries)) if queries else set()
    later_sources = set().union(*(set(s.get("id") for s in row.get("sources", [])) for row in rows[1:])) if len(rows) > 1 else set()
    zero = sum(not q.get("hit_card_ids") for q in queries)
    overlap = hit_ids & later_sources
    return {"query_count": len(queries), "zero_hit_count": zero,
            "zero_hit_rate": zero / len(queries) if queries else None,
            "hit_card_ids": sorted(hit_ids), "hit_count": sum(q.get("hit_count", len(q.get("hit_card_ids", []))) for q in queries),
            "downstream_source_overlap_count": len(overlap),
            "downstream_source_overlap_rate": len(overlap) / len(hit_ids) if hit_ids else None}
