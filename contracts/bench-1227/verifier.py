#!/usr/bin/env python3
"""1227 研究台（V3.0）Lean 4.36.0 独立核验与三路重放校验器。

复用 `contracts/pm-bridge/local_contract.py` 的 `lean_check`：
- 单文件编译默认限时 60s，显式超时上限为 300s；
- 支持三路重放：① 原始编译 ② 删除依赖引理（确认下游真实报错）③ 常规替代重编（识别平凡包装）。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import Any

_PM_BRIDGE_DIR = Path(__file__).resolve().parents[1] / "pm-bridge"
if str(_PM_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(_PM_BRIDGE_DIR))

import client as pm_bridge
import local_contract  # noqa: E402

# Single-file verification has a bounded circuit breaker.  Callers may raise
# the budget for a known long proof, up to the explicit safety ceiling.
DEFAULT_LEAN_TIMEOUT_SECS = 60.0
MAX_LEAN_TIMEOUT_SECS = 300.0
HARD_MAX_LEAN_TIMEOUT_SECS = 1800.0


def _effective_timeout_bounds() -> tuple[float, float]:
    """允许通过环境变量为 Mathlib 4 核验环境放宽默认与最大编译超时（硬上限 1800s）。"""
    def _parse(name: str, fallback: float) -> float:
        raw = os.environ.get(name, "").strip()
        if not raw:
            return fallback
        try:
            val = float(raw)
        except ValueError:
            return fallback
        if not math.isfinite(val) or val <= 0:
            return fallback
        return min(val, HARD_MAX_LEAN_TIMEOUT_SECS)

    max_secs = max(60.0, _parse("PM1227_LEAN_MAX_TIMEOUT_SECS", MAX_LEAN_TIMEOUT_SECS))
    def_secs = min(max_secs, _parse("PM1227_LEAN_DEFAULT_TIMEOUT_SECS", DEFAULT_LEAN_TIMEOUT_SECS))
    return def_secs, max_secs


# One context per admitted online request. Local CLI and offline callers keep
# their existing per-compilation policy. Never change process-wide env per call.
class LeanAdmissionError(RuntimeError):
    """An online verification could not safely start or complete."""


_ONLINE_LEAN_DEADLINE: ContextVar[float | None] = ContextVar("online_lean_deadline", default=None)
_ONLINE_CANCEL: ContextVar[Callable[[], bool] | None] = ContextVar("online_cancel", default=None)
_ONLINE_SLOT = threading.BoundedSemaphore(1)
_CLEANUP_FAILED = threading.Event()


def _client_gone() -> bool:
    cancelled = _ONLINE_CANCEL.get()
    try:
        return bool(cancelled and cancelled())
    except Exception:
        return True


def check_online_lean() -> None:
    """Recheck while holding the commit lock, before accepting a kernel result."""
    deadline = _ONLINE_LEAN_DEADLINE.get()
    if deadline is None:
        return
    if _CLEANUP_FAILED.is_set():
        raise LeanAdmissionError("lean_cleanup_unconfirmed")
    if _client_gone():
        raise LeanAdmissionError("lean_disconnected")
    if time.monotonic() >= deadline:
        raise LeanAdmissionError("timeout")


@contextmanager
def online_lean_budget(seconds: float, cancelled: Callable[[], bool] | None = None) -> Iterator[None]:
    if not _ONLINE_SLOT.acquire(blocking=False):
        raise LeanAdmissionError("lean_busy")
    token = _ONLINE_LEAN_DEADLINE.set(time.monotonic() + seconds)
    peer = _ONLINE_CANCEL.set(cancelled)
    try:
        check_online_lean()
        yield
    finally:
        _ONLINE_CANCEL.reset(peer)
        _ONLINE_LEAN_DEADLINE.reset(token)
        _ONLINE_SLOT.release()


def _probe_timeout() -> float:
    check_online_lean()
    deadline = _ONLINE_LEAN_DEADLINE.get()
    if deadline is None:
        return 10.0
    left = deadline - time.monotonic()
    if left <= 0:
        raise LeanAdmissionError("timeout")
    return min(10.0, left)


def _budgeted_lean_check(source: str, *, timeout: float, **kwargs: Any) -> dict[str, Any]:
    deadline = _ONLINE_LEAN_DEADLINE.get()
    if deadline is None:
        return local_contract.lean_check(source, timeout=timeout, **kwargs)
    check_online_lean()
    left = min(timeout, deadline - time.monotonic())
    if left <= 0:
        raise LeanAdmissionError("timeout")
    result = local_contract.lean_check(source, timeout=left, online_deadline=deadline,
                                       cancelled=_client_gone, **kwargs)
    reason = result.get("reason")
    if reason == "lean_cleanup_unconfirmed":
        _CLEANUP_FAILED.set()
    check_online_lean()
    if reason in {"timeout", "lean_disconnected", "lean_supervisor_unavailable"}:
        raise LeanAdmissionError(reason)
    return result


_LEAN_VERSION_CACHE: dict[str, str | None] = {}
_LEAN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*")
_DECLARATION = re.compile(
    rf"^\s*(?:@\[[^\]]*\]\s*)*(?:(?:protected|noncomputable|public)\s+)*"
    rf"(?:theorem|lemma|def|opaque|abbrev)\s+({_LEAN_NAME.pattern})"
)
_NAMESPACE = re.compile(rf"^\s*namespace\s+({_LEAN_NAME.pattern})\s*$")
_SECTION = re.compile(rf"^\s*(?:noncomputable\s+)?section(?:\s+({_LEAN_NAME.pattern}))?\s*$")
_END = re.compile(rf"^\s*end(?:\s+({_LEAN_NAME.pattern}))?\s*$")
_PRINT_AXIOMS = re.compile(rf"^[ \t]*#print[ \t]+axioms[ \t]+{_LEAN_NAME.pattern}[ \t]*(?=\r?$)", re.M)
_UNSAFE = re.compile(
    r"\b(?:axiom|constant|opaque|partial|sorry|admit|sorryAx|native_decide|run_cmd|"
    r"run_tac|run_meta|run_elab|by_elab|term_elab|command_elab|tactic_elab|attr_elab|"
    r"elab|elab_rules|elab_as_elim|macro|macro_rules|macro_expander|deriving_handler|"
    r"syntax|unsafe|initialize|builtin_initialize|builtin_init|implemented_by|"
    r"addDecl|addAndCompile|enableInitializersExecution|unsafeBaseIO|importModules|"
    r"skipKernelTC|m4KernelWitness)\b"
    r"|#(?:eval|exit|run|guard_msgs|reduce|check_failure)\b"
    r"|\bset_option\s+debug(?:\.[A-Za-z0-9_']+)*\b"
    r"|@\[[^\]]*\b(?:command_elab|term_elab|tactic|macro|macro_expander|init|builtin_init|"
    r"elab|implemented_by|extern|export|csimp|unsafe)\b[^\]]*\]"
)
_IMPORT_LINE = re.compile(r"^\s*((?:(?:public|private|meta)\s+)*)import\s+(.+?)\s*$", re.M)
_FORBIDDEN_IMPORT_PREFIXES = (
    "Lean",
    "Lake",
    "LeanElab",
    "Init.System",
    "Std.Internal.IO",
)
_FORBIDDEN_IMPORT_SEGMENTS = frozenset({"IO", "FFI", "FilePath", "Process"})
_DEFAULT_ALLOWED_IMPORT_PREFIXES = ("Init", "Std")
_BWRAP_PROBE_CACHE: dict[str, bool] = {}
_PLACEHOLDER = re.compile(r"\b(?:sorry|sorryAx|admit)\b")
_RAW = re.compile(r"(?<![\w'])r(#*)\"")
_CHAR = re.compile(r"(?<![\w'])'(?:\\(?:x[\da-fA-F]{2}|u[\da-fA-F]{4}|.)|[^'\\\n])'")


def _noncode(source: str) -> Iterator[tuple[int, int, str]]:
    """Yield half-open comment and literal spans, keeping interpolated expressions visible."""
    i, n = 0, len(source)
    holes: list[int] = []  # Brace depth for each open interpolation.
    while i < n:
        start = i
        if source.startswith("--", i):
            i = source.find("\n", i + 2)
            if i < 0:
                i = n
            yield start, i, "comment"
        elif source.startswith("/-", i):
            depth = 1
            i += 2
            while depth and i < n:
                if source.startswith("/-", i):
                    depth += 1
                    i += 2
                elif source.startswith("-/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth:
                raise ValueError("unterminated Lean block comment")
            yield start, i, "comment"
        elif source[i] == "«":
            # Quoted identifiers can contain comment delimiters and quotes.
            i = source.find("»", i + 1)
            if i < 0:
                raise ValueError("unterminated Lean identifier")
            i += 1
        elif source[i] == "'" and (char := _CHAR.match(source, i)):
            i = char.end()
            yield start, i, "char"
        elif source[i] == "r" and (raw := _RAW.match(source, i)):
            closer = '"' + raw[1]
            end = source.find(closer, raw.end())
            if end < 0:
                raise ValueError("unterminated Lean raw string")
            i = end + len(closer)
            yield start, i, "raw"
        elif source[i] == '"' or (holes and source[i] == "}" and holes[-1] == 1):
            prev = i - 1
            while prev >= 0 and source[prev].isspace():
                prev -= 1
            interpolated = source[i] == "}" or (prev >= 0 and source[prev] == "!")
            if source[i] == "}":
                holes.pop()
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                elif source[i] == '"':
                    i += 1
                    break
                elif interpolated and source[i] == "{":
                    holes.append(1)
                    i += 1
                    break
                else:
                    i += 1
            else:
                raise ValueError("unterminated Lean string")
            yield start, i, "string"
        else:
            if holes and source[i] in "{}":
                holes[-1] += 1 if source[i] == "{" else -1
            i += 1
    if holes:
        raise ValueError("unterminated Lean interpolation")


def _strip_comments_and_strings(source: str) -> str:
    """Preserve character positions and line endings in the lexical view only."""
    masked = list(source)
    for start, end, _ in _noncode(source):
        masked[start:end] = re.sub(r"[^\r\n]", " ", source[start:end])
    return "".join(masked)


def _allowed_import_prefixes() -> tuple[str, ...]:
    prefixes = list(_DEFAULT_ALLOWED_IMPORT_PREFIXES)
    raw = os.environ.get("PM1227_LEAN_ALLOWED_IMPORTS", "").strip()
    if raw:
        for item in raw.split(","):
            tok = item.strip()
            if tok and tok not in prefixes:
                prefixes.append(tok)
    if os.environ.get("PM1227_LEAN_PROJECT_DIR", "").strip():
        for extra in ("Mathlib", "Batteries", "Aesop"):
            if extra not in prefixes:
                prefixes.append(extra)
    return tuple(prefixes)


def _matches_prefix(mod: str, prefix: str) -> bool:
    return mod == prefix or mod.startswith(prefix + ".")


def _check_imports(stripped: str) -> str | None:
    """严格 import 白名单校验；永久拦截 Lean/Lake/IO 等内部模块与 meta import。"""
    allowed = _allowed_import_prefixes()
    for match in _IMPORT_LINE.finditer(stripped):
        modifiers = match.group(1) or ""
        if re.search(r"\bmeta\b", modifiers):
            return "prohibited_lean_import"
        rest = match.group(2).strip()
        if not rest:
            return "prohibited_lean_import"
        for tok in rest.split():
            mod = tok.strip()
            if mod == "all":
                continue
            if not _LEAN_NAME.fullmatch(mod):
                return "prohibited_lean_import"
            if any(_matches_prefix(mod, bad) for bad in _FORBIDDEN_IMPORT_PREFIXES):
                return "prohibited_lean_import"
            if any(seg in _FORBIDDEN_IMPORT_SEGMENTS for seg in mod.split(".")):
                return "prohibited_lean_import"
            if not any(_matches_prefix(mod, pref) for pref in allowed):
                return "prohibited_lean_import"
    return None


def _prohibited_reason(source: str) -> str | None:
    try:
        stripped = _strip_comments_and_strings(source)
    except ValueError:
        return "prohibited_lean_construct"
    bad_import = _check_imports(stripped)
    if bad_import is not None:
        return bad_import
    if _UNSAFE.search(stripped):
        return "prohibited_lean_construct"
    return None


def _prohibited(source: str) -> bool:
    return _prohibited_reason(source) is not None


def _wrap_in_bwrap_sandbox(cmd: list[str]) -> list[str] | None:
    """Linux 下将 Lean 命令行自动封装进无网、清环境、只读根的 bubblewrap 沙盒。"""
    if not cmd:
        return None
    exe_name = Path(cmd[0]).name
    if exe_name == "bwrap":
        return list(cmd)
    if os.name != "posix" or sys.platform != "linux":
        return None
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    if exe_name not in ("lean", "lean.exe"):
        return None
    import subprocess
    try:
        prefix_raw = subprocess.check_output(
            [cmd[0], "--print-prefix"], text=True, encoding="utf-8", timeout=_probe_timeout(), stderr=subprocess.DEVNULL
        ).strip()
        prefix = Path(prefix_raw)
        if not prefix.is_absolute() or not (prefix / "bin" / "lean").is_file():
            return None
    except Exception:
        return None
    base_args = [
        bwrap,
        "--die-with-parent",
        "--unshare-all",
        "--new-session",
        "--clearenv",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/lib", "/lib",
        "--ro-bind-try", "/lib64", "/lib64",
        "--ro-bind", "/bin", "/bin",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/scratch",
        "--ro-bind", str(prefix), "/opt/lean",
        "--setenv", "PATH", "/opt/lean/bin:/usr/bin:/bin",
        "--setenv", "HOME", "/scratch",
        "--setenv", "TMPDIR", "/scratch",
        "--setenv", "LANG", "C.UTF-8",
        "--chdir", "/scratch",
    ]
    raw_lean_path = os.environ.get("LEAN_PATH", "").strip()
    if raw_lean_path:
        mapped_dirs: list[str] = []
        for idx, part in enumerate(raw_lean_path.split(os.pathsep)):
            p = Path(part.strip()) if part.strip() else None
            if p is not None and p.is_dir():
                mount_point = f"/opt/leanpath_{idx}"
                base_args.extend(["--ro-bind", str(p.resolve()), mount_point])
                mapped_dirs.append(mount_point)
        if mapped_dirs:
            base_args.extend(["--setenv", "LEAN_PATH", ":".join(mapped_dirs)])
    cache_key = f"{bwrap}::{prefix}"
    if cache_key not in _BWRAP_PROBE_CACHE:
        try:
            probe = subprocess.run(
                base_args + ["--", "/opt/lean/bin/lean", "--version"],
                capture_output=True,
                timeout=_probe_timeout(),
                check=False,
            )
            check_online_lean()
            _BWRAP_PROBE_CACHE[cache_key] = probe.returncode == 0
        except LeanAdmissionError:
            raise
        except Exception:
            check_online_lean()
            return None
    if not _BWRAP_PROBE_CACHE[cache_key]:
        return None
    return base_args + ["--", "/opt/lean/bin/lean", *cmd[1:]]


def _verifier_source(source: str) -> str:
    """The frozen bridge also greps raw text for sorry/admit. Adapt only inert occurrences."""
    if not _PLACEHOLDER.search(source):
        return source
    parts = []
    last = 0
    for start, end, kind in _noncode(source):
        token = source[start:end]
        if not _PLACEHOLDER.search(token):
            continue
        parts.append(source[last:start])
        if kind == "comment":
            token = _PLACEHOLDER.sub(lambda m: " " * len(m[0]), token)
        else:
            # Preserve the literal's value, including the exact submitted UTF-8
            # source passed as a quoted argument to ProofProbe for byte ranges.
            if kind == "raw":
                token = json.dumps(token[token.index('"') + 1:token.rindex('"')], ensure_ascii=False)
            token = _PLACEHOLDER.sub(lambda m: (r"\x61" if m[0] == "admit" else r"\x73") + m[0][1:], token)
        parts.append(token)
        last = end
    parts.append(source[last:])
    return "".join(parts)


def _strip_user_axiom_prints(source: str) -> str:
    """Blank only print commands, retaining surrounding comment delimiters."""
    if "#print" not in source:
        return source
    masked = _strip_comments_and_strings(source)
    result = list(source)
    for match in _PRINT_AXIOMS.finditer(masked):
        for index in range(match.start(), match.end()):
            if not masked[index].isspace():
                result[index] = " "
    return "".join(result)


def extract_lean_declarations(source: str) -> list[str]:
    """Track named scopes in order. Only namespaces qualify public names."""
    stack: list[tuple[str, str | None]] = []
    names: list[str] = []
    # A private modifier can be on its own line, separated by documentation.
    code = re.sub(r"\bprivate\s+", "private ", _strip_comments_and_strings(source))
    for line in code.splitlines():
        if namespace := _NAMESPACE.match(line):
            # Lean permits both 'end A.B' and 'end B' followed by 'end A'.
            stack.extend(("namespace", part) for part in namespace[1].split("."))
        elif section := _SECTION.match(line):
            stack.append(("section", section[1]))
        elif end := _END.match(line):
            if not end[1]:
                if stack:
                    stack.pop()
            else:
                parts = end[1].split(".")
                if [name for _, name in stack[-len(parts):]] == parts:
                    del stack[-len(parts):]
        elif declaration := _DECLARATION.match(line):
            name = declaration[1]
            prefix = [part for kind, part in stack if kind == "namespace" and part]
            names.append(name.removeprefix("_root_.") if name.startswith("_root_.")
                         else ".".join([*prefix, name]))
    return names


def _resolve_declaration(source: str, declaration: str | Sequence[str] | None,
                         declarations: Sequence[str] | None) -> tuple[str | None, list[str]]:
    found = extract_lean_declarations(source)
    requested = list(declarations) if declarations is not None else (
        [declaration] if isinstance(declaration, str) else list(declaration or ()))
    for candidate in requested:
        if candidate in found:
            return candidate, found
        matches = [name for name in found if name.endswith("." + candidate)]
        if len(matches) == 1:
            return matches[0], found
    return (requested[0] if requested else (found[-1] if found else None)), found


def _ensure_reason(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("status") != "kernel_checked" and not result.get("reason"):
        result["reason"] = "lean_compile_failed" if result.get("exit_code") else "lean_verification_failed"
    return result


def _resolve_lean_command(explicit: list[str] | None) -> list[str] | None:
    if explicit:
        argv = [os.fspath(arg) for arg in explicit]
    elif command := os.environ.get("LEAN_COMMAND", "").strip():
        lexer = shlex.shlex(command, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        if os.name == "nt":
            lexer.escape = ""  # Preserve Windows path separators while removing quotes.
        argv = list(lexer)
    elif binary := os.environ.get("PM_LEAN_BIN", "").strip():
        if binary[0] in ("'", '"'):
            if len(binary) < 2 or binary[-1] != binary[0]:
                raise ValueError("unmatched executable quote")
            binary = binary[1:-1]
        argv = [binary, "--stdin"]
    elif (proj_dir := os.environ.get("PM1227_LEAN_PROJECT_DIR", "").strip()) and Path(proj_dir).is_dir():
        lake = shutil.which("lake")
        if lake:
            return [lake, "--dir", proj_dir, "env", "lean", "--stdin"]
        path = shutil.which("lean")
        return [path, "--stdin"] if path else None
    else:
        path = shutil.which("lean")
        return [path, "--stdin"] if path else None
    if not argv or not argv[0].strip() or any("\x00" in arg for arg in argv):
        raise ValueError("invalid Lean command")
    return argv


def detect_lean_command(explicit_command: list[str] | None = None) -> list[str] | None:
    """显式参数 > LEAN_COMMAND > PM_LEAN_BIN > PATH。配置有误时不降级。"""
    try:
        return _resolve_lean_command(explicit_command)
    except ValueError:
        return None


def sanitize_lean_command(cmd: Any) -> list[str] | None:
    """脱敏对外返回的 Lean 命令行，避免泄露服务器家目录、用户名或项目绝对路径。"""
    if not isinstance(cmd, list) or not cmd:
        return None
    out: list[str] = []
    redact_next = False
    for idx, raw in enumerate(cmd):
        tok = str(raw)
        if idx == 0:
            base = tok.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
            out.append(base or "lean")
            continue
        if redact_next:
            out.append("<redacted>")
            redact_next = False
            continue
        if tok in ("--dir", "-C"):
            out.append(tok)
            redact_next = True
            continue
        if "/" in tok or "\\" in tok or (len(tok) >= 2 and tok[1] == ":" and tok[0].isalpha()):
            out.append("<redacted>")
        else:
            out.append(tok)
    return out


def sanitize_lean_result(res: dict[str, Any]) -> dict[str, Any]:
    """返回浅拷贝，将顶层与嵌套三路重放结果中的 command 字段统一脱敏。"""
    if not isinstance(res, dict):
        return res
    cleaned = dict(res)
    if "command" in cleaned:
        cleaned["command"] = sanitize_lean_command(cleaned["command"])
    for key in ("original", "removed", "replacement"):
        sub = cleaned.get(key)
        if isinstance(sub, dict) and "command" in sub:
            sub_copy = dict(sub)
            sub_copy["command"] = sanitize_lean_command(sub_copy["command"])
            cleaned[key] = sub_copy
    return cleaned


def _detect_lean_version(cmd: list[str] | None) -> str | None:
    if not cmd:
        return None
    exe = cmd[0]
    if exe in _LEAN_VERSION_CACHE:
        return _LEAN_VERSION_CACHE[exe]
    ver: str | None = None
    try:
        import subprocess
        out = subprocess.check_output(
            [exe, "--version"], text=True, encoding="utf-8", timeout=_probe_timeout(), stderr=subprocess.DEVNULL
        )
        first = out.strip().splitlines()[0].strip() if out.strip() else ""
        if first.startswith("Lean ("):
            ver = first
    except Exception:
        ver = None
    check_online_lean()
    _LEAN_VERSION_CACHE[exe] = ver
    return ver


def _validate_expected_type(expected_type: str) -> str:
    if not isinstance(expected_type, str) or not expected_type.strip():
        raise ValueError("invalid_expected_type")
    text = expected_type.replace("\r\n", "\n").strip()
    if any(tok in text for tok in (":=", "--", "/-", "-/", "\x00")):
        raise ValueError("invalid_expected_type")
    if _prohibited(text):
        raise ValueError("prohibited_expected_type")
    return text


def verify_lean_source(
    source: str,
    *,
    declaration: str | Sequence[str] | None = None,
    declarations: Sequence[str] | None = None,
    expected_type: str | None = None,
    command: list[str] | None = None,
    timeout: float | None = None,
    helper: str = "",
    original: str = "",
) -> dict[str, Any]:
    """在独立的 Lean 环境中检查指定声明，可附带重放所需的范围及类型证据。"""
    start = time.monotonic()
    check_online_lean()
    eff_default, eff_max = _effective_timeout_bounds()
    try:
        timeout = eff_default if timeout is None else float(timeout)
    except (TypeError, ValueError):
        return {"status": "unverified", "reason": "invalid_timeout", "duration_ms": 0}
    if not math.isfinite(timeout) or timeout <= 0:
        return {"status": "unverified", "reason": "invalid_timeout", "duration_ms": 0}
    timeout = min(timeout, eff_max)
    clean_expected: str | None = None
    try:
        checked_source = _strip_user_axiom_prints(source)
        bad_reason = _prohibited_reason(checked_source)
        if bad_reason is not None:
            raise ValueError(bad_reason)
        if original:
            orig_bad = _prohibited_reason(original)
            if orig_bad is not None:
                raise ValueError(orig_bad)
        if expected_type is not None:
            clean_expected = _validate_expected_type(expected_type)
        target, found = _resolve_declaration(checked_source, declaration, declarations)
    except ValueError as exc:
        return {"status": "rejected", "reason": str(exc),
                "declaration": declaration, "duration_ms": int((time.monotonic() - start) * 1000)}
    if not target:
        return {"status": "unverified", "reason": "declaration_not_found", "declarations": found,
                "declaration": None, "duration_ms": int((time.monotonic() - start) * 1000)}
    cmd = detect_lean_command(command)
    if cmd is None:
        configured = command or any(os.environ.get(k, "").strip() for k in ("LEAN_COMMAND", "PM_LEAN_BIN"))
        return {
            "status": "unverified", "reason": "lean_config_error" if configured else "lean_missing",
            "command": None, "declaration": target, "declarations": found,
            "duration_ms": None, "detection_ms": (time.monotonic() - start) * 1000,
        }
    require_sandbox = os.environ.get("PM1227_LEAN_REQUIRE_SANDBOX", "").strip().lower() in {"1", "true", "yes"}
    sandboxed_cmd = _wrap_in_bwrap_sandbox(cmd)
    check_online_lean()
    if sandboxed_cmd is not None:
        effective_cmd = sandboxed_cmd
    elif require_sandbox or _ONLINE_CANCEL.get() is not None:
        return {
            "status": "unverified",
            "reason": "lean_sandbox_required",
            "command": None,
            "declaration": target,
            "declarations": found,
            "duration_ms": int((time.monotonic() - start) * 1000),
        }
    else:
        effective_cmd = cmd
    res = _budgeted_lean_check(
        _verifier_source(checked_source), declaration=target, command=effective_cmd, timeout=timeout,
        helper=helper, original=_verifier_source(original),
    )
    res["command"] = cmd
    res["sandboxed"] = sandboxed_cmd is not None
    res["declaration"] = target
    res["declarations"] = found
    check_online_lean()
    res["lean_version"] = _detect_lean_version(cmd)
    check_online_lean()
    if res.get("status") == "kernel_checked" and clean_expected is not None:
        probe_name = "__pm_target_check__"
        probe_src = (
            _verifier_source(checked_source).rstrip()
            + f"\ntheorem _root_.{probe_name} : ({clean_expected}) := _root_.{target}\n"
        )
        tcheck = _budgeted_lean_check(
            probe_src, declaration=probe_name, command=effective_cmd, timeout=timeout,
        )
        if tcheck.get("reason") == "timeout":
            return {"status": "unverified", "reason": "timeout", "target_matched": False,
                    "duration_ms": int((time.monotonic() - start) * 1000)}
        if tcheck.get("status") != "kernel_checked" or tcheck.get("exit_code") != 0:
            return {
                "status": "rejected",
                "reason": "target_type_mismatch",
                "exit_code": tcheck.get("exit_code", 1),
                "stderr": str(tcheck.get("stderr") or ""),
                "stdout": str(tcheck.get("stdout") or ""),
                "declaration": target,
                "declarations": found,
                "expected_type": clean_expected,
                "target_matched": False,
                "lean_version": res["lean_version"],
                "command": cmd,
                "duration_ms": int((time.monotonic() - start) * 1000),
            }
        res["expected_type"] = clean_expected
        res["target_matched"] = True
    check_online_lean()
    return _ensure_reason(res)


def verify_host_leaf(
    pm: pm_bridge.PMBridgeClient,
    delivery: dict[str, Any],
    *,
    command: list[str] | None = None,
    lean_guard: Callable[[], AbstractContextManager] | None = None,
) -> dict[str, Any] | None:
    """Recheck a Host-verified named root leaf using only frozen v4 inputs.

    If the Host has no trusted L1 pass, or this client cannot reproduce its
    assembly, the review must remain a human review. No caller receipt is used.
    """
    if (
        pm.dry_run
        or delivery.get("verification_status") != "verified"
        or delivery.get("bench_id") != "lean4-proof"
        or delivery.get("kind") != "leaf_proof"
        or ("outcome" in delivery and delivery["outcome"] != "passed")
    ):
        return None
    try:
        content = delivery["content"]
        if hashlib.sha256(content.encode("utf-8")).hexdigest() != delivery["content_sha256"]:
            return None
        doc = json.loads(content)
        work = pm.get_work(delivery["project_id"], delivery["work_id"])
        if not isinstance(doc, dict) or not isinstance(work, dict):
            return None
        if (
            any(
                work[k] != delivery[k]
                for k in ("project_id", "work_id", "delivery_id", "bench_id", "manifest_version", "lease_epoch")
            )
            or work["work_version"] != delivery["version"]
            or work["kind"] != "theorem_node"
            or work["verification_status"] != "verified"
            or work["manifest"]["bench_id"] != delivery["bench_id"]
            or work["manifest"]["version"] != delivery["manifest_version"]
            or work["manifest"]["delivery_kinds"]["leaf_proof"]["auto_verify_capability"] != "lean4:l1"
            or doc["delivery_kind"] != "leaf_proof"
        ):
            return None
        spec = work["spec"]
        statement, imports, proof = spec["frozen_statement"], spec["imports"], doc["proof_body"]
        # The Host uses a different namespace/contract for goal, helpers and
        # prelude-bearing leaves. Do not guess at their assembled source.
        name = re.match(r"theorem ([A-Za-z_][A-Za-z0-9_'.]*)\s", statement)
        if (
            not name
            or name[1] == "goal"
            or statement != statement.strip()
            or any(s in statement for s in ("--", "/-", "\r", "\n", ":="))
            or spec.get("shared_prelude")
            or doc.get("helpers")
            or doc.get("frozen_statement", statement) != statement
            or doc.get("imports", imports) != imports
            or not isinstance(imports, list)
            or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_'.]*", m) for m in imports)
            or not isinstance(proof, str)
            or not proof.strip()
        ):
            return None
        header = "".join(f"import {module}\n" for module in sorted(set(imports)))
        body = proof.replace("@[simp]", "@[local simp]")
        indented = "\n".join("  " + line if line else "" for line in body.split("\n"))
        source = f"{header}section\n{statement} :=\n{indented}"
        source += "end\n" if source.endswith("\n") else "\nend\n"
        with lean_guard() if lean_guard is not None else nullcontext():
            result = verify_lean_source(source, declaration=name[1], command=command)
            check_online_lean()
    except (KeyError, TypeError, ValueError, OSError, pm_bridge.BridgeError):
        return None
    axioms = result.get("axioms")
    if (
        result.get("status") != "kernel_checked"
        or result.get("exit_code") != 0
        or not isinstance(axioms, list)
        or any(ax not in local_contract.AXIOMS for ax in axioms)
    ):
        return None
    result.pop("command", None)
    result.update(
        source_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
        content_sha256=delivery["content_sha256"],
        delivery_id=delivery["delivery_id"],
        version=delivery["version"],
    )
    return result


def three_way_replay(
    original_src: str,
    removed_src: str,
    replacement_src: str | None = None,
    *,
    declaration: str,
    command: list[str] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """仅对真实单声明删除归因，区分同型证明未闭合与无法核验的替代。"""
    helper, span, count = _deletion(original_src, removed_src)
    orig = verify_lean_source(original_src, declaration=declaration, command=command,
                              timeout=timeout, helper=helper)
    result = {"verdict": "unverified", "declaration": declaration,
              "original": orig, "removed": None, "replacement": None}
    if orig["status"] != "kernel_checked":
        if orig["status"] != "unverified":
            result["verdict"] = "compile_failed"
        return result

    cmd = orig.get("command", command)
    rem = verify_lean_source(removed_src, declaration=declaration, command=cmd,
                             timeout=timeout, helper=helper, original=original_src)
    result["removed"] = rem
    evidence = orig.get("replay", {})
    if (not helper or helper == declaration or evidence.get("helperSpan") != span
            or not evidence.get("span") or evidence["span"][0] <= span[2]):
        return result
    # Removing a type-level reference may prevent Lean from creating the
    # consumer at all. Map the original verified range into the edited file.
    first, col, last, end = evidence["span"]
    consumer = [first - count, col, last - count, end]
    edited = rem.get("replay", {})
    if edited.get("span", consumer) != consumer or edited.get("helperSpan"):
        return result
    if rem["status"] == "kernel_checked":
        if edited.get("sameType") and not edited.get("direct"):
            result["verdict"] = "no_downstream_dep"
        return result
    if not evidence.get("direct") or not _missing_dependency(rem, helper, consumer):
        return result
    result["dependency"] = helper
    if replacement_src is None:
        result["verdict"] = "verified_irreplaceable"
        return result

    rep = verify_lean_source(replacement_src, declaration=declaration, command=cmd,
                             timeout=timeout, helper=helper, original=original_src)
    result["replacement"] = rep
    check = rep.get("replay", {})
    if not check.get("independent") or not check.get("sameType"):
        return result
    if rep["status"] == "kernel_checked":
        result["verdict"] = "replaceable_wrapper"
    elif _routine_failed(rep, replacement_src):
        result["verdict"] = "verified_irreplaceable"
    return result


def _deletion(original: str, removed: str) -> tuple[str, list[int], int]:
    """定位完整行删除块。重放前再与 Lean 报告的单个声明精确范围核对。"""
    before = original.replace("\r\n", "\n").removesuffix("\n").split("\n")
    after = removed.replace("\r\n", "\n").removesuffix("\n").split("\n")
    count = len(before) - len(after)
    start = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), len(after))
    if count <= 0 or before[start + count:] != after[start:]:
        return "", [], 0
    end = start + count - 1
    while start <= end and not before[start].strip():
        start += 1
    if start > end:
        return "", [], 0
    while not before[end].strip():
        end -= 1
    match = re.match(r"(\s*)(?:theorem|lemma|def)\s+([\w.']+)", before[start])
    if not match:
        return "", [], 0
    return match[2], [start + 1, len(match[1]), end + 1, len(before[end].rstrip())], count


def _consumer_errors(result: dict[str, Any], span: list[int] | None) -> list[list[Any]]:
    """使用 Lean 的原始位置而非打印文本。行从 1 起，列从 0 起，右端点不含。"""
    if (result["status"] != "rejected" or result.get("exit_code") != 1
            or result.get("reason") not in (None, "lean_compile_failed")
            or result.get("stdout_truncated") or result.get("stderr")):
        return []
    errors = result.get("replay", {}).get("errors", [])
    if not span or not all(span[:2] <= error[:2] < span[2:] for error in errors):
        return []
    return errors


def _missing_dependency(result: dict[str, Any], helper: str, consumer: list[int]) -> bool:
    missing = False
    for _, _, kind, message in _consumer_errors(result, consumer):
        if (kind == "lean.unknownIdentifier._namedError" and
                re.match(rf"Unknown (?:identifier|constant) [`']{re.escape(helper)}[`'](?:\n|$)", message)):
            missing = True
        elif message.startswith("Function expected at\n") and f"Hint: The identifier `{helper}` is unknown" in message:
            # autoImplicit 会把类型中的缺名报告为函数应用错误。
            missing = True
        elif (kind != "Tactic.unsolvedGoals" and
              message != f"Invalid argument: Variable `{helper}` is not a proposition or let-declaration"):
            return False
    return missing


def _routine_failed(result: dict[str, Any], source: str) -> bool:
    errors = _consumer_errors(result, result["replay"].get("span"))
    # Lean recovers from an unsolved goal by inserting sorryAx. Explicit
    # placeholders were rejected before launch. No other new axiom is allowed.
    axioms = set(result.get("axioms") or [])
    if len(errors) != 1 or axioms.difference(local_contract.AXIOMS) != {"sorryAx"}:
        return False
    line, col, kind, message = errors[0]
    routine = result["replay"].get("routineSpan")
    if not routine or not routine[:2] <= [line, col] < routine[2:]:
        return False
    if kind == "Tactic.unsolvedGoals":
        # Only the outer by or the final done in a checked first/solve block.
        return [line, col] == routine[:2]
    # This specific simp diagnostic has no named error tag in Lean 4.36.
    lines = source.split("\n")
    return (message == "`simp` made no progress" and 1 <= line <= len(lines)
            and re.match(r"simp\b", lines[line - 1][col:]) is not None)
