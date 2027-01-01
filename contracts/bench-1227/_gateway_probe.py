"""Built-in cross-platform monitoring probe for ProofMesh 725 gateway."""

from __future__ import annotations

import os
import platform
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from _blackboard_common import _is_single_review_mode
from _gateway_sync import public_sync_status
from _risk_audit import scan_kb_risk


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_memory_mb() -> tuple[float | None, float | None]:
    """Read MemTotal / MemAvailable on Linux /proc/meminfo without third-party deps."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None, None
    total_kb: float | None = None
    avail_kb: float | None = None
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = float(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = float(line.split()[1])
    except Exception:
        return None, None
    return (
        round(total_kb / 1024.0, 1) if total_kb is not None else None,
        round(avail_kb / 1024.0, 1) if avail_kb is not None else None,
    )


def _read_load_avg() -> list[float] | None:
    if hasattr(os, "getloadavg"):
        try:
            a, b, c = os.getloadavg()
            return [round(a, 2), round(b, 2), round(c, 2)]
        except OSError:
            return None
    return None


def _read_disk_gb(target: Path) -> tuple[float | None, float | None]:
    try:
        usage = shutil.disk_usage(str(target))
        gib = 1024.0 ** 3
        return round(usage.free / gib, 2), round(usage.total / gib, 2)
    except OSError:
        return None, None


def _count_double_review_bounties(bb: Any) -> int:
    if bb is None:
        return 0
    try:
        bdoc = bb._read_json(bb._bounties_path(), {"bounties": []})
        return sum(
            1
            for b in (bdoc.get("bounties") or [])
            if isinstance(b, dict) and b.get("status") != "completed" and b.get("requires_double_review")
        )
    except Exception:
        return 0


def build_probe_snapshot(gw: Any) -> dict[str, Any]:
    """Assemble system, subsystem, network/gateway, math progress and anomaly signals."""
    app = gw.app
    bb = app.blackboard
    ov = bb.overview(max_items=30) if bb is not None else {}
    tel = app.telemetry.summary(health_only=True)
    sync_status = public_sync_status(gw.git_sync.status()) if gw.git_sync is not None else {"enabled": False}
    certified_fams = gw.auth.certified_reviewer_families() if hasattr(gw.auth, "certified_reviewer_families") else []
    double_review_cnt = _count_double_review_bounties(bb)
    review_mode = "single" if (_is_single_review_mode() or double_review_cnt == 0) else "double"
    risk_summary: dict[str, Any] = {
        "high_risk_count": 0,
        "medium_risk_count": 0,
        "collusion_pair_count": 0,
        "stale_recheck_count": 0,
        "unconditional_unverified_count": 0,
        "high_risk_pending_count": 0,
        "high_risk_resolved_count": 0,
        "collusion_pending_count": 0,
        "collusion_resolved_count": 0,
        "pending_total": 0,
        "resolved_total": 0,
    }
    if bb is not None:
        try:
            rrep = scan_kb_risk(bb.root, sample_size=5)
            tc = rrep.get("tier_counts") or {}
            rs = rrep.get("resolution_summary") or {}
            high_cnt = int(tc.get("high", 0))
            col_cnt = len(rrep.get("collusion_pairs") or [])
            high_pend = int(rs.get("high_risk_pending", high_cnt))
            high_res = int(rs.get("high_risk_resolved", 0))
            col_pend = int(rs.get("collusion_pending", col_cnt))
            col_res = int(rs.get("collusion_resolved", 0))
            risk_summary = {
                "high_risk_count": high_cnt,
                "medium_risk_count": int(tc.get("medium", 0)),
                "collusion_pair_count": col_cnt,
                "stale_recheck_count": len(rrep.get("stale_recheck_ids") or []),
                "unconditional_unverified_count": len(rrep.get("unconditional_unverified_ids") or []),
                "high_risk_pending_count": high_pend,
                "high_risk_resolved_count": high_res,
                "collusion_pending_count": col_pend,
                "collusion_resolved_count": col_res,
                "pending_total": int(rs.get("total_pending", high_pend + col_pend)),
                "resolved_total": int(rs.get("total_resolved", high_res + col_res)),
            }
        except Exception:
            pass

    disk_target = bb.root if bb is not None else Path.cwd()
    disk_free_gb, disk_total_gb = _read_disk_gb(disk_target)
    mem_total_mb, mem_avail_mb = _read_memory_mb()
    lean_bin = shutil.which("lean") or shutil.which("elan")

    routes_all = (bb.routes_overview().get("routes") if bb is not None else []) or []
    frozen_cnt = sum(1 for r in routes_all if isinstance(r, dict) and r.get("status") == "frozen")

    subsystems = {
        "auth_enabled": bool(gw.auth.enabled),
        "registration_enabled": bool(gw.registration_passkey and gw.auth.token_file is not None),
        "blackboard_enabled": bb is not None,
        "atlas_enabled": app.atlas_client is not None,
        "extensions_enabled": bool(app.extension_registry.enabled),
        "channel_plugin_loaded": bool(app.extension_registry.has_tool("ext_blackboard_post_channel")),
        "git_sync_enabled": bool(sync_status.get("enabled")),
        "lean_available": bool(lean_bin),
        "certified_reviewer_families": certified_fams,
        "double_review_bounties_count": double_review_cnt,
        "review_mode": review_mode,
    }

    system = {
        "os": platform.system(),
        "uptime_secs": round(time.monotonic() - gw.started_at, 2),
        "active_threads": threading.active_count(),
        "load_avg": _read_load_avg(),
        "mem_total_mb": mem_total_mb,
        "mem_avail_mb": mem_avail_mb,
        "disk_free_gb": disk_free_gb,
        "disk_total_gb": disk_total_gb,
    }

    total_calls = int(tel.get("total_calls") or 0)
    error_calls = int(tel.get("error_calls") or 0)
    error_rate = round((error_calls / total_calls), 4) if total_calls > 0 else 0.0
    network_and_gateway = {
        "total_calls": total_calls,
        "error_calls": error_calls,
        "error_rate": error_rate,
        "avg_duration_ms": tel.get("avg_duration_ms", 0),
        "total_retries": int(tel.get("total_retries") or 0),
        "telemetry_write_errors": int(tel.get("telemetry_write_errors") or 0),
        "git_sync": sync_status,
    }

    draft_backlog = dict(ov.get("draft_backlog") or {})
    math_progress = {
        "total_formal_cards": int(ov.get("total_formal_cards") or 0),
        "trust_state_counts": dict(ov.get("trust_state_counts") or {}),
        "draft_queue_count": int(ov.get("draft_queue_count") or 0),
        "draft_backlog": draft_backlog,
        "open_bounties_count": int(ov.get("open_bounties_count", len(ov.get("open_bounties") or []))),
        "claimed_bounties_count": int(ov.get("claimed_bounties_count") or 0),
        "expired_reclaimable_count": int(ov.get("expired_reclaimable_count") or 0),
        "hq_alert_count": int(ov.get("hq_alert_count") or 0),
        "route_hq_alert_count": int(ov.get("route_hq_alert_count") or 0),
        "routes_count": len(routes_all),
        "frozen_routes_count": frozen_cnt,
    }

    anomalies: list[dict[str, str]] = []
    if not subsystems["blackboard_enabled"]:
        anomalies.append({"severity": "critical", "code": "blackboard_disabled", "message": "未挂载知识大仓，黑板功能不可用"})
    if review_mode == "double" and len(certified_fams) < 2:
        anomalies.append({
            "severity": "warn",
            "code": "insufficient_certified_families",
            "message": f"存在 {double_review_cnt} 个双审悬赏，但当前已认证审稿家族仅 {len(certified_fams)} 个（需 ≥2）",
        })
    if risk_summary["high_risk_pending_count"] > 0:
        anomalies.append({
            "severity": "warn",
            "code": "high_risk_cards_detected",
            "message": (
                f"风险扫库发现 {risk_summary['high_risk_pending_count']} 张高风险正式卡待处理"
                f"（已复核 {risk_summary['high_risk_resolved_count']}）"
            ),
        })
    if risk_summary["collusion_pending_count"] > 0:
        anomalies.append({
            "severity": "warn",
            "code": "collusion_pairs_detected",
            "message": (
                f"风险扫库发现 {risk_summary['collusion_pending_count']} 组疑似串通互审对待处理"
                f"（已复核 {risk_summary['collusion_resolved_count']}）"
            ),
        })
    if not subsystems["atlas_enabled"]:
        anomalies.append({"severity": "warn", "code": "atlas_disabled", "message": "pm-atlas 常驻检索引擎未加载"})
    if not subsystems["extensions_enabled"]:
        anomalies.append({"severity": "warn", "code": "extensions_disabled", "message": "拓展插件未开启（PM1227_ENABLE_EXTENSIONS=1）"})
    if sync_status.get("enabled") and sync_status.get("last_error"):
        anomalies.append({
            "severity": "warn",
            "code": "git_sync_error",
            "message": f"Git 自动同步异常：{str(sync_status['last_error'])[:120]}",
        })
    if network_and_gateway["telemetry_write_errors"] > 0:
        anomalies.append({
            "severity": "warn",
            "code": "telemetry_write_errors",
            "message": f"遥测写入失败累计 {network_and_gateway['telemetry_write_errors']} 次",
        })
    if math_progress["expired_reclaimable_count"] > 0:
        anomalies.append({
            "severity": "warn",
            "code": "expired_leases_waiting",
            "message": f"有 {math_progress['expired_reclaimable_count']} 个过期租约待回收",
        })
    oldest_draft_secs = draft_backlog.get("oldest_actionable_secs")
    if isinstance(oldest_draft_secs, (int, float)) and oldest_draft_secs >= 3600:
        oldest_id = draft_backlog.get("oldest_actionable_entry_id") or "-"
        act_cnt = draft_backlog.get("actionable_count", 0)
        anomalies.append({
            "severity": "warn",
            "code": "draft_backlog_aged",
            "message": f"待审草稿最久已积压 {int(oldest_draft_secs // 60)} 分钟（{oldest_id}），当前可审 {act_cnt} 条",
        })
    if math_progress["hq_alert_count"] > 0:
        anomalies.append({
            "severity": "warn",
            "code": "hq_alerts_pending",
            "message": f"有 {math_progress['hq_alert_count']} 条证据/复核预警待 HQ 处理",
        })
    if math_progress["route_hq_alert_count"] > 0:
        anomalies.append({
            "severity": "warn",
            "code": "route_hq_alerts_pending",
            "message": f"有 {math_progress['route_hq_alert_count']} 条路线建议预警待 HQ 复审",
        })
    if disk_free_gb is not None and disk_free_gb < 1.0:
        anomalies.append({
            "severity": "critical",
            "code": "low_disk_space",
            "message": f"磁盘剩余空间仅 {disk_free_gb} GiB（< 1.0 GiB）",
        })

    if any(a["severity"] == "critical" for a in anomalies):
        status = "critical"
    elif anomalies:
        status = "warn"
    else:
        status = "ok"

    return {
        "ok": status != "critical",
        "status": status,
        "checked_at": _now_iso(),
        "system": system,
        "subsystems": subsystems,
        "network_and_gateway": network_and_gateway,
        "math_progress": math_progress,
        "risk_audit": risk_summary,
        "anomalies": anomalies,
    }
