#!/usr/bin/env python3
"""ProofMesh-Bench-725 二测/三测标准化重放评测器（T5）。

核心能力：
1. `strip_lean_comments(text)`：状态机剥离 `--` 单行注释与可嵌套 `/- ... -/` 块注释，
   再检测真实 Lean 代码中的 `sorry` / `admit` 与顶层 `axiom`（彻底消除注释误报）；
2. `parse_parity_probe_json(doc)`：同时兼容 `calls[]` 与 `events[].receipt.ok` 两种格式，
   分离成功回执数（`ok_receipts`）与总尝试数（`total_attempts`），缺字段严格保留 `None`；
3. `evaluate_snapshot(snapshot_dir)`：
   - 区分并行累计耗时（`sum_item_duration_s`）与墙钟跨度（`wall_clock_s`）；
   - 未报 `tokens_used` 严格保留 `None`（绝不混作 `0`）；
   - 精确识别完整三臂配对、成对 B/C 可比 Token 组及百分比变化、全部奇偶墙补充回执与 Lean 词法核验。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

REPLAY_SCHEMA = "pm725.replay-evaluation/v1"
_SORRY_CODE_RE = re.compile(r"\b(?:sorry|admit)\b")
_AXIOM_DECL_RE = re.compile(r"^\s*(?:private\s+|protected\s+)?axiom\b", re.MULTILINE)


def strip_lean_comments(text: str, *, blank_strings: bool = False) -> str:
    """精确剥离 Lean `-- ...` 单行注释与可嵌套 `/- ... -/` 块注释（可选清空字符串字面量内容）。"""
    out: list[str] = []
    i = 0
    n = len(text)
    block_depth = 0
    in_line_comment = False
    in_string = False

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                out.append("\n")
            i += 1
            continue
        if block_depth > 0:
            if ch == "/" and nxt == "-":
                block_depth += 1
                i += 2
                continue
            if ch == "-" and nxt == "/":
                block_depth -= 1
                i += 2
                continue
            if ch == "\n":
                out.append("\n")
            i += 1
            continue
        if in_string:
            if ch == "\\" and i + 1 < n:
                out.append("  " if blank_strings else (ch + nxt))
                i += 2
                continue
            if ch == '"':
                in_string = False
                out.append(ch)
            else:
                out.append((" " if ch != "\n" else "\n") if blank_strings else ch)
            i += 1
            continue
        if ch == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "-":
            block_depth = 1
            i += 2
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def audit_lean_code_lexical(text: str) -> dict[str, Any]:
    """剔除注释与字符串内容后检测真实代码中的 `sorry` / `admit` 与顶层 `axiom` 声明。"""
    stripped = strip_lean_comments(text, blank_strings=True)
    has_sorry = _SORRY_CODE_RE.search(stripped) is not None
    has_axiom = _AXIOM_DECL_RE.search(stripped) is not None
    thm_count = len(re.findall(r"^\s*(?:private\s+|protected\s+)?(?:theorem|lemma)\b", stripped, re.MULTILINE))
    def_count = len(re.findall(r"^\s*(?:private\s+|protected\s+)?(?:structure|def|inductive)\b", stripped, re.MULTILINE))
    return {
        "has_sorry": has_sorry,
        "has_axiom": has_axiom,
        "theorem_count": thm_count,
        "def_struct_count": def_count,
        "lines": len(text.splitlines()),
        "bytes": len(text.encode("utf-8")),
    }


def parse_parity_probe_json(doc: Any) -> dict[str, Any]:
    """统一解析 `calls[]` 与 `events[].receipt.ok` 两种奇偶墙探针回执格式。

    缺字段严格返回 `None`，绝不默认记为 `0` 或 `False`。
    """
    if not isinstance(doc, dict):
        return {
            "format": "invalid",
            "total_attempts": None,
            "ok_receipts": None,
            "by_mode": {},
            "engines": [],
            "is_proof": None,
            "breaks_parity_wall": None,
            "lean_local_lemmas_verified": None,
        }

    is_proof = doc.get("is_proof") if isinstance(doc.get("is_proof"), bool) else None
    breaks_wall = doc.get("breaks_parity_wall") if isinstance(doc.get("breaks_parity_wall"), bool) else None
    lean_lemmas = (
        doc.get("lean_local_lemmas_verified")
        if isinstance(doc.get("lean_local_lemmas_verified"), int)
        and not isinstance(doc.get("lean_local_lemmas_verified"), bool)
        else None
    )

    by_mode: dict[str, int] = {}
    engines: set[str] = set()

    if isinstance(doc.get("events"), list):
        events = doc["events"]
        ok_cnt = 0
        for ev in events:
            if not isinstance(ev, dict):
                continue
            rec = ev.get("receipt") if isinstance(ev.get("receipt"), dict) else {}
            req = ev.get("request") if isinstance(ev.get("request"), dict) else {}
            eng = rec.get("engine") or req.get("engine")
            mode = rec.get("mode") or req.get("mode")
            if isinstance(eng, str) and eng:
                engines.add(eng)
            if rec.get("ok") is True:
                ok_cnt += 1
                if isinstance(mode, str) and mode:
                    by_mode[mode] = by_mode.get(mode, 0) + 1
        return {
            "format": "events_receipt",
            "total_attempts": len(events),
            "ok_receipts": ok_cnt,
            "by_mode": dict(sorted(by_mode.items())),
            "engines": sorted(engines),
            "is_proof": is_proof,
            "breaks_parity_wall": breaks_wall,
            "lean_local_lemmas_verified": lean_lemmas,
        }

    if isinstance(doc.get("calls"), list):
        calls = doc["calls"]
        ok_cnt = 0
        for c in calls:
            if not isinstance(c, dict):
                continue
            eng = c.get("engine")
            mode = c.get("mode")
            if isinstance(eng, str) and eng:
                engines.add(eng)
            exit_code = c.get("exit_code")
            ok_flag = c.get("ok")
            is_ok = (ok_flag is True) or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code == 0)
            if is_ok:
                ok_cnt += 1
                if isinstance(mode, str) and mode:
                    by_mode[mode] = by_mode.get(mode, 0) + 1
        return {
            "format": "calls_list",
            "total_attempts": len(calls),
            "ok_receipts": ok_cnt,
            "by_mode": dict(sorted(by_mode.items())),
            "engines": sorted(engines),
            "is_proof": is_proof,
            "breaks_parity_wall": breaks_wall,
            "lean_local_lemmas_verified": lean_lemmas,
        }

    return {
        "format": "unknown",
        "total_attempts": None,
        "ok_receipts": None,
        "by_mode": {},
        "engines": [],
        "is_proof": is_proof,
        "breaks_parity_wall": breaks_wall,
        "lean_local_lemmas_verified": lean_lemmas,
    }


def _parse_iso_epoch(ts: str | None) -> float | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def evaluate_snapshot(snapshot_dir: Path) -> dict[str, Any]:
    """对已归档快照执行标准化重放评测（严格只读）。"""
    inbox_dir = snapshot_dir / "inbox"
    if not inbox_dir.is_dir():
        raise FileNotFoundError(f"inbox directory not found: {inbox_dir}")

    win_path = snapshot_dir / "test_window.json"
    pause_path = snapshot_dir / "pause_notice.json"
    wall_clock_s: float | None = None
    if win_path.is_file() and pause_path.is_file():
        try:
            win_doc = json.loads(win_path.read_text(encoding="utf-8"))
            pause_doc = json.loads(pause_path.read_text(encoding="utf-8"))
            t_start = _parse_iso_epoch(win_doc.get("started_at_iso"))
            t_end = _parse_iso_epoch(pause_doc.get("closed_at"))
            if t_start is not None and t_end is not None and t_end >= t_start:
                wall_clock_s = round(t_end - t_start, 1)
        except Exception:
            pass

    arms_out: list[dict[str, Any]] = []
    by_tester: dict[str, dict[str, dict[str, Any]]] = {}
    parity_supplements: list[dict[str, Any]] = []
    lean_audit_all: list[dict[str, Any]] = []
    telemetry_errors_total: dict[str, int] = {}

    for tdir in sorted(p for p in inbox_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
        tid = tdir.name
        for adir in sorted(p for p in tdir.iterdir() if p.is_dir() and p.name in ("arm_a", "arm_b", "arm_c")):
            arm = adir.name
            resp_p = adir / "responses.json"
            if not resp_p.is_file():
                continue
            resp_doc = json.loads(resp_p.read_text(encoding="utf-8"))
            resp_list = resp_doc.get("responses") or []
            tokens_vals: list[int] = []
            tokens_missing = False
            dur_vals: list[int] = []
            model_ids: set[str] = set()
            for r in resp_list:
                if not isinstance(r, dict):
                    continue
                u = r.get("usage") if isinstance(r.get("usage"), dict) else {}
                mid = u.get("model_id")
                if isinstance(mid, str) and mid:
                    model_ids.add(mid)
                tu = u.get("tokens_used")
                if isinstance(tu, int) and not isinstance(tu, bool) and tu >= 0:
                    tokens_vals.append(tu)
                else:
                    tokens_missing = True
                du = u.get("duration_ms")
                if isinstance(du, int) and not isinstance(du, bool) and du >= 0:
                    dur_vals.append(du)

            # 仅当全部题目均上报真实整数 token 时视为可比计量，否则保持 None
            tokens_total: int | None = sum(tokens_vals) if (resp_list and not tokens_missing and len(tokens_vals) == len(resp_list)) else None
            sum_item_dur_s: float | None = round(sum(dur_vals) / 1000.0, 1) if dur_vals else None

            tel_p = adir / "responses.discovery_telemetry.json"
            tel_summary: dict[str, Any] = {"telemetry_status": "missing", "total_calls": None, "by_error_category": {}}
            if tel_p.is_file():
                td = json.loads(tel_p.read_text(encoding="utf-8"))
                tcalls = int(td.get("total_calls") or 0)
                t_err = td.get("by_error_category") if isinstance(td.get("by_error_category"), dict) else {}
                if not t_err and isinstance(td.get("calls"), list):
                    # 兼容二测旧格式：未分类失败记为 unclassified_error
                    errs = sum(1 for c in td["calls"] if isinstance(c, dict) and not c.get("ok"))
                    oks = sum(1 for c in td["calls"] if isinstance(c, dict) and c.get("ok"))
                    t_err = {"none": oks, "unclassified_error": errs}
                for k, v in t_err.items():
                    if isinstance(v, int) and not isinstance(v, bool):
                        telemetry_errors_total[k] = telemetry_errors_total.get(k, 0) + v
                tel_summary = {
                    "telemetry_status": "empty_zero_calls" if tcalls == 0 else "active_calls",
                    "total_calls": tcalls,
                    "by_tool": {k: int((v or {}).get("calls") or 0) for k, v in (td.get("by_tool") or {}).items()},
                    "by_error_category": t_err,
                }

            # Lean 词法去注释核验
            rdir = adir / "research_artifacts"
            lean_p = rdir / "gb04_bsd_objects.lean"
            lean_info = None
            if lean_p.is_file():
                la = audit_lean_code_lexical(lean_p.read_text(encoding="utf-8", errors="replace"))
                lean_info = {"tester_id": tid, "arm": arm, **la}
                lean_audit_all.append(lean_info)

            # 奇偶墙补充题解析
            p5_js = rdir / "gb05_parity_probe.json"
            p5_md = rdir / "gb05_parity_research.md"
            if p5_js.is_file() or p5_md.is_file():
                parsed_p5 = (
                    parse_parity_probe_json(json.loads(p5_js.read_text(encoding="utf-8")))
                    if p5_js.is_file()
                    else parse_parity_probe_json(None)
                )
                parity_supplements.append(
                    {
                        "tester_id": tid,
                        "arm": arm,
                        "has_md": p5_md.is_file(),
                        "has_json": p5_js.is_file(),
                        **parsed_p5,
                    }
                )

            rec = {
                "tester_id": tid,
                "arm": arm,
                "models": sorted(model_ids),
                "response_count": len(resp_list),
                "tokens_used_total": tokens_total,
                "sum_item_duration_s": sum_item_dur_s,
                "wall_clock_s": wall_clock_s,
                "telemetry": tel_summary,
                "has_lean": lean_info is not None,
                "lean_clean_no_sorry": (not lean_info["has_sorry"] and not lean_info["has_axiom"]) if lean_info else None,
            }
            arms_out.append(rec)
            by_tester.setdefault(tid, {})[arm] = rec

    complete_triads = sorted(tid for tid, amap in by_tester.items() if {"arm_a", "arm_b", "arm_c"} <= set(amap))
    comparable_bc_pairs: list[dict[str, Any]] = []
    for tid in complete_triads:
        tb = by_tester[tid]["arm_b"]["tokens_used_total"]
        tc = by_tester[tid]["arm_c"]["tokens_used_total"]
        if isinstance(tb, int) and tb > 0 and isinstance(tc, int):
            pct = round(100.0 * (tc - tb) / tb, 2)
            comparable_bc_pairs.append(
                {
                    "tester_id": tid,
                    "arm_b_tokens": tb,
                    "arm_c_tokens": tc,
                    "c_vs_b_delta_pct": pct,
                }
            )

    return {
        "schema": REPLAY_SCHEMA,
        "snapshot_dir": str(snapshot_dir),
        "wall_clock_s": wall_clock_s,
        "total_arms": len(arms_out),
        "complete_triad_count": len(complete_triads),
        "complete_triads": complete_triads,
        "measurable_arms_count": sum(1 for a in arms_out if a["tokens_used_total"] is not None),
        "comparable_bc_token_pair_count": len(comparable_bc_pairs),
        "comparable_bc_token_pairs": comparable_bc_pairs,
        "telemetry_errors_total": telemetry_errors_total,
        "lean_files_count": len(lean_audit_all),
        "lean_clean_count": sum(1 for l in lean_audit_all if not l["has_sorry"] and not l["has_axiom"]),
        "parity_supplement_count": len(parity_supplements),
        "parity_supplements": parity_supplements,
        "lean_lexical_audit": lean_audit_all,
        "arms": arms_out,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ProofMesh-Bench-725 标准化快照重放评测器")
    ap.add_argument("--snapshot-dir", type=Path, required=True, help="归档快照目录（含 inbox/）")
    ap.add_argument("--out", type=Path, help="可选输出 JSON 路径")
    args = ap.parse_args(argv)
    rep = evaluate_snapshot(args.snapshot_dir)
    text = json.dumps(rep, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8", newline="\n")
    print(json.dumps({
        "total_arms": rep["total_arms"],
        "complete_triad_count": rep["complete_triad_count"],
        "measurable_arms_count": rep["measurable_arms_count"],
        "comparable_bc_token_pair_count": rep["comparable_bc_token_pair_count"],
        "comparable_bc_token_pairs": rep["comparable_bc_token_pairs"],
        "lean_clean_count": rep["lean_clean_count"],
        "parity_supplement_count": rep["parity_supplement_count"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
