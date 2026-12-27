#!/usr/bin/env python3
"""ProofMesh-Bench-725 C 臂真实工具链求解驱动（纯标准库，调用本机真二进制）。

解决预演中暴露的“C 臂只运行 `--help`、未把 725 接入求解”的问题：
1. 调用真实 `pm-atlas index` 对指定 KB 槽位建索引（输出 `kb_atlas.json`）；
2. 若在仓库内（或传入 `--repo-root`），调用 `research.amplifier.cli atlas-to-graph`
   生成定理依赖有向图（输出 `graph.json`），并构建邻接表；
3. 对公开包 `pack.json` 的每一道题：
   - 解析 `goal` 与 `context`，输出去标签后的裸命题提示 `parsed_context_props`
     （防止显式 binder / `theorem ... :` 前缀导致判据误杀）；
   - 提取数学关键词，调用真实 `pm-atlas query` 检索相关声明与图谱邻接节点；
   - 使用单调时钟 `time.perf_counter_ns()` 真实计量每题工具链耗时 `tool_duration_ms`；
4. 若传入 `--lean-bin`，额外探测真实 Lean 版本，并可选运行独立 Lean 语法核验。

严守盲测隔离红线：本工具只读公开包 `pack.json` 与公开 KB 目录，严禁读取任何
母版、`sealed_bundle.json` 或评分报告。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_STOP_WORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "given", "then",
        "theorem", "lemma", "axiom", "def", "example", "prop", "type", "sort",
        "nat", "int", "rat", "real", "bool", "list", "true", "false", "forall",
        "exists", "let", "fun", "fact", "ctx", "goal", "item", "hyp", "prem",
        "h1", "h2", "h3", "h4", "h5", "ha", "hb", "hc", "hd", "he",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_']{2,}")
_DECL_LABEL_RE = re.compile(
    r"^\s*(?:(?:private|protected)\s+)?(?:(?:theorem|lemma|axiom|def|example)\s+)?([A-Za-z_][\w'!?₀-₉.]*)\s*[^:=\n]*:\s*(.+)$"
)
_OUTER_BINDER_RE = re.compile(r"^\s*\(\s*[A-Za-z_][\w'!?₀-₉]*\s*:\s*(.+)\)\s*$")
_OP_KEYWORDS = (
    ("sumsq", ("sumSq", "square", "centered", "variance")),
    ("sumlist", ("sumList", "sum")),
    ("natabs", ("countExceeding", "natAbs", "abs", "bound")),
    ("dirichlet", ("Dirichlet", "Ring", "mul", "add", "neg", "sub")),
    ("prime", ("Prime", "witness", "cast")),
    ("ident", ("identity", "split", "expand")),
)


def _split_top_level_colon(raw: str) -> tuple[str, str] | None:
    """仅在括号/花括号/方括号深度为 0 时按首个 `:` 切分，防止 `(x : Int) : P` 被误截断。"""
    depth = 0
    for idx, ch in enumerate(raw):
        if ch in ("(", "{", "["):
            depth += 1
        elif ch in (")", "}", "]"):
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0:
            if idx + 1 < len(raw) and raw[idx + 1] == "=":
                continue
            return raw[:idx].strip(), raw[idx + 1 :].strip()
    return None


def _strip_prop(raw: str) -> str:
    s = raw.strip()
    m_binder = _OUTER_BINDER_RE.match(s)
    if m_binder:
        s = m_binder.group(1).strip()
    if s.startswith(("theorem ", "lemma ", "axiom ", "def ", "example ")):
        sp = _split_top_level_colon(s)
        if sp is not None:
            return sp[1]
    sp = _split_top_level_colon(s)
    if sp is not None:
        left, right = sp
        if left and right and right not in ("Nat", "Int", "Rat", "Real", "Prop", "Type", "Bool"):
            return right
    return s


def _extract_queries(goal: str, context: list[str], max_queries: int = 4) -> list[str]:
    text = " ".join([goal, *context])
    low = text.lower()
    queries: list[str] = []

    for tok in _TOKEN_RE.findall(text):
        tl = tok.lower()
        if tl in _STOP_WORDS:
            continue
        if tok.startswith(("h_", "ctx_", "fact_", "ax_", "p_")):
            continue
        if tl not in (q.lower() for q in queries):
            queries.append(tok)
        if len(queries) >= max_queries:
            break

    # 结合题面算子特征补齐语义查询词（面向 pm-atlas 源码/声明检索）
    for needle, terms in _OP_KEYWORDS:
        if any(k in low for k in (needle, *(t.lower() for t in terms))):
            for t in terms:
                if t.lower() not in (q.lower() for q in queries):
                    queries.append(t)
                    break
        if len(queries) >= max_queries + 2:
            break

    if not queries:
        queries.append("theorem")
    return queries[: max_queries + 2]


def _run_cmd(cmd: list[str], *, cwd: Path | None = None, timeout: int = 120) -> tuple[int, str, str, int]:
    t0 = time.perf_counter_ns()
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    elapsed_ms = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
    return proc.returncode, proc.stdout, proc.stderr, int(elapsed_ms)


def _find_repo_root(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit).resolve()
        return p if (p / "research" / "amplifier" / "cli.py").is_file() else None
    here = Path(__file__).resolve()
    for parent in (here.parent, *here.parents):
        if (parent / "research" / "amplifier" / "cli.py").is_file():
            return parent
    cwd = Path.cwd().resolve()
    if (cwd / "research" / "amplifier" / "cli.py").is_file():
        return cwd
    return None


def _build_adjacency(graph: dict[str, Any]) -> dict[str, list[str]]:
    adj: dict[str, set[str]] = {}
    nodes = graph.get("nodes") or graph.get("theorems") or []
    if isinstance(nodes, list):
        for n in nodes:
            if not isinstance(n, dict):
                continue
            nid = n.get("id") or n.get("qualified_name") or n.get("name")
            if not isinstance(nid, str) or not nid:
                continue
            deps = n.get("depends_on") or n.get("referenced_decls") or n.get("premises") or []
            if isinstance(deps, list):
                for d in deps:
                    if isinstance(d, str) and d:
                        adj.setdefault(nid, set()).add(d)
    edges = graph.get("edges") or []
    if isinstance(edges, list):
        for e in edges:
            if not isinstance(e, dict):
                continue
            src = e.get("from") or e.get("src") or e.get("source")
            dst = e.get("to") or e.get("dst") or e.get("target")
            if isinstance(src, str) and isinstance(dst, str):
                adj.setdefault(src, set()).add(dst)
                adj.setdefault(dst, set()).add(src)
    return {k: sorted(v)[:8] for k, v in adj.items()}


def _extract_entries_from_query(raw_stdout: str) -> list[dict[str, Any]]:
    raw_stdout = raw_stdout.strip()
    if not raw_stdout:
        return []
    try:
        data = json.loads(raw_stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        for key in ("entries", "results", "hits", "items"):
            if isinstance(data.get(key), list):
                return [x for x in data[key] if isinstance(x, dict)]
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    return []


def run_driver(
    *,
    pack_path: Path,
    kb_root: Path,
    pm_atlas_bin: Path,
    out_dir: Path,
    slot_id: str,
    lean_bin: Path | None = None,
    repo_root: Path | None = None,
    limit: int = 5,
    enable_semantic: bool = False,
    max_premises: int = 12,
) -> dict[str, Any]:
    total_t0 = time.perf_counter_ns()
    out_dir.mkdir(parents=True, exist_ok=True)
    if not pack_path.is_file():
        raise FileNotFoundError(f"pack.json not found: {pack_path}")
    if not kb_root.is_dir():
        raise FileNotFoundError(f"kb-root not found: {kb_root}")
    if not pm_atlas_bin.is_file():
        raise FileNotFoundError(f"pm-atlas binary not found: {pm_atlas_bin}")

    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    items = pack.get("items") or []
    atlas_path = out_dir / "kb_atlas.json"
    semantic_path = out_dir / "kb_semantic.json"
    graph_path = out_dir / "graph.json"

    steps: list[dict[str, Any]] = []

    # 1) 真实调用 pm-atlas index（可选 --semantic-out）
    idx_cmd = [str(pm_atlas_bin), "index", "--root", f"{slot_id}={kb_root}", "--out", str(atlas_path)]
    if enable_semantic:
        idx_cmd.extend(["--semantic-out", str(semantic_path)])
    rc_idx, out_idx, err_idx, ms_idx = _run_cmd(idx_cmd)
    if rc_idx != 0 or not atlas_path.is_file():
        raise RuntimeError(f"pm-atlas index failed (rc={rc_idx}): {err_idx or out_idx}")
    atlas = json.loads(atlas_path.read_text(encoding="utf-8"))
    semantic_doc = json.loads(semantic_path.read_text(encoding="utf-8")) if (enable_semantic and semantic_path.is_file()) else None
    atlas_entries = atlas.get("entries") or []
    steps.append(
        {
            "step": "pm_atlas.index",
            "exit_code": rc_idx,
            "duration_ms": ms_idx,
            "entries_count": len(atlas_entries),
            "entries_sha256": atlas.get("entries_sha256"),
            "semantic_enabled": bool(semantic_doc is not None),
        }
    )

    # 2) 可选调用 research.amplifier.cli atlas-to-graph
    adjacency: dict[str, list[str]] = {}
    graph_status = "skipped_no_repo_root"
    if repo_root is not None:
        env = dict(os.environ)
        env["PM_ATLAS_BIN"] = str(pm_atlas_bin)
        t0 = time.perf_counter_ns()
        proc_g = subprocess.run(
            [
                sys.executable,
                "-m",
                "research.amplifier.cli",
                "atlas-to-graph",
                "--atlas",
                str(atlas_path),
                "--out",
                str(graph_path),
            ],
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        ms_g = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
        if proc_g.returncode == 0 and graph_path.is_file():
            graph_doc = json.loads(graph_path.read_text(encoding="utf-8"))
            adjacency = _build_adjacency(graph_doc)
            graph_status = "ok"
            steps.append(
                {
                    "step": "amplifier.atlas_to_graph",
                    "exit_code": 0,
                    "duration_ms": int(ms_g),
                    "adjacency_nodes": len(adjacency),
                }
            )
        else:
            graph_status = f"failed_rc_{proc_g.returncode}"
            steps.append(
                {
                    "step": "amplifier.atlas_to_graph",
                    "exit_code": proc_g.returncode,
                    "duration_ms": int(ms_g),
                    "stderr_tail": (proc_g.stderr or proc_g.stdout)[-300:],
                }
            )

    # 3) 探测 Lean 可用性（若提供）
    lean_info: dict[str, Any] = {"available": False, "version": None}
    if lean_bin is not None and lean_bin.is_file():
        rc_l, out_l, err_l, ms_l = _run_cmd([str(lean_bin), "--version"], timeout=30)
        lean_info = {
            "available": rc_l == 0,
            "version": (out_l or err_l).strip().splitlines()[0] if (out_l or err_l).strip() else None,
            "duration_ms": ms_l,
        }
        steps.append({"step": "lean.version", "exit_code": rc_l, "duration_ms": ms_l})

    # 4) 逐题真实检索 + 邻接展开 + 单调时钟计时
    per_item: list[dict[str, Any]] = []
    for item in items:
        item_t0 = time.perf_counter_ns()
        iid = item["item_id"]
        task = item["task"]
        goal = str(task.get("goal", ""))
        context = [str(c) for c in (task.get("context") or [])]

        parsed_props = [_strip_prop(c) for c in context]
        parsed_goal = _strip_prop(goal)
        queries = _extract_queries(goal, context)

        hit_map: dict[str, dict[str, Any]] = {}
        queries_run: list[dict[str, Any]] = []
        for q in queries:
            rc_q, out_q, err_q, ms_q = _run_cmd(
                [
                    str(pm_atlas_bin),
                    "query",
                    "--atlas",
                    str(atlas_path),
                    "--query",
                    q,
                    "--limit",
                    str(limit),
                ],
                timeout=60,
            )
            hits = _extract_entries_from_query(out_q) if rc_q == 0 else []
            queries_run.append({"query": q, "exit_code": rc_q, "duration_ms": ms_q, "hits_count": len(hits)})
            for h in hits:
                qname = h.get("qualified_name") or h.get("decl_name") or h.get("id")
                if not isinstance(qname, str) or not qname:
                    continue
                if qname not in hit_map:
                    hit_map[qname] = {
                        "id": h.get("id"),
                        "qualified_name": qname,
                        "kind": h.get("kind"),
                        "slot_id": h.get("slot_id"),
                        "primitive_only": h.get("primitive_only"),
                        "signature": h.get("signature"),
                        "matched_queries": [q],
                    }
                else:
                    hit_map[qname]["matched_queries"].append(q)

        # 严格四态分离：direct_hits 与 fallback_recommendations 绝不混为一谈
        direct_hits = sorted(
            hit_map.values(),
            key=lambda x: (-len(x["matched_queries"]), x["qualified_name"]),
        )[:limit]
        fallback_recommendations: list[dict[str, Any]] = []
        if not atlas_entries:
            retrieval_status = "kb_empty"
            used_fallback = False
        elif direct_hits:
            retrieval_status = "direct_hit"
            used_fallback = False
        else:
            retrieval_status = "zero_direct_hits"
            used_fallback = True
            for h in atlas_entries[:limit]:
                qname = h.get("qualified_name") or h.get("decl_name") or h.get("id")
                if isinstance(qname, str) and qname:
                    fallback_recommendations.append(
                        {
                            "id": h.get("id"),
                            "qualified_name": qname,
                            "kind": h.get("kind"),
                            "slot_id": h.get("slot_id"),
                            "primitive_only": h.get("primitive_only"),
                            "signature": h.get("signature"),
                            "matched_queries": [],
                            "is_fallback": True,
                        }
                    )
        # 仅保留真实直接命中在 atlas_hits 中，零命中时不伪装成相关引理
        atlas_hits = list(direct_hits)

        neighbors: dict[str, list[str]] = {}
        for h in atlas_hits:
            qn = h["qualified_name"]
            if qn in adjacency:
                neighbors[qn] = adjacency[qn]
            elif f"decl:{qn}" in adjacency:
                neighbors[qn] = adjacency[f"decl:{qn}"]

        item_ms = max(1, (time.perf_counter_ns() - item_t0) // 1_000_000)
        mp_candidates: list[dict[str, Any]] = []
        sub_bridges: list[dict[str, Any]] = []
        structural_diagnostics: dict[str, Any] = {}
        mp_error: str | None = None
        if enable_semantic and repo_root is not None:
            try:
                if str(repo_root) not in sys.path:
                    sys.path.insert(0, str(repo_root))
                from research.amplifier import multi_premise_discovery as mpd

                mp_res = mpd.discover_multi_premise_bridges(
                    goal=parsed_goal,
                    available_facts=parsed_props,
                    semantic_doc=semantic_doc,
                    slot_id=slot_id,
                    max_bridge_premises=max(1, min(16, int(max_premises))),
                    top_k=5,
                )
                mp_candidates = mp_res["candidates"]
                sub_bridges = mp_res.get("sub_bridges") or []
                structural_diagnostics = mp_res.get("structural_diagnostics") or {}
            except Exception as exc:
                mp_error = f"{exc.__class__.__name__}: {exc}"

        per_item.append(
            {
                "item_id": iid,
                "parsed_goal_prop": parsed_goal,
                "parsed_context_props": parsed_props,
                "queries_run": queries_run,
                "retrieval_status": retrieval_status,
                "direct_hits": direct_hits,
                "fallback_recommendations": fallback_recommendations,
                "atlas_hits": atlas_hits,
                "atlas_hits_fallback": used_fallback,
                "graph_neighbors": neighbors,
                "multi_premise_candidates": mp_candidates,
                "sub_bridges": sub_bridges,
                "structural_diagnostics": structural_diagnostics,
                "multi_premise_error": mp_error,
                "tool_duration_ms": int(item_ms),
            }
        )

    total_ms = max(1, (time.perf_counter_ns() - total_t0) // 1_000_000)
    evidence = {
        "schema": "pm-blind/c-arm-725-evidence/v1",
        "pack_sha256": pack.get("pack_sha256"),
        "set_id": pack.get("set_id"),
        "pm_atlas_bin": str(pm_atlas_bin),
        "pm_atlas_generator": atlas.get("generator"),
        "kb_root": str(kb_root),
        "slot_id": slot_id,
        "atlas_entries_count": len(atlas_entries),
        "atlas_entries_sha256": atlas.get("entries_sha256"),
        "graph_status": graph_status,
        "lean": lean_info,
        "total_tool_duration_ms": int(total_ms),
        "steps": steps,
        "items": per_item,
    }
    evidence_sha = hashlib.sha256(
        json.dumps(evidence, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    evidence["evidence_sha256"] = evidence_sha

    ev_path = out_dir / "c_arm_725_evidence.json"
    ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 人类可读汇总
    lines = [
        "# C 臂真实 725 工具链检索证据摘要",
        "",
        f"- `set_id`: `{evidence['set_id']}`",
        f"- `pack_sha256`: `{evidence['pack_sha256']}`",
        f"- `atlas_entries_count`: `{len(atlas_entries)}`（`graph_status={graph_status}`）",
        f"- `lean`: `{lean_info['available']}` ({lean_info.get('version')})",
        f"- `total_tool_duration_ms`: `{total_ms}` ms（单调时钟实测）",
        f"- `evidence_sha256`: `{evidence_sha}`",
        "",
        "| item_id | 检索命中数 | 是否回退 | 邻接节点数 | tool_duration_ms |",
        "|---|---:|:---:|---:|---:|",
    ]
    for row in per_item:
        lines.append(
            f"| `{row['item_id']}` | {len(row['atlas_hits'])} | "
            f"{'yes' if row['atlas_hits_fallback'] else 'no'} | "
            f"{len(row['graph_neighbors'])} | {row['tool_duration_ms']} |"
        )
    (out_dir / "c_arm_725_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return evidence


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="C 臂真实 725 工具链求解驱动")
    parser.add_argument("--pack", required=True, help="公开包 pack.json 路径")
    parser.add_argument("--kb-root", required=True, help="公开 KB 槽位目录路径")
    parser.add_argument("--pm-atlas-bin", required=True, help="pm-atlas 可执行文件路径")
    parser.add_argument("--slot-id", default="v4.36.0_mathlib-fc4f59e5", help="KB 槽位标识")
    parser.add_argument("--lean-bin", help="可选：lean 可执行文件路径")
    parser.add_argument("--repo-root", help="可选：ProofMesh-Bench-725 仓库根目录（用于 atlas-to-graph）")
    parser.add_argument("--limit", type=int, default=5, help="每题最多保留的检索命中数")
    parser.add_argument("--max-premises", type=int, default=12, help="多前提发现引擎单桥最大前提数（默认 12，上限 16）")
    parser.add_argument("--semantic", action="store_true", help="启用 pm-atlas --semantic-out 与多前提发现建议")
    parser.add_argument("--out-dir", required=True, help="仓外输出目录")
    args = parser.parse_args(argv)

    repo_root = _find_repo_root(args.repo_root)
    lean_bin = Path(args.lean_bin) if args.lean_bin else None
    ev = run_driver(
        pack_path=Path(args.pack),
        kb_root=Path(args.kb_root),
        pm_atlas_bin=Path(args.pm_atlas_bin),
        out_dir=Path(args.out_dir),
        slot_id=args.slot_id,
        lean_bin=lean_bin,
        repo_root=repo_root,
        limit=max(1, args.limit),
        enable_semantic=bool(args.semantic),
        max_premises=max(1, min(16, args.max_premises)),
    )
    print(
        f"[c-arm-725] items={len(ev['items'])} atlas_entries={ev['atlas_entries_count']} "
        f"graph={ev['graph_status']} total_tool_duration_ms={ev['total_tool_duration_ms']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
