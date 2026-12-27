#!/usr/bin/env python3
"""自由数学陈述 Lean 4.36 内核现场核验器（U, S ⊢ D）与反作弊门禁（#90）。

解决 `research/multi_premise/data/int1-report.md` 中的阻塞项
`no_kernel_check_for_free_statements`：
- 不修改任何受 `lean_slot.producer()` 哈希保护的既有文件；
- 支持纯原语环境（`mode="primitive"`，零模块冷启动）和槽位模块环境
  （`mode="slot"`，按 `slot.json` 校验源码 SHA-256 并只读编译 `.olean`）；
- 对新提出的自由桥接引理 `S = (P₁ → … → Pₖ → C)` 执行四重内核检查：
  1. 类型良构：`U`、`Pᵢ`、`C`、`D` 均为合法 `Prop`；
  2. 前提支撑：可选核验每条 `Pᵢ` 可由可见上下文 `U` 推出；
  3. 目标闭合与真实消费：`U, h_bridge : S ⊢ D` 经真实 Lean 4.36 内核通过，且
     Lean `MetaM` 在完整 β/ζ/投影/常函数/id 化简后验证证明项主体**实质消费**了
     `h_bridge`（彻底拦住 `fun _ => ...`、`match h_bridge with | _ => ...`、
     `id (fun _ => ...) h_bridge`、`have _ := @Eq.refl _ h_bridge`、死 `let` 链等绕过）；
  4. 反作弊依赖闭包：递归展开证明项的完整常量闭包（含 `.thmInfo`/`.defnInfo`/`.opaqueInfo`），
     拦截任何直接/间接引用 `hidden_declarations`，合并检查全部定理（`goal_check`、
     `prem_i`、`bridge_self`）的公理集合，严格锁死白名单
     `{"propext", "Classical.choice", "Quot.sound"}`（零 `sorryAx`、零自定义公理）。
- 区分两种核验等级：
  - `verify_bridge_self_proof=True` 且通过 → `reason="kernel_checked"`, `bridge_self_verified=True`；
  - `verify_bridge_self_proof=False` → `reason="conditional_kernel_checked"`, `bridge_self_verified=False`（仅证明“假设 S 成立可推出 D”，不宣称 S 本身为真）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REQUEST_SCHEMA = "pm725.free-statement-verify.request/v1"
RESULT_SCHEMA = "pm725.free-statement-verify.result/v1"
ALLOWED_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
DEFAULT_SLOT = Path(__file__).resolve().parent / "slot.json"
REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_EXPR_CHARS = 4096
MAX_PROOF_CHARS = 4096
_KEEP_ENV = {
    "PATH", "HOME", "ELAN_HOME", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "USERPROFILE", "LANG", "LC_ALL",
}
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_']*\Z")
_DECL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*\Z")

# 静态防注入：拒绝任何能引入公理、跳过核验、导入模块、执行元编程、修改记号或逃逸槽位的关键字。
_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bare_cr", re.compile(r"\r")),
    ("sorry", re.compile(r"\bsorry(?:Ax)?\b")),
    ("admit", re.compile(r"\badmit\b")),
    ("axiom", re.compile(r"\baxiom\b")),
    ("unsafe", re.compile(r"\bunsafe\b")),
    ("extern", re.compile(r"\bextern\b")),
    ("implemented_by", re.compile(r"\bimplemented_by\b")),
    ("native_decide", re.compile(r"\bnative_decide\b")),
    ("decide_flag", re.compile(r"\bdecide\s*\+")),
    ("trust_compiler", re.compile(r"\b(?:trustCompiler|ofReduceBool|init_quot)\b")),
    ("partial", re.compile(r"\bpartial\b")),
    ("opaque", re.compile(r"\bopaque\b")),
    ("import", re.compile(r"\bimport\b")),
    ("open", re.compile(r"\bopen\b")),
    ("export", re.compile(r"\bexport\b")),
    ("namespace", re.compile(r"\bnamespace\b")),
    ("section", re.compile(r"\bsection\b")),
    ("end_kw", re.compile(r"\bend\b")),
    ("set_option", re.compile(r"\bset_option\b")),
    ("meta_cmd", re.compile(r"\b(?:run_cmd|run_meta|run_tac|dbg_trace|logInfo|logWarning|logError|elab|elab_rules|macro|macro_rules|syntax|declare_syntax_cat|register_simp_attr|attribute|initialize|deriving)\b")),
    ("guillemet_escape", re.compile(r"[«»]")),
    ("notation_cmd", re.compile(r"\b(?:local\s+(?:notation|infix|infixl|infixr|prefix|postfix|macro|elab|instance|attribute)|notation|infix|infixl|infixr|prefix|postfix)\b")),
    ("decl_kw", re.compile(r"\b(?:theorem|lemma|def|abbrev|example|inductive|structure|class|instance|variable|noncomputable|private|protected)\b")),
    ("interactive_search", re.compile(r"\b(?:exact|apply|rw|simp)\?")),
    ("classical_escape", re.compile(r"\b(?:Classical\.choose|Quot\.mk)\b")),
    ("io_or_lean_ns", re.compile(r"\b(?:IO|System|Lean)\s*\.")),
    ("hash_cmd", re.compile(r"(?:^|\n|;)\s*#")),
    ("comment_token", re.compile(r"--|/-|-/")),
)

_NORM_WS_RE = re.compile(r"\s+")
_TOKEN_ALIAS_MAP = {
    "→": "->",
    "⟶": "->",
    "↔": "<->",
    "⟷": "<->",
    "≤": "<=",
    "≥": ">=",
    "≠": "!=",
    "∧": "/\\",
    "∨": "\\/",
    "¬": "~",
    "∀": "forall",
    "∃": "exists",
    "ℕ": "Nat",
    "ℤ": "Int",
    "ℚ": "Rat",
    "ℝ": "Real",
}
_NORM_TOK_RE = re.compile(
    r"<->|->|<=|>=|!=|/\\|\\/|∀|∃|[^\W\d][\w'!?₀-₉]*(?:\.[^\W\d][\w'!?₀-₉]*)*|\d+|[^\s]",
    re.UNICODE,
)


class FreeStatementError(ValueError):
    """输入或契约错误（fail-closed）。"""


class FreeLeanUnavailable(RuntimeError):
    """本机没有匹配槽位版本的 Lean 4.36。"""


def canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_obj(obj: Any) -> str:
    return sha256_hex(canonical_bytes(obj))


def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise FreeStatementError(f"duplicate JSON key: {k!r}")
        out[k] = v
    return out


def _reject_const(name: str) -> Any:
    raise FreeStatementError(f"non-finite JSON constant not allowed: {name}")


def load_json_strict(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise FreeStatementError(f"not a regular file: {path}")
    raw = path.read_bytes()
    if len(raw) > MAX_JSON_BYTES:
        raise FreeStatementError(f"file exceeds {MAX_JSON_BYTES} bytes: {path}")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dup_pairs, parse_constant=_reject_const)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FreeStatementError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise FreeStatementError("JSON root must be an object")
    return doc


def _strip_outer_parens(tokens: list[str]) -> list[str]:
    while len(tokens) >= 2 and tokens[0] == "(" and tokens[-1] == ")":
        depth = 0
        balanced = True
        for i, tok in enumerate(tokens):
            depth += tok == "("
            depth -= tok == ")"
            if depth == 0 and i < len(tokens) - 1:
                balanced = False
                break
        if not balanced:
            break
        tokens = tokens[1:-1]
    return tokens


def norm_stmt(text: str) -> str:
    s = _NORM_WS_RE.sub(" ", str(text)).strip()
    if not s:
        return ""
    tokens = [_TOKEN_ALIAS_MAP.get(t, t) for t in _NORM_TOK_RE.findall(s)]
    return " ".join(_strip_outer_parens(tokens))


def _brackets_balanced(text: str) -> bool:
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: list[str] = []
    for ch in text:
        if ch in ("(", "[", "{"):
            stack.append(ch)
        elif ch in pairs:
            if not stack or stack.pop() != pairs[ch]:
                return False
    return not stack


def scan_forbidden(text: str, field: str) -> list[str]:
    """静态安全门：检查自由 Lean 表达式/策略文本中的禁用注入模式。"""
    if "\x00" in text:
        return [f"{field}:contains_nul"]
    # 仅将成对 CRLF 规范化为 LF；孤立 '\r' 必须直接拦截
    normalized = text.replace("\r\n", "\n")
    hits: list[str] = []
    for code, pat in _FORBIDDEN_PATTERNS:
        if pat.search(normalized):
            hits.append(f"{field}:forbidden_{code}")
    return hits


def _safe_expr(text: Any, field: str, max_len: int = MAX_EXPR_CHARS, *, check_brackets: bool = False) -> str:
    if not isinstance(text, str) or not text.strip():
        raise FreeStatementError(f"{field} must be a non-empty string")
    if len(text) > max_len:
        raise FreeStatementError(f"{field} exceeds {max_len} chars")
    if check_brackets and not _brackets_balanced(text):
        # 交给安全门返回 conflict/security_violation，而不是在括号失衡处拼出语法逃逸
        return text.strip()
    return text.strip()


def validate_request(req: Any) -> dict[str, Any]:
    if not isinstance(req, dict):
        raise FreeStatementError("request must be a JSON object")
    if req.get("schema") != REQUEST_SCHEMA:
        raise FreeStatementError(f"unsupported schema {req.get('schema')!r}; expected {REQUEST_SCHEMA}")
    case_id = req.get("case_id")
    if not isinstance(case_id, str) or not case_id.strip() or len(case_id) > 128:
        raise FreeStatementError("case_id must be a non-empty string (<= 128 chars)")
    mode = req.get("mode", "primitive")
    if mode not in ("primitive", "slot"):
        raise FreeStatementError(f"mode must be 'primitive' or 'slot', got {mode!r}")

    var_binders = req.get("var_binders", [])
    if not isinstance(var_binders, list):
        raise FreeStatementError("var_binders must be a list")
    clean_vars: list[dict[str, str]] = []
    for i, v in enumerate(var_binders):
        if not isinstance(v, dict) or not _IDENT_RE.fullmatch(str(v.get("name", ""))):
            raise FreeStatementError(f"var_binders[{i}].name invalid")
        clean_vars.append({"name": v["name"], "type": _safe_expr(v.get("type"), f"var_binders[{i}].type", check_brackets=True)})

    context = req.get("context", [])
    if not isinstance(context, list):
        raise FreeStatementError("context must be a list")
    clean_ctx: list[dict[str, str]] = []
    seen_ctx_names: set[str] = set()
    for i, c in enumerate(context):
        if not isinstance(c, dict):
            raise FreeStatementError(f"context[{i}] must be an object")
        name = str(c.get("name", ""))
        if not _IDENT_RE.fullmatch(name):
            raise FreeStatementError(f"context[{i}].name invalid: {name!r}")
        if name in seen_ctx_names or name == "h_bridge":
            raise FreeStatementError(f"context[{i}].name duplicate or reserved: {name!r}")
        seen_ctx_names.add(name)
        clean_ctx.append({"name": name, "type": _safe_expr(c.get("type"), f"context[{i}].type", check_brackets=True)})

    bridge = req.get("bridge")
    if not isinstance(bridge, dict):
        raise FreeStatementError("bridge must be an object")
    premises = bridge.get("premises")
    if not isinstance(premises, list) or not all(isinstance(p, str) for p in premises):
        raise FreeStatementError("bridge.premises must be a list of strings")
    clean_prems = [_safe_expr(p, f"bridge.premises[{i}]", check_brackets=True) for i, p in enumerate(premises)]
    clean_conc = _safe_expr(bridge.get("conclusion"), "bridge.conclusion", check_brackets=True)
    clean_goal = _safe_expr(req.get("goal"), "goal", check_brackets=True)

    hidden = req.get("hidden_declarations", [])
    if not isinstance(hidden, list) or not all(isinstance(h, str) and _DECL_NAME_RE.fullmatch(h) for h in hidden):
        raise FreeStatementError("hidden_declarations must be a list of valid Lean declaration names")

    allowed_ev = req.get("allowed_evidence", [])
    if not isinstance(allowed_ev, list) or not all(isinstance(e, str) and _DECL_NAME_RE.fullmatch(e) for e in allowed_ev):
        raise FreeStatementError("allowed_evidence must be a list of valid Lean declaration names")

    proof_hints = req.get("proof_hints") or {}
    if not isinstance(proof_hints, dict):
        raise FreeStatementError("proof_hints must be an object")
    clean_hints: dict[str, Any] = {}
    if proof_hints.get("goal_proof") is not None:
        clean_hints["goal_proof"] = _safe_expr(proof_hints["goal_proof"], "proof_hints.goal_proof", MAX_PROOF_CHARS)
    if proof_hints.get("bridge_proof") is not None:
        clean_hints["bridge_proof"] = _safe_expr(proof_hints["bridge_proof"], "proof_hints.bridge_proof", MAX_PROOF_CHARS)
    if proof_hints.get("premise_proofs") is not None:
        pp = proof_hints["premise_proofs"]
        if not isinstance(pp, list) or len(pp) != len(clean_prems):
            raise FreeStatementError("proof_hints.premise_proofs length must match bridge.premises")
        clean_hints["premise_proofs"] = [
            None if x is None else _safe_expr(x, f"proof_hints.premise_proofs[{i}]", MAX_PROOF_CHARS)
            for i, x in enumerate(pp)
        ]

    slot_path_raw = req.get("slot_path")
    return {
        "schema": REQUEST_SCHEMA,
        "case_id": case_id.strip(),
        "mode": mode,
        "slot_path": str(slot_path_raw) if slot_path_raw else None,
        "var_binders": clean_vars,
        "context": clean_ctx,
        "bridge": {"premises": clean_prems, "conclusion": clean_conc},
        "goal": clean_goal,
        "hidden_declarations": sorted(set(hidden)),
        "allowed_evidence": sorted(set(allowed_ev)),
        "proof_hints": clean_hints,
        "check_premises_from_context": bool(req.get("check_premises_from_context", True)),
        "check_minimality": bool(req.get("check_minimality", False)),
        "verify_bridge_self_proof": bool(req.get("verify_bridge_self_proof", False)),
        "require_bridge_used": bool(req.get("require_bridge_used", True)),
        "allow_full_context_bridge": bool(req.get("allow_full_context_bridge", False)),
        "timeout_secs": int(req.get("timeout_secs", 120)),
    }


def static_security_findings(req: dict[str, Any]) -> list[str]:
    findings: list[str] = []
    for i, v in enumerate(req["var_binders"]):
        findings.extend(scan_forbidden(v["type"], f"var_binders[{i}].type"))
        if not _brackets_balanced(v["type"]):
            findings.append(f"var_binders[{i}].type:unbalanced_brackets")
    for i, c in enumerate(req["context"]):
        findings.extend(scan_forbidden(c["type"], f"context[{i}].type"))
        if not _brackets_balanced(c["type"]):
            findings.append(f"context[{i}].type:unbalanced_brackets")
    for i, p in enumerate(req["bridge"]["premises"]):
        findings.extend(scan_forbidden(p, f"bridge.premises[{i}]"))
        if not _brackets_balanced(p):
            findings.append(f"bridge.premises[{i}]:unbalanced_brackets")
    findings.extend(scan_forbidden(req["bridge"]["conclusion"], "bridge.conclusion"))
    if not _brackets_balanced(req["bridge"]["conclusion"]):
        findings.append("bridge.conclusion:unbalanced_brackets")
    findings.extend(scan_forbidden(req["goal"], "goal"))
    if not _brackets_balanced(req["goal"]):
        findings.append("goal:unbalanced_brackets")
    hints = req["proof_hints"]
    if "goal_proof" in hints:
        findings.extend(scan_forbidden(hints["goal_proof"], "proof_hints.goal_proof"))
    if "bridge_proof" in hints:
        findings.extend(scan_forbidden(hints["bridge_proof"], "proof_hints.bridge_proof"))
    for i, pp in enumerate(hints.get("premise_proofs") or []):
        if pp is not None:
            findings.extend(scan_forbidden(pp, f"proof_hints.premise_proofs[{i}]"))
    return findings


def v4_degeneracy_reason(req: dict[str, Any]) -> str | None:
    """V4 反退化检查：拦截空前提桥、全量照抄上下文重述目标的空心桥、以及零推进回显。"""
    prems = req["bridge"]["premises"]
    if not prems:
        return "v4_empty_premises"
    conc_norm = norm_stmt(req["bridge"]["conclusion"])
    goal_norm = norm_stmt(req["goal"])
    ctx_norms = {norm_stmt(c["type"]) for c in req["context"]}
    prem_norms = {norm_stmt(p) for p in prems}

    if conc_norm in ctx_norms and conc_norm != goal_norm:
        return "v4_trivial_premise_echo"
    if (
        not req["allow_full_context_bridge"]
        and ctx_norms
        and prem_norms == ctx_norms
        and conc_norm == goal_norm
    ):
        return "v4_trivial_restatement"
    if len(prems) == 1 and conc_norm in prem_norms:
        return "v4_trivial_identity"
    return None


def _lean_env(lean_path: Path | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _KEEP_ENV}
    if lean_path is not None:
        env["LEAN_PATH"] = str(lean_path)
    return env


def resolve_lean_cmd(slot: dict[str, Any] | None = None, explicit_bin: str | Path | None = None) -> list[str]:
    cand = str(explicit_bin) if explicit_bin else os.environ.get("PM_LEAN_BIN")
    if cand:
        cmd = [cand]
    else:
        elan = shutil.which("elan")
        if elan is None:
            lean_on_path = shutil.which("lean")
            if lean_on_path is None:
                raise FreeLeanUnavailable("neither PM_LEAN_BIN, elan, nor lean found")
            cmd = [lean_on_path]
        elif slot is not None:
            cmd = [elan, "run", slot["lean_toolchain"], "lean"]
        else:
            cmd = [elan, "run", "stable", "lean"]
    try:
        out = subprocess.run([*cmd, "--version"], capture_output=True, encoding="utf-8", errors="replace", timeout=30, env=_lean_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise FreeLeanUnavailable(f"cannot execute Lean: {exc}") from exc
    if out.returncode != 0:
        raise FreeLeanUnavailable(f"Lean --version failed: {out.stderr.strip()}")
    if slot is not None:
        ver_text = out.stdout
        if f"version {slot['lean_version']}," not in ver_text or slot["lean_githash"] not in ver_text:
            raise FreeLeanUnavailable(f"Lean version does not match slot {slot['slot_id']}: {ver_text.strip()!r}")
    return cmd


def _ensure_within_root(path: Path, root: Path, label: str) -> Path:
    root_res = root.resolve()
    if path.is_symlink():
        raise FreeStatementError(f"{label} must not be a symlink: {path}")
    res = path.resolve()
    try:
        res.relative_to(root_res)
    except ValueError as exc:
        raise FreeStatementError(f"{label} escapes repo_root: {path}") from exc
    return res


def _load_slot_verified(slot_path: Path, repo_root: Path) -> dict[str, Any]:
    checked_slot = _ensure_within_root(slot_path, repo_root, "slot_path")
    slot = load_json_strict(checked_slot)
    for m in slot.get("modules", []):
        rel = str(m.get("path", ""))
        if not rel or rel.startswith(("/", "\\")) or ".." in Path(rel).parts or ":" in rel:
            raise FreeStatementError(f"unsafe module path in slot: {rel!r}")
        src = _ensure_within_root(repo_root / rel, repo_root, f"slot module {m.get('module')}")
        if not src.is_file():
            raise FreeStatementError(f"slot module missing: {rel}")
        actual = sha256_hex(src.read_bytes())
        if actual != m["sha256"]:
            raise FreeStatementError(f"slot module SHA-256 mismatch for {m['module']}: {actual} != {m['sha256']}")
    return slot


def _build_slot_oleans(cmd: list[str], slot: dict[str, Any], repo_root: Path, out_dir: Path, timeout: int) -> list[str]:
    """按固定槽位源码在隔离临时目录只读编译 `.olean`，返回已编译模块名列表。"""
    modules: list[str] = []
    for m in slot["modules"]:
        src = repo_root / m["path"]
        mod = m["module"]
        dst_src = out_dir / f"{mod}.lean"
        shutil.copyfile(src, dst_src)
        dst_olean = out_dir / f"{mod}.olean"
        run = subprocess.run(
            [*cmd, "-R", str(out_dir), "-o", str(dst_olean), str(dst_src)],
            cwd=str(out_dir),
            env=_lean_env(out_dir),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if run.returncode != 0:
            raise FreeStatementError(f"failed to compile slot module {mod}: {(run.stdout + run.stderr)[:1200]}")
        modules.append(mod)
    return modules


def _arrow_chain(premises: list[str], conclusion: str) -> str:
    if not premises:
        return f"({conclusion})"
    out = f"({conclusion})"
    for p in reversed(premises):
        out = f"({p}) → {out}"
    return out


def _var_binder_str(vars_: list[dict[str, str]]) -> str:
    return " ".join(f"({v['name']} : {v['type']})" for v in vars_)


def _ctx_binder_str(ctx: list[dict[str, str]]) -> str:
    return " ".join(f"({c['name']} : {c['type']})" for c in ctx)


def _lean_name_list(names: list[str]) -> str:
    if not names:
        return "#[]"
    return "#[" + ", ".join(f"`{n}" for n in names) + "]"


def _format_tactic_block(tactic: str, indent: str = "  ") -> str:
    lines = tactic.replace("\r\n", "\n").splitlines()
    return "\n".join(indent + ln for ln in lines)


# Lean 4.36 原生强语义化简与消费审计模板（消除 fun_discard / match_discard / id_fun_discard / let 死分支 / Eq.refl 假消费）
_LEAN_AUDIT_HELPERS = r"""
private partial def collectClosure (env : Environment) (roots : Array Name) : NameSet :=
  Id.run do
    let mut seen : NameSet := {}
    let mut stack : Array Name := roots
    while !stack.isEmpty do
      let n := stack.back!
      stack := stack.pop
      if seen.contains n then continue
      seen := seen.insert n
      if let some info := env.find? n then
        match info with
        | .axiomInfo _ => pure ()
        | .thmInfo t =>
          for c in t.type.getUsedConstants do
            if !seen.contains c then stack := stack.push c
          for c in t.value.getUsedConstants do
            if !seen.contains c then stack := stack.push c
        | .defnInfo d =>
          for c in d.type.getUsedConstants do
            if !seen.contains c then stack := stack.push c
          for c in d.value.getUsedConstants do
            if !seen.contains c then stack := stack.push c
        | .opaqueInfo o =>
          for c in o.type.getUsedConstants do
            if !seen.contains c then stack := stack.push c
          for c in o.value.getUsedConstants do
            if !seen.contains c then stack := stack.push c
        | _ =>
          for c in info.type.getUsedConstants do
            if !seen.contains c then stack := stack.push c
    return seen

private def isTransparentWrapper (n : Name) : Bool :=
  n == `id || n == `Function.id || n == `Function.const || n == `Function.comp || n == `flip
    || n == `dite || n == `ite || n == `Eq.ndrec || n == `Eq.rec
    || n == `And.left || n == `And.right
    || n == `Prod.fst || n == `Prod.snd
    || n == `PProd.fst || n == `PProd.snd
    || n == `Subtype.val
    || n.components.any (fun p => p.toString.startsWith "match_")

/-- 强 βδζ 不动点化简：对 `letE` 做 ζ-展开、对 `lam` 应用做 β-归约、
    对 `id`/`Function.const`/`Function.comp`/`flip`/`match_*` 等透明包装函数直接 δ-展开定义体。
    彻底消除 `fun_discard`、`match_discard`、`id_fun_discard`、`let_used_in_dead_branch`、
    `have_used_in_eq_refl`、`let_shadow` 及多层套娃绕过。 -/
private partial def stripNoise (env : Environment) (e : Expr) : Expr :=
  match e with
  | .mdata _ inner => stripNoise env inner
  | .letE _ _ v b _ =>
    stripNoise env (b.instantiate1 v)
  | .app _ _ =>
    let head := e.getAppFn
    let rawArgs := e.getAppArgs
    let head' := stripNoise env head
    let args := rawArgs.map (stripNoise env)
    match head' with
    | .lam _ _ body _ =>
      if args.size >= 1 then
        let reduced := body.instantiate1 args[0]!
        let rest := args.extract 1 args.size
        stripNoise env (mkAppN reduced rest)
      else head'
    | .const n ls =>
      if isTransparentWrapper n then
        match env.find? n with
        | some (.defnInfo d) =>
          let body := d.value.instantiateLevelParams d.levelParams ls
          stripNoise env (mkAppN body args)
        | some (.thmInfo t) =>
          let body := t.value.instantiateLevelParams t.levelParams ls
          stripNoise env (mkAppN body args)
        | _ => mkAppN head' args
      else
        mkAppN head' args
    | _ =>
      mkAppN head' args
  | .lam n t b bi =>
    .lam n (stripNoise env t) (stripNoise env b) bi
  | .forallE n t b bi =>
    .forallE n (stripNoise env t) (stripNoise env b) bi
  | .proj s i inner =>
    let inner' := stripNoise env inner
    let head := inner'.getAppFn
    let args := inner'.getAppArgs
    match head with
    | .const ctorName _ =>
      match env.find? ctorName with
      | some (.ctorInfo ci) =>
        let fieldIdx := ci.numParams + i
        if fieldIdx < args.size then
          stripNoise env args[fieldIdx]!
        else
          .proj s i inner'
      | _ => .proj s i inner'
    | _ => .proj s i inner'
  | other => other

private partial def stripNoiseFix (env : Environment) (e : Expr) (fuel : Nat := 24) : Expr :=
  match fuel with
  | 0 => e
  | n + 1 =>
    let e' := stripNoise env e
    if e' == e then e else stripNoiseFix env e' n

private partial def exprUsesGo (target : FVarId) (x : Expr) : Bool :=
  match x with
  | .fvar fid => fid == target
  | .app f a =>
    let head := x.getAppFn
    let args := x.getAppArgs
    -- 若是 `Eq.refl _ target`，不算实质消费
    if (head.isConstOf `Eq.refl || head.isConstOf `rfl) && args.any (fun arg => arg == .fvar target) then
      false
    else
      match f with
      | .lam _ _ body _ => exprUsesGo target (body.instantiate1 a)
      | _ => exprUsesGo target f || exprUsesGo target a
  | .lam _ t b _ => exprUsesGo target t || exprUsesGo target b
  | .forallE _ t b _ => exprUsesGo target t || exprUsesGo target b
  | .letE _ t v b _ => exprUsesGo target t || exprUsesGo target (b.instantiate1 v)
  | .mdata _ inner => exprUsesGo target inner
  | .proj _ _ inner => exprUsesGo target inner
  | _ => false

/-- 检查 `target` 是否被实质消费：
    先做 βδζ 不动点化简，再检查 `target` 是否真正出现在证明项主体中。 -/
private def exprUsesFVarSubstantively (env : Environment) (target : FVarId) (e : Expr) : Bool :=
  let reduced := stripNoiseFix env e
  exprUsesGo target reduced

private def collectDeclAxioms (env : Environment) (declName : Name) (allowedAx : Array Name) :
    MetaM (Array String × Array String × NameSet) := do
  let some (.thmInfo info) := env.find? declName
    | throwError "missing theorem {declName}"
  let cl := collectClosure env (info.value.getUsedConstants ++ info.type.getUsedConstants)
  let mut allAx : Array String := #[]
  let mut badAx : Array String := #[]
  for c in cl.toList do
    if let some (.axiomInfo _) := env.find? c then
      let cs := c.toString
      allAx := allAx.push cs
      if !allowedAx.contains c then
        badAx := badAx.push cs
  return (allAx, badAx, cl)

private def checkDecl (env : Environment) (declName : Name) (hidden : Array Name) (allowedAx : Array Name)
    (checkBridgeParam : Bool) (bridgeParamIdx : Nat) : MetaM (Bool × Array String × Array String × Array String × Bool) := do
  let some (.thmInfo info) := env.find? declName
    | throwError "missing theorem {declName}"
  let mut usedBridge := !checkBridgeParam
  if checkBridgeParam then
    usedBridge ← lambdaTelescope info.value fun xs body => do
      if bridgeParamIdx < xs.size then
        let bf := xs[bridgeParamIdx]!.fvarId!
        pure (exprUsesFVarSubstantively env bf body)
      else
        pure false
  let (allAx, badAxioms, cl) ← collectDeclAxioms env declName allowedAx
  let mut hiddenHits : Array String := #[]
  for c in cl.toList do
    if hidden.contains c then
      hiddenHits := hiddenHits.push c.toString
  let ok := hiddenHits.isEmpty && badAxioms.isEmpty && usedBridge
  return (ok, allAx, badAxioms, hiddenHits, usedBridge)
"""


def generate_lean_check_source(
    req: dict[str, Any],
    slot_modules: list[str],
    *,
    self_only: bool = False,
    audit_marker: str = "PM725_AUDIT_JSON:",
) -> str:
    """生成受控的 Lean 4.36 内核核验脚本。`self_only=True` 仅验证桥接引理自身（用于最小性消融）。"""
    vb = _var_binder_str(req["var_binders"])
    cb = _ctx_binder_str(req["context"])
    prems = req["bridge"]["premises"]
    conc = req["bridge"]["conclusion"]
    goal = req["goal"]
    bridge_prop = _arrow_chain(prems, conc)
    hints = req["proof_hints"]
    default_tac = "first | assumption | rfl | omega | decide | simp_all"

    header = "\n".join(["import Lean", *[f"import {m}" for m in slot_modules]])
    hidden_arr = _lean_name_list(req["hidden_declarations"])
    allowed_axioms_arr = _lean_name_list(sorted(ALLOWED_AXIOMS))

    if self_only:
        btac = hints.get("bridge_proof") or (
            f"intro {' '.join(f'_hp{i}' for i in range(len(prems)))}; "
            f"first | assumption | rfl | omega | decide | simp_all | (try simp_all [Nat.add_comm, Int.add_comm])"
        )
        return f"""{header}

namespace PM725FreeCheck

theorem pm725_bridge_self {vb} : {bridge_prop} := by
{_format_tactic_block(btac)}

section PM725AuditInternal
open Lean Meta
{_LEAN_AUDIT_HELPERS}

#eval show MetaM Unit from do
  let env ← getEnv
  let hidden : Array Name := {hidden_arr}
  let allowedAx : Array Name := {allowed_axioms_arr}
  let (sOk, sAx, sBad, sHid, _) ← checkDecl env `PM725FreeCheck.pm725_bridge_self hidden allowedAx false 0
  let j := Json.mkObj [
    ("bridge_self_ok", toJson sOk),
    ("axioms", toJson sAx),
    ("disallowed_axioms", toJson sBad),
    ("hidden_hits", toJson sHid)
  ]
  IO.println ("{audit_marker}" ++ j.compress)
end PM725AuditInternal

end PM725FreeCheck
"""

    prem_checks: list[str] = []
    if req["check_premises_from_context"]:
        p_proofs = hints.get("premise_proofs") or [None] * len(prems)
        for i, (p, tac) in enumerate(zip(prems, p_proofs)):
            body_tac = tac if tac is not None else default_tac
            prem_checks.append(
                f"theorem pm725_prem_{i} {vb} {cb} : ({p}) := by\n{_format_tactic_block(body_tac)}"
            )

    goal_tac = hints.get("goal_proof")
    if goal_tac is None:
        ctx_names = " ".join(c["name"] for c in req["context"])
        prem_calls = [f"(by {default_tac})" for _ in prems]
        app_expr = " ".join(["h_bridge", *prem_calls])
        goal_tac = (
            f"first\n"
            f"  | exact {app_expr}\n"
            f"  | (have h_b := {app_expr}; first | exact h_b | (exact h_b {ctx_names}) | omega | simp_all)\n"
            f"  | (apply h_bridge <;> first | assumption | rfl | omega | decide | simp_all)"
        )

    bridge_self_block = ""
    if req["verify_bridge_self_proof"]:
        btac = hints.get("bridge_proof") or f"intro {' '.join(f'_hp{i}' for i in range(len(prems)))}; first | assumption | rfl | omega | decide | simp_all"
        bridge_self_block = f"theorem pm725_bridge_self {vb} : {bridge_prop} := by\n{_format_tactic_block(btac)}"

    req_used = "true" if req["require_bridge_used"] else "false"
    check_self = "true" if req["verify_bridge_self_proof"] else "false"
    check_prems = "true" if req["check_premises_from_context"] else "false"
    num_prems = len(prems)

    return f"""{header}

namespace PM725FreeCheck

{chr(10).join(prem_checks)}

theorem pm725_goal_check {vb} {cb} (h_bridge : {bridge_prop}) : ({goal}) := by
{_format_tactic_block(goal_tac)}

{bridge_self_block}

section PM725AuditInternal
open Lean Meta
{_LEAN_AUDIT_HELPERS}

#eval show MetaM Unit from do
  let env ← getEnv
  let hidden : Array Name := {hidden_arr}
  let allowedAx : Array Name := {allowed_axioms_arr}
  let bridgeIdx := {len(req['var_binders']) + len(req['context'])}
  let (gOk, gAx, gBadAx, gHid, gUsed) ← checkDecl env `PM725FreeCheck.pm725_goal_check hidden allowedAx {req_used} bridgeIdx
  let mut allAx : Array String := gAx
  let mut allBadAx : Array String := gBadAx
  let mut allHid : Array String := gHid
  let mut premsOk : Bool := true
  if {check_prems} then
    for i in [0:{num_prems}] do
      let pn := Name.mkSimple s!"pm725_prem_{{i}}"
      let fn := `PM725FreeCheck ++ pn
      let (pOk, pAx, pBadAx, pHid, _) ← checkDecl env fn hidden allowedAx false 0
      if !pOk then premsOk := false
      allAx := allAx ++ pAx
      allBadAx := allBadAx ++ pBadAx
      allHid := allHid ++ pHid
  let mut selfOk : Bool := true
  if {check_self} then
    let (sOk, sAx, sBadAx, sHid, _) ← checkDecl env `PM725FreeCheck.pm725_bridge_self hidden allowedAx false 0
    selfOk := sOk
    allAx := allAx ++ sAx
    allBadAx := allBadAx ++ sBadAx
    allHid := allHid ++ sHid
  let j := Json.mkObj [
    ("goal_ok", toJson gOk),
    ("bridge_used", toJson gUsed),
    ("premises_ok", toJson premsOk),
    ("bridge_self_ok", toJson selfOk),
    ("axioms", toJson allAx),
    ("disallowed_axioms", toJson allBadAx),
    ("hidden_hits", toJson allHid)
  ]
  IO.println ("{audit_marker}" ++ j.compress)
end PM725AuditInternal

end PM725FreeCheck
"""


def _parse_audit_json(stdout: str, audit_marker: str = "PM725_AUDIT_JSON:") -> dict[str, Any] | None:
    hits = [line for line in stdout.splitlines() if line.startswith(audit_marker)]
    if len(hits) != 1:
        return None
    raw = hits[0][len(audit_marker):].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _adapt_intro_proof_drop(orig_proof: str | None, drop_index: int) -> str | None:
    """当原 bridge_proof 以 `intro h0 h1 ...; body` 开头时，尝试删去对应参数以做公平消融。"""
    if not orig_proof:
        return None
    m = re.match(r"^\s*intro\s+([^;\n]+)[;\n]\s*(.+)$", orig_proof, re.S)
    if not m:
        return None
    names = m.group(1).split()
    body = m.group(2).strip()
    if drop_index >= len(names):
        return None
    dropped = names[drop_index]
    # 若原证明体引用了被删参数名（非 `_`），不能安全机械适配
    if dropped != "_" and re.search(rf"\b{re.escape(dropped)}\b", body):
        return None
    kept = [n for j, n in enumerate(names) if j != drop_index]
    return f"intro {' '.join(kept)}; {body}" if kept else body


def _run_minimality_probe(
    req: dict[str, Any],
    cmd: list[str],
    slot_modules: list[str],
    work_dir: Path,
    timeout: int,
) -> list[dict[str, Any]]:
    """独立只跑 `pm725_bridge_self` 消融探测，避免假阳性 `necessary=True`。"""
    prems = req["bridge"]["premises"]
    if len(prems) <= 1 or not req["verify_bridge_self_proof"]:
        return [{"index": i, "necessary": None, "status": "skipped_self_proof_off_or_single"} for i in range(len(prems))]
    orig_bproof = req["proof_hints"].get("bridge_proof")
    results: list[dict[str, Any]] = []
    for i in range(len(prems)):
        reduced = dict(req)
        reduced["bridge"] = {"premises": [p for j, p in enumerate(prems) if j != i], "conclusion": req["bridge"]["conclusion"]}
        adapted = _adapt_intro_proof_drop(orig_bproof, i)
        reduced["proof_hints"] = {"bridge_proof": adapted} if adapted else {}
        audit_marker = f"PM725_AUDIT_{secrets.token_hex(16)}:"
        lean_src = generate_lean_check_source(reduced, slot_modules, self_only=True, audit_marker=audit_marker)
        probe_file = work_dir / f"min_probe_{i}.lean"
        probe_file.write_text(lean_src, encoding="utf-8", newline="\n")
        try:
            run = subprocess.run(
                [*cmd, str(probe_file)],
                cwd=str(work_dir),
                env=_lean_env(work_dir),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            results.append({"index": i, "necessary": None, "status": "inconclusive_timeout"})
            continue
        if run.returncode == 0:
            audit = _parse_audit_json(run.stdout, audit_marker=audit_marker)
            if audit and bool(audit.get("bridge_self_ok")) and not (audit.get("disallowed_axioms") or []) and not (audit.get("hidden_hits") or []):
                results.append({"index": i, "necessary": False, "status": "redundant_proved_without_premise", "dropped_probe_rc": 0})
                continue
        # 策略未闭合不等于数学不可证，因此保守标 `inconclusive_unproved_without_premise`（绝不制造假阳性 necessary=True）
        results.append(
            {
                "index": i,
                "necessary": None,
                "status": "inconclusive_unproved_without_premise",
                "dropped_probe_rc": run.returncode,
            }
        )
    return results


def _prepare_cached_oleans(
    cmd: list[str],
    slot: dict[str, Any],
    repo_root: Path,
    work_dir: Path,
    olean_cache_dir: Path | None,
    timeout: int,
) -> list[str]:
    if olean_cache_dir is None:
        return _build_slot_oleans(cmd, slot, repo_root, work_dir, timeout)
    if olean_cache_dir.is_symlink():
        raise FreeStatementError("olean_cache_dir must not be a symlink")
    olean_cache_dir.mkdir(parents=True, exist_ok=True)
    cache_key = sha256_hex(
        canonical_bytes(
            {
                "slot_id": slot.get("slot_id"),
                "lean_version": slot.get("lean_version"),
                "lean_githash": slot.get("lean_githash"),
                "modules": slot.get("modules"),
            }
        )
    )
    cached = olean_cache_dir / cache_key
    manifest_path = cached / "manifest.json"
    if cached.is_dir() and not cached.is_symlink() and manifest_path.is_file() and not manifest_path.is_symlink():
        try:
            manifest = load_json_strict(manifest_path)
            if all(
                not (cached / f"{m['module']}.olean").is_symlink()
                and (cached / f"{m['module']}.olean").is_file()
                and sha256_hex((cached / f"{m['module']}.olean").read_bytes()) == manifest.get(m["module"])
                for m in slot["modules"]
            ):
                for m in slot["modules"]:
                    shutil.copy2(cached / f"{m['module']}.olean", work_dir / f"{m['module']}.olean")
                return [m["module"] for m in slot["modules"]]
        except (OSError, FreeStatementError):
            pass

    slot_modules = _build_slot_oleans(cmd, slot, repo_root, work_dir, timeout)
    cached.mkdir(parents=True, exist_ok=True)
    manifest_out: dict[str, str] = {}
    for mod in slot_modules:
        src = work_dir / f"{mod}.olean"
        shutil.copy2(src, cached / f"{mod}.olean")
        manifest_out[mod] = sha256_hex(src.read_bytes())
    manifest_path.write_text(json.dumps(manifest_out, sort_keys=True, indent=2) + "\n", encoding="utf-8", newline="\n")
    return slot_modules


def verify_free_statement(
    request: dict[str, Any],
    *,
    lean_bin: str | Path | None = None,
    repo_root: Path = REPO_ROOT,
    olean_cache_dir: Path | None = None,
) -> dict[str, Any]:
    """执行完整自由陈述四重核验，返回规范化结果字典（带 `result_sha256`）。"""
    t0 = time.perf_counter_ns()
    req = validate_request(request)

    def finalize(verdict: str, reason: str, details: dict[str, Any]) -> dict[str, Any]:
        ms = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
        body = {
            "schema": RESULT_SCHEMA,
            "case_id": req["case_id"],
            "mode": req["mode"],
            "verdict": verdict,
            "reason": reason,
            "kernel_verified": verdict == "supported",
            "bridge_self_verified": bool(verdict == "supported" and req["verify_bridge_self_proof"] and details.get("bridge_self_ok")),
            "bridge_sha256": digest_obj(req["bridge"]),
            "duration_ms": int(ms),
            **details,
        }
        body["result_sha256"] = digest_obj(body)
        return body

    # 1) 静态安全门（不调用 Lean）
    sec_hits = static_security_findings(req)
    if sec_hits:
        return finalize("conflict", "security_violation", {"security_findings": sec_hits, "axioms": [], "hidden_hits": []})

    # 2) V4 反退化检查（不调用 Lean）
    v4_reason = v4_degeneracy_reason(req)
    if v4_reason is not None:
        return finalize("conflict", v4_reason, {"security_findings": [], "axioms": [], "hidden_hits": []})

    # 3) 解析 Lean 4.36 与可选槽位
    slot: dict[str, Any] | None = None
    if req["mode"] == "slot":
        sp = Path(req["slot_path"]) if req["slot_path"] else DEFAULT_SLOT
        slot = _load_slot_verified(sp, repo_root)
    cmd = resolve_lean_cmd(slot=slot, explicit_bin=lean_bin)

    with tempfile.TemporaryDirectory(prefix="pm725-free-stmt-") as td:
        work_dir = Path(td)
        slot_modules: list[str] = []
        if slot is not None:
            slot_modules = _prepare_cached_oleans(cmd, slot, repo_root, work_dir, olean_cache_dir, req["timeout_secs"])

        audit_marker = f"PM725_AUDIT_{secrets.token_hex(16)}:"
        lean_src = generate_lean_check_source(req, slot_modules, audit_marker=audit_marker)
        src_path = work_dir / "FreeCheck.lean"
        src_path.write_text(lean_src, encoding="utf-8", newline="\n")
        try:
            proc = subprocess.run(
                [*cmd, str(src_path)],
                cwd=str(work_dir),
                env=_lean_env(work_dir),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=req["timeout_secs"],
            )
        except subprocess.TimeoutExpired:
            return finalize("insufficient", "timeout", {"security_findings": [], "axioms": [], "hidden_hits": []})

        if proc.returncode != 0:
            err_tail = (proc.stdout + "\n" + proc.stderr).strip()[-1500:]
            return finalize(
                "insufficient",
                "kernel_rejected",
                {"security_findings": [], "axioms": [], "hidden_hits": [], "lean_error": err_tail},
            )

        audit = _parse_audit_json(proc.stdout, audit_marker=audit_marker)
        if audit is None:
            return finalize("insufficient", "missing_audit_output", {"security_findings": [], "axioms": [], "hidden_hits": []})

        axioms = sorted(set(audit.get("axioms") or []))
        bad_axioms = sorted(set(audit.get("disallowed_axioms") or []))
        extra_bad = sorted(a for a in axioms if a not in ALLOWED_AXIOMS)
        if extra_bad:
            bad_axioms = sorted(set(bad_axioms) | set(extra_bad))
        hidden_hits = sorted(set(audit.get("hidden_hits") or []))
        bridge_used = bool(audit.get("bridge_used"))
        premises_ok = bool(audit.get("premises_ok"))
        self_ok = bool(audit.get("bridge_self_ok"))

        details: dict[str, Any] = {
            "security_findings": [],
            "axioms": axioms,
            "disallowed_axioms": bad_axioms,
            "hidden_hits": hidden_hits,
            "bridge_used": bridge_used,
            "premises_ok": premises_ok,
            "bridge_self_ok": self_ok if req["verify_bridge_self_proof"] else False,
            "slot_id": slot["slot_id"] if slot else None,
            "lean_source_sha256": sha256_hex(lean_src.encode("utf-8")),
        }

        if bad_axioms:
            return finalize("conflict", "disallowed_axiom", details)
        if hidden_hits:
            return finalize("conflict", "hidden_dependency", details)
        if req["require_bridge_used"] and not bridge_used:
            return finalize("conflict", "bridge_unused", details)
        if req["check_premises_from_context"] and not premises_ok:
            return finalize("insufficient", "premise_unsupported", details)
        if req["verify_bridge_self_proof"] and not self_ok:
            return finalize("insufficient", "bridge_self_unproved", details)
        if not bool(audit.get("goal_ok")):
            return finalize("insufficient", "goal_check_failed", details)

        if req["check_minimality"]:
            details["minimality"] = _run_minimality_probe(req, cmd, slot_modules, work_dir, req["timeout_secs"])
        final_reason = "kernel_checked" if req["verify_bridge_self_proof"] else "conditional_kernel_checked"
        return finalize("supported", final_reason, details)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="自由数学陈述 Lean 4.36 内核现场核验器（U, S ⊢ D）")
    parser.add_argument("--request", required=True, type=Path, help="请求 JSON 路径")
    parser.add_argument("--out", required=True, type=Path, help="结果 JSON 输出路径")
    parser.add_argument("--lean-bin", help="可选：显式 lean 可执行文件路径")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="仓库根目录")
    parser.add_argument("--olean-cache-dir", type=Path, help="可选：槽位 .olean 缓存目录")
    args = parser.parse_args(argv)
    try:
        req = load_json_strict(args.request)
        res = verify_free_statement(
            req,
            lean_bin=args.lean_bin,
            repo_root=args.repo_root,
            olean_cache_dir=args.olean_cache_dir,
        )
    except FreeLeanUnavailable as exc:
        print(f"NOT RUN: {exc}", file=sys.stderr)
        return 3
    except (FreeStatementError, OSError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"case_id": res["case_id"], "verdict": res["verdict"], "reason": res["reason"], "result_sha256": res["result_sha256"]}, ensure_ascii=False))
    return 0 if res["verdict"] == "supported" else 1


if __name__ == "__main__":
    raise SystemExit(main())
