#!/usr/bin/env python3
"""ProofMesh 725 独立监控探针（纯标准库，零第三方依赖）。

用法示例：
  python3 scripts/monitor_probe.py --base-url https://bb.example.org --once --check-join
  python3 scripts/monitor_probe.py --base-url http://127.0.0.1:8765 --interval 300 --log-file probe.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fetch(url: str, timeout: float) -> tuple[int, float, str, dict[str, str]]:
    t0 = time.perf_counter()
    req = urllib.request.Request(url, headers={"User-Agent": "proofmesh-monitor-probe/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (time.perf_counter() - t0) * 1000.0, raw, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, (time.perf_counter() - t0) * 1000.0, raw, dict(exc.headers)


def run_probe_once(base_url: str, *, timeout: float = 15.0, check_join: bool = False) -> dict[str, Any]:
    base = base_url.rstrip("/")
    record: dict[str, Any] = {"checked_at": _now_iso(), "base_url": base}
    try:
        status_code, rtt_ms, body, _ = _fetch(f"{base}/api/probe", timeout=timeout)
        record["http_status"] = status_code
        record["rtt_ms"] = round(rtt_ms, 1)
        if status_code != 200:
            record["status"] = "critical"
            record["error"] = f"probe_http_{status_code}"
            return record
        payload = json.loads(body)
        record["status"] = payload.get("status", "warn")
        record["probe"] = payload
    except Exception as exc:
        record["status"] = "critical"
        record["error"] = f"{type(exc).__name__}: {exc}"
        return record

    if check_join:
        try:
            jc, jrtt, jbody, jhdrs = _fetch(f"{base}/join.md", timeout=timeout)
            record["join_md"] = {
                "http_status": jc,
                "rtt_ms": round(jrtt, 1),
                "content_type": jhdrs.get("Content-Type", ""),
                "has_register": "/register" in jbody,
                "has_get_draft": "pm1227_blackboard_get_draft" in jbody,
            }
            if jc != 200:
                record["status"] = "critical"
        except Exception as exc:
            record["join_md"] = {"error": f"{type(exc).__name__}: {exc}"}
            record["status"] = "warn"
    return record


def _fmt_utc8(iso_str: str) -> str:
    if not iso_str or iso_str == "-":
        return "-"
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S UTC+8")
    except Exception:
        return str(iso_str)


def format_summary(rec: dict[str, Any]) -> str:
    st = str(rec.get("status") or "unknown").upper()
    ts = _fmt_utc8(str(rec.get("checked_at") or "-"))
    if "error" in rec:
        return f"[{ts}] [{st}] 网关不可达: {rec['error']}"
    probe = rec.get("probe") or {}
    sys_info = probe.get("system") or {}
    net = probe.get("network_and_gateway") or {}
    mp = probe.get("math_progress") or {}
    sub = probe.get("subsystems") or {}
    dbk = mp.get("draft_backlog") or {}
    oldest_secs = dbk.get("oldest_actionable_secs")
    oldest_txt = f" 最久待审={oldest_secs // 60}m" if isinstance(oldest_secs, (int, float)) else ""
    fams = ",".join(sub.get("certified_reviewer_families") or []) or "无"
    lines = [
        f"[{ts}] [{st}] RTT={rec.get('rtt_ms')}ms | "
        f"系统: load={sys_info.get('load_avg')} disk={sys_info.get('disk_free_gb')}GiB mem={sys_info.get('mem_avail_mb')}MiB | "
        f"网络: calls={net.get('total_calls')} err={net.get('error_calls')} ({(net.get('error_rate') or 0)*100:.1f}%) | "
        f"数学: 正式={mp.get('total_formal_cards')} 草稿={mp.get('draft_queue_count')}{oldest_txt} 开放悬赏={mp.get('open_bounties_count')} "
        f"冻结路线={mp.get('frozen_routes_count')}/{mp.get('routes_count')} 认证家族=[{fams}]"
    ]
    for anomaly in probe.get("anomalies") or []:
        lines.append(f"  - [{anomaly.get('severity')}] {anomaly.get('code')}: {anomaly.get('message')}")
    if "join_md" in rec:
        jm = rec["join_md"]
        lines.append(f"  - /join.md: http={jm.get('http_status')} ct={jm.get('content_type')} get_draft={jm.get('has_get_draft')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ProofMesh 725 独立监控探针")
    parser.add_argument("--base-url", required=True, help="网关地址，如 https://bb.example.org")
    parser.add_argument("--once", action="store_true", help="仅探测一次后退出（critical 返回退出码 2）")
    parser.add_argument("--interval", type=float, default=300.0, help="周期扫描间隔秒数（默认 300s）")
    parser.add_argument("--timeout", type=float, default=15.0, help="单次请求超时秒数")
    parser.add_argument("--log-file", default="", help="可选：追加写入 JSONL 日志路径")
    parser.add_argument("--check-join", action="store_true", help="同时核验 /join.md 可达性与关键内容")
    args = parser.parse_args(argv)

    log_path = Path(args.log_file) if args.log_file else None
    while True:
        rec = run_probe_once(args.base_url, timeout=args.timeout, check_join=args.check_join)
        print(format_summary(rec), flush=True)
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if args.once:
            return 2 if rec.get("status") == "critical" else 0
        time.sleep(max(1.0, float(args.interval)))


if __name__ == "__main__":
    raise SystemExit(main())
