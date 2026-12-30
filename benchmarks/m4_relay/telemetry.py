"""Standard-library-only observability helpers for M4 relay seals."""

from __future__ import annotations

import json
import math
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
        _validate_atlas_query_event(item, number)
        rows.append(item)
    return rows


def _validate_atlas_query_event(item: dict[str, Any], location: Any = "record") -> dict[str, Any]:
    required = ("event", "timestamp", "baton_id", "arm", "role", "query", "filters",
                "hit_card_ids", "hit_count", "duration_ms", "ok")
    missing = [key for key in required if key not in item]
    if missing:
        raise ValueError(f"atlas_query telemetry {location} missing fields {missing}")
    if item["event"] != "atlas_query":
        raise ValueError(f"atlas_query telemetry {location} has unknown event")
    if not isinstance(item["timestamp"], str) or not item["timestamp"].strip():
        raise ValueError(f"atlas_query telemetry {location} has invalid timestamp")
    for key in ("baton_id", "arm", "role"):
        if item[key] is not None and not isinstance(item[key], str):
            raise ValueError(f"atlas_query telemetry {location} has invalid {key}")
    if not isinstance(item["query"], str) or not item["query"].strip():
        raise ValueError(f"atlas_query telemetry {location} has invalid query")
    if not isinstance(item["filters"], dict):
        raise ValueError(f"atlas_query telemetry {location} has invalid filters")
    ids = item["hit_card_ids"]
    if not isinstance(ids, list) or any(not isinstance(value, str) or not value for value in ids):
        raise ValueError(f"atlas_query telemetry {location} hit_card_ids must be list[str]")
    count = item["hit_count"]
    if type(count) is not int or count < 0 or count != len(ids):
        raise ValueError(f"atlas_query telemetry {location} hit_count must equal list length")
    duration = item["duration_ms"]
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
        raise ValueError(f"atlas_query telemetry {location} has invalid duration_ms")
    if type(item["ok"]) is not bool:
        raise ValueError(f"atlas_query telemetry {location} has invalid ok")
    return item


def _validate_query_summary(query: Any, location: Any) -> tuple[list[str], int]:
    if not isinstance(query, dict):
        raise ValueError(f"atlas query summary {location} must be an object")
    ids = query.get("hit_card_ids", [])
    if not isinstance(ids, list) or any(not isinstance(value, str) or not value for value in ids):
        raise ValueError(f"atlas query summary {location} hit_card_ids must be list[str]")
    count = query.get("hit_count", len(ids))
    if type(count) is not int or count < 0 or count != len(ids):
        raise ValueError(f"atlas query summary {location} hit_count must equal list length")
    return ids, count


from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


def _parse_optional_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip() or not raw.endswith("Z"):
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def atlas_query_contribution(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(rows)
    queries: list[tuple[list[str], int]] = []
    # 记录每个命中卡片出现过的 (查询行索引, 查询时间戳)，用于因果序检验。
    hit_events: dict[str, list[tuple[int, datetime | None]]] = {}
    for row_index, row in enumerate(rows):
        raw_queries = row.get("atlas_queries") or []
        if not isinstance(raw_queries, list):
            raise ValueError(f"atlas_queries for row {row_index} must be a list")
        for query in raw_queries:
            ids, count = _validate_query_summary(query, f"row {row_index}")
            queries.append((ids, count))
            q_ts = _parse_optional_ts(query.get("timestamp"))
            for card_id in ids:
                hit_events.setdefault(card_id, []).append((row_index, q_ts))
    hit_ids = set(hit_events)
    causal_overlap: set[str] = set()
    non_causal_overlap: set[str] = set()
    for row_index, row in enumerate(rows[1:], 1):
        sources = row.get("sources", [])
        if not isinstance(sources, list):
            raise ValueError(f"sources for row {row_index} must be a list")
        r_finish = _parse_optional_ts(row.get("finished_at"))
        for source in sources:
            if not isinstance(source, dict):
                raise ValueError(f"source for row {row_index} must be an object")
            sid = source.get("id")
            if sid is None:
                continue
            if not isinstance(sid, str):
                raise ValueError(f"source id for row {row_index} must be text")
            if sid not in hit_events:
                continue
            # 因果序检验：必须存在查询行索引 <= 引用行索引，且双方均有时间戳时 query_ts <= finished_at。
            if any(
                q_idx <= row_index and (q_ts is None or r_finish is None or q_ts <= r_finish)
                for q_idx, q_ts in hit_events[sid]
            ):
                causal_overlap.add(sid)
            else:
                non_causal_overlap.add(sid)
    non_causal_only = non_causal_overlap - causal_overlap
    zero = sum(not ids for ids, _ in queries)
    return {"query_count": len(queries), "zero_hit_count": zero,
            "zero_hit_rate": zero / len(queries) if queries else None,
            "hit_card_ids": sorted(hit_ids), "hit_count": sum(count for _, count in queries),
            "downstream_source_overlap_count": len(causal_overlap),
            "downstream_source_overlap_rate": len(causal_overlap) / len(hit_ids) if hit_ids else None,
            "non_causal_overlap_count": len(non_causal_only)}
