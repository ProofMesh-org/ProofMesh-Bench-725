#!/usr/bin/env python3
"""Offline metadata and source preflight, plus opt-in trusted .olean audit.

Static checks alone cannot establish transitive reachability. For a trusted
compiled consumer, use --audit-olean MODULE THEOREM in its own Lean slot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_FILE_BYTES = 256 * 1024
SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
DEFAULT_CONDITIONAL_CONSTANTS = (
    "EffectiveABC",
    "ClassicalABC",
    "SharpHigherABC",
    "ERH",
    "GRH",
)
FORBIDDEN_SOUNDNESS_TOKEN_RE = re.compile(
    r"\b(?:sorry|admit|sorryAx|native_decide|unsafe|partial|axiom)\b"
)
FORBIDDEN_IMPLEMENTED_BY_RE = re.compile(
    r"@\[[^\]]*\bimplemented_by\b[^\]]*\]"
)
SAFE_LEAN_ENV_KEYS = frozenset({
    "PATH",
    "HOME",
    "ELAN_HOME",
    "LEAN_PATH",
    "LEAN_SYSROOT",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
})


def _matches_conditional_constant(text: str, const: str) -> bool:
    return bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(const)}(?![A-Za-z0-9_])", text))


def _build_clean_lean_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    src = os.environ if base_env is None else base_env
    return {k: v for k, v in src.items() if k in SAFE_LEAN_ENV_KEYS}


def _reject_nonstandard_json_constant(const: str) -> Any:
    raise ValueError(f"non-standard JSON constant forbidden: {const}")


def _validate_no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate JSON key: {k!r}")
        obj[k] = v
    return obj


def _check_no_symlinks_under(root: Path, target: Path) -> None:
    if root.is_symlink():
        raise ValueError(f"symlink root forbidden: {root}")
    try:
        rel = target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path escapes root {root}: {target}") from exc
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"symlink component forbidden: {cur}")


def _read_bounded_utf8(path: Path, max_bytes: int = MAX_FILE_BYTES) -> str:
    if path.is_symlink():
        raise ValueError(f"symlink file forbidden: {path.name}")
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"only regular files allowed: {path.name}")
    if st.st_size > max_bytes:
        raise ValueError(f"file size {st.st_size} exceeds {max_bytes} bytes limit")
    with path.open("rb") as f:
        raw = f.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"file size exceeds {max_bytes} bytes limit")
    return raw.decode("utf-8")


def _load_meta_json_bounded(meta_path: Path) -> dict[str, Any]:
    text = _read_bounded_utf8(meta_path, MAX_FILE_BYTES)
    parsed = json.loads(
        text,
        object_pairs_hook=_validate_no_duplicate_keys,
        parse_constant=_reject_nonstandard_json_constant,
    )
    if not isinstance(parsed, dict):
        raise ValueError("meta JSON must be an object")
    return parsed


def _resolve_safe_consumer_path(meta_dir: Path, consumer_rel: Any) -> Path:
    if not isinstance(consumer_rel, str) or not consumer_rel:
        raise ValueError(f"consumer_file must be a non-empty relative path string: {consumer_rel!r}")
    if "\\" in consumer_rel or ":" in consumer_rel or consumer_rel.startswith("/"):
        raise ValueError(f"consumer_file unsafe path: {consumer_rel!r}")
    rel_path = Path(consumer_rel)
    if rel_path.is_absolute():
        raise ValueError(f"consumer_file must be relative: {consumer_rel!r}")
    if any(part in ("", ".", "..") for part in rel_path.parts):
        raise ValueError(f"consumer_file contains path traversal component: {consumer_rel!r}")

    if meta_dir.is_symlink():
        raise ValueError(f"kit directory must not be a symlink: {meta_dir}")
    cur = meta_dir
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"consumer_file symlink component forbidden: {consumer_rel!r}")

    resolved_parent = meta_dir.resolve()
    resolved_consumer = cur.resolve()
    if resolved_consumer == resolved_parent or resolved_parent not in resolved_consumer.parents:
        raise ValueError(f"consumer_file escapes kit directory: {consumer_rel!r}")
    return cur


_ASCII_DIGITS = frozenset("0123456789")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_OCT_DIGITS = frozenset("01234567")
_BIN_DIGITS = frozenset("01")
_NON_ID_GREEK = frozenset(("λ", "Π", "Σ"))


def _is_subscript_alnum(ch: str) -> bool:
    code = ord(ch)
    return (
        0x2080 <= code <= 0x2089
        or 0x2090 <= code <= 0x209C
        or 0x1D62 <= code <= 0x1D6A
        or code == 0x2C7C
    )


def _is_id_first(ch: str) -> bool:
    if ch == "_":
        return True
    if ch in _NON_ID_GREEK or _is_subscript_alnum(ch):
        return False
    return ch.isalpha()


def _is_id_rest(ch: str) -> bool:
    return (
        _is_id_first(ch)
        or ch in _ASCII_DIGITS
        or ch in ("'", "!", "?")
        or _is_subscript_alnum(ch)
    )


def _consume_ident(source: str, i: int, n: int) -> int:
    """Consume a Lean 4 hierarchical identifier (mirroring `identFnAux` + `isIdCont`)."""
    while True:
        if source[i] == "«":
            end = source.find("»", i + 1)
            if end == -1 or "\n" in source[i + 1 : end] or "«" in source[i + 1 : end]:
                raise ValueError("unterminated Lean comment or string literal")
            i = end + 1
        else:
            i += 1
            while i < n and _is_id_rest(source[i]):
                i += 1
        if i + 1 < n and source[i] == "." and (_is_id_first(source[i + 1]) or source[i + 1] == "«"):
            i += 1
            continue
        return i


def _consume_digits(source: str, i: int, n: int, digits: frozenset[str]) -> int:
    while i < n:
        if source[i] in digits:
            i += 1
        elif source[i] == "_" and i + 1 < n and source[i + 1] in digits:
            i += 2
        else:
            break
    return i


def _consume_number(source: str, i: int, n: int) -> int:
    """Consume a Lean 4 numeric literal (decimal, hex, octal, binary, or scientific)."""
    if source[i] == "0" and i + 1 < n and source[i + 1] in ("x", "X", "b", "B", "o", "O"):
        prefix = source[i + 1].lower()
        digits = _HEX_DIGITS if prefix == "x" else (_BIN_DIGITS if prefix == "b" else _OCT_DIGITS)
        return _consume_digits(source, i + 2, n, digits)
    i = _consume_digits(source, i, n, _ASCII_DIGITS)
    if i + 1 < n and source[i] == "." and source[i + 1] in _ASCII_DIGITS:
        i = _consume_digits(source, i + 2, n, _ASCII_DIGITS)
    if i < n and source[i] in ("e", "E"):
        j = i + 1
        if j < n and source[j] in ("+", "-"):
            j += 1
        if j < n and source[j] in _ASCII_DIGITS:
            i = _consume_digits(source, j + 1, n, _ASCII_DIGITS)
    return i


def _strip_lean_comments(source: str) -> str:
    """Strip Lean 4 line (`-- ...`) and nested block (`/- ... -/`) comments safely.

    Single-pass scanner mirroring Lean 4 `Basic.lean` (`tokenFnAux`, `identFnAux`,
    `nameLitAux`, `isRawStrLitStart`/`rawStrLitFnAux`, and `Basic.lean:578-585`
    comment nesting where depth-0 `/-` always consumes the 3rd character before
    entering nested block comment scanning and depth>0 `/-`/`-/` consume 2
    characters). Respects regular string literals, Lean 4 raw string literals
    (`r#*"..."#*` with `hashes >= 0`), numeric literals, single-character literals
    (`'"'`, `'\\'`, `'\\xHH'`, `'\\uHHHH'`), backtick name literals, and
    hierarchical / French-quoted identifiers (`«...»`). Fails closed on unmatched
    `-/`, interpolated strings (`!"..."`), and unterminated comments, strings, or
    quoted identifiers.
    """
    out: list[str] = []
    i = 0
    n = len(source)
    block_depth = 0
    in_string = False

    while i < n:
        if block_depth > 0:
            if source[i : i + 2] == "/-":
                block_depth += 1
                i += 2
            elif source[i : i + 2] == "-/":
                block_depth -= 1
                i += 2
                if block_depth == 0:
                    out.append(" ")
            else:
                if source[i] == "\n":
                    out.append("\n")
                i += 1
        elif in_string:
            ch = source[i]
            if ch == "\\" and i + 1 < n:
                out.append(" ")
                out.append("\n" if source[i + 1] == "\n" else " ")
                i += 2
            elif ch == '"':
                out.append('"')
                in_string = False
                i += 1
            else:
                out.append("\n" if ch == "\n" else " ")
                i += 1
        else:
            if source[i : i + 2] == "--":
                i += 2
                while i < n and source[i] != "\n":
                    i += 1
            elif source[i : i + 2] == "/-":
                # Lean 4 Basic.lean:578-585: depth-0 `/-` always consumes the
                # 3rd character before entering `finishCommentBlock 1`.
                block_depth = 1
                i += 2
                if i >= n:
                    raise ValueError("unterminated Lean comment or string literal")
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            elif source[i : i + 2] == "-/":
                raise ValueError("unbalanced Lean block comment")
            elif source[i] == "r":
                # Lean 4 `isRawStrLitStart` / `rawStrLitFnAux`: `r#*"..."#*` (`hashes >= 0`).
                j = i + 1
                while j < n and source[j] == "#":
                    j += 1
                if j < n and source[j] == '"':
                    hashes = j - (i + 1)
                    close = '"' + ("#" * hashes)
                    end = source.find(close, j + 1)
                    if end == -1:
                        raise ValueError("unterminated Lean comment or string literal")
                    open_delim = source[i : j + 1]
                    body = source[j + 1 : end]
                    masked_body = "".join("\n" if c == "\n" else " " for c in body)
                    out.append(open_delim + masked_body + close)
                    i = end + len(close)
                else:
                    end = _consume_ident(source, i, n)
                    out.append(source[i:end])
                    i = end
            elif source[i] == "`":
                # Lean 4 `nameLitAux`: backtick followed by `isIdFirst` or `«`.
                if i + 1 < n and (_is_id_first(source[i + 1]) or source[i + 1] == "«"):
                    end = _consume_ident(source, i + 1, n)
                    out.append(source[i:end])
                    i = end
                else:
                    out.append("`")
                    i += 1
            elif source[i] == "«" or _is_id_first(source[i]):
                end = _consume_ident(source, i, n)
                out.append(source[i:end])
                i = end
            elif source[i] in _ASCII_DIGITS:
                end = _consume_number(source, i, n)
                out.append(source[i:end])
                i = end
            elif source[i] == "'":
                # Identifier-embedded primes (`a'`, `foo!'`) were already consumed
                # atomically by `_consume_ident`, so match single-char literals directly.
                if i + 3 < n and source[i + 1] == "\\" and source[i + 2] != "\n":
                    if source[i + 2] == "x":
                        if (
                            i + 5 < n
                            and all(ch in _HEX_DIGITS for ch in source[i + 3 : i + 5])
                            and source[i + 5] == "'"
                        ):
                            out.append(source[i : i + 6])
                            i += 6
                            continue
                    elif source[i + 2] == "u":
                        if (
                            i + 7 < n
                            and all(ch in _HEX_DIGITS for ch in source[i + 3 : i + 7])
                            and source[i + 7] == "'"
                        ):
                            out.append(source[i : i + 8])
                            i += 8
                            continue
                    elif source[i + 3] == "'":
                        out.append(source[i : i + 4])
                        i += 4
                        continue
                elif (
                    i + 2 < n
                    and source[i + 1] not in ("'", "\\", "\n", "\r")
                    and source[i + 2] == "'"
                ):
                    out.append(source[i : i + 3])
                    i += 3
                    continue
                out.append("'")
                i += 1
            elif source[i] == '"':
                if i > 0 and source[i - 1] == "!":
                    raise ValueError("interpolated string literals forbidden in kit consumer")
                in_string = True
                out.append('"')
                i += 1
            else:
                out.append(source[i])
                i += 1

    if block_depth != 0 or in_string:
        raise ValueError("unterminated Lean comment or string literal")

    return "".join(out)


def check_meta_and_consumer(meta_path: Path, *, root_dir: Path | None = None) -> list[str]:
    errs: list[str] = []
    label = str(meta_path.name)

    try:
        if root_dir is not None:
            _check_no_symlinks_under(root_dir, meta_path)
        elif meta_path.parent.is_symlink() or meta_path.is_symlink():
            raise ValueError("symlink component forbidden")
        meta = _load_meta_json_bounded(meta_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return [f"{label}: {exc}"]

    for key in (
        "schema_version",
        "kit_name",
        "status",
        "upstream_repo",
        "commit_sha",
        "slot_id",
        "dependency_tier",
    ):
        if key not in meta:
            errs.append(f"{label}: missing required key {key!r}")

    if type(meta.get("schema_version")) is not int or meta.get("schema_version") != 1:
        errs.append(f"{label}: schema_version must be integer 1")

    # Allow skipping strict consumer checks ONLY for explicit template-meta.json with status='template'.
    if meta_path.name == "template-meta.json" and meta.get("status") == "template":
        return errs

    tier = meta.get("dependency_tier")
    forbidden_set = set(DEFAULT_CONDITIONAL_CONSTANTS)
    extra_forbidden = meta.get("forbidden_conditional_constants")
    if extra_forbidden is not None:
        if not isinstance(extra_forbidden, list) or not all(
            isinstance(c, str) and c for c in extra_forbidden
        ):
            errs.append(f"{label}: forbidden_conditional_constants must be a list of non-empty strings")
        else:
            forbidden_set.update(extra_forbidden)
    forbidden = tuple(sorted(forbidden_set))

    checks = meta.get("checks_required") or {}
    if not isinstance(checks, dict):
        errs.append(f"{label}: checks_required must be an object")
        checks = {}

    # 1. Standard-axioms check (if reported).
    axioms_used = meta.get("axioms_observed")
    if isinstance(axioms_used, list):
        bad_axioms = [a for a in axioms_used if a not in ALLOWED_AXIOMS]
        if bad_axioms:
            errs.append(f"{label}: non-standard axioms detected: {bad_axioms}")
    elif axioms_used is not None:
        errs.append(f"{label}: axioms_observed must be a list")

    # 2. Constant dependency reachability scan across consumer file and declared deps.
    consumer_rel = meta.get("consumer_file")
    hits: set[str] = set()
    declared_consts = meta.get("declared_constants", [])
    if isinstance(declared_consts, list):
        for dep in declared_consts:
            dep_str = str(dep)
            for c in forbidden:
                if _matches_conditional_constant(dep_str, c):
                    hits.add(c)
    else:
        errs.append(f"{label}: declared_constants must be a list")

    if consumer_rel is not None:
        try:
            consumer_path = _resolve_safe_consumer_path(meta_path.parent, consumer_rel)
            if not consumer_path.exists():
                errs.append(f"{label}: consumer_file not found: {consumer_rel}")
            else:
                consumer_text = _read_bounded_utf8(consumer_path, MAX_FILE_BYTES)
                actual_sha256 = hashlib.sha256(consumer_text.encode("utf-8")).hexdigest()
                expected_sha256 = meta.get("source_sha256")
                if not isinstance(expected_sha256, str) or not SHA256_RE.match(expected_sha256):
                    errs.append(f"{label}: missing or invalid source_sha256 for consumer_file {consumer_rel!r}")
                elif actual_sha256 != expected_sha256:
                    errs.append(
                        f"{label}: source_sha256 mismatch for {consumer_rel!r} "
                        f"(meta={expected_sha256[:12]}, actual={actual_sha256[:12]})"
                    )
                if consumer_path.suffix.lower() == ".json":
                    json.loads(
                        consumer_text,
                        object_pairs_hook=_validate_no_duplicate_keys,
                        parse_constant=_reject_nonstandard_json_constant,
                    )
                cleaned = _strip_lean_comments(consumer_text)
                for c in forbidden:
                    if _matches_conditional_constant(cleaned, c):
                        hits.add(c)
                if consumer_path.suffix.lower() == ".lean":
                    bad_tokens = sorted(set(FORBIDDEN_SOUNDNESS_TOKEN_RE.findall(cleaned)))
                    if FORBIDDEN_IMPLEMENTED_BY_RE.search(cleaned):
                        bad_tokens.append("implemented_by")
                    if bad_tokens:
                        errs.append(
                            f"{label}: forbidden soundness token(s) in {consumer_rel}: {sorted(set(bad_tokens))}"
                        )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            errs.append(f"{label}: invalid consumer_file {consumer_rel!r}: {exc}")

    if tier == "unconditional" and hits:
        errs.append(
            f"{label}: dependency_tier='unconditional' violated! Reachable conditional constants: {sorted(hits)}"
        )

    # 3. Promotion guard: cannot claim expert_reviewed without scope audit ref.
    if meta.get("status") == "expert_reviewed":
        audit_ref = checks.get("statement_scope_audit_ref")
        if not isinstance(audit_ref, str) or not audit_ref.strip():
            errs.append(f"{label}: status='expert_reviewed' requires statement_scope_audit_ref")
        if checks.get("constant_reachability_check") is not True:
            errs.append(f"{label}: status='expert_reviewed' requires constant_reachability_check=true")
        if checks.get("downstream_import_and_call") is not True:
            errs.append(f"{label}: status='expert_reviewed' requires downstream_import_and_call=true")

    return errs


def check_all_kits(kb_root: Path) -> list[str]:
    errs: list[str] = []
    if kb_root.is_symlink():
        return [f"kb root must not be a symlink: {kb_root}"]
    entries_dir = kb_root / "entries"
    if entries_dir.is_symlink():
        return [f"kb/entries must not be a symlink: {entries_dir}"]
    kits_root = entries_dir / "lean_kits.d"
    if kits_root.is_symlink():
        return [f"kb/entries/lean_kits.d must not be a symlink: {kits_root}"]
    if not kits_root.is_dir():
        return [f"missing directory: {kits_root}"]

    # Reject symlinks anywhere under lean_kits.d before scanning metas.
    metas: list[Path] = []
    for p in sorted(kits_root.rglob("*")):
        if p.is_symlink():
            errs.append(f"{p.relative_to(kits_root)}: symlink forbidden under lean_kits.d")
            continue
        if p.name.endswith("meta.json"):
            metas.append(p)

    if not metas:
        errs.append("no lean kit *meta.json files found")
        return errs
    for m in metas:
        errs.extend(check_meta_and_consumer(m, root_dir=kits_root))
    return errs


def audit_olean(
    lean: str,
    module: str,
    theorem: str,
    forbidden: set[str],
    *,
    meta_path: Path | None = None,
    allow_def: bool = False,
) -> dict[str, Any]:
    """Run only in a trusted, already-built slot. No source compilation or promotion here."""
    meta: dict[str, Any] | None = None
    all_forbidden = set(forbidden) | set(DEFAULT_CONDITIONAL_CONSTANTS)
    if meta_path is not None:
        meta = _load_meta_json_bounded(meta_path)
        extra = meta.get("forbidden_conditional_constants")
        if isinstance(extra, list):
            all_forbidden.update(c for c in extra if isinstance(c, str) and c)

    tool = Path(__file__).with_name("extract_transitive_deps.lean").resolve()
    cmd = [lean, "--run", str(tool)]
    if allow_def:
        cmd.append("--allow-def")
    cmd.extend([module, theorem])
    run = subprocess.run(
        cmd,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=180,
        env=_build_clean_lean_env(),
    )
    result = json.loads(run.stdout, object_pairs_hook=_validate_no_duplicate_keys)
    deps, axioms = result["dependencies"], result["axioms"]
    if (
        result["root"] != theorem
        or result["module"] != module
        or not isinstance(deps, list)
        or not isinstance(axioms, list)
        or not all(isinstance(n, str) for n in deps + axioms)
        or theorem not in deps
        or not set(axioms).issubset(deps)
    ):
        raise ValueError("invalid closure report")
    result["unexpected_axioms"] = sorted(set(axioms) - ALLOWED_AXIOMS)
    result["undeclared_meta_axioms"] = []
    if meta is not None and isinstance(meta.get("axioms_observed"), list):
        meta_axioms = {a for a in meta["axioms_observed"] if isinstance(a, str)}
        result["undeclared_meta_axioms"] = sorted(set(axioms) - meta_axioms)
    result["conditional_hits"] = sorted(
        n for n in deps if any(_matches_conditional_constant(n, c) for c in all_forbidden)
    )
    result["closure_sha256"] = hashlib.sha256(
        json.dumps(sorted(deps), separators=(",", ":")).encode()
    ).hexdigest()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Static Lean kit & constant reachability checker (#828)")
    parser.add_argument("--kb-root", type=Path, default=REPO_ROOT / "kb")
    parser.add_argument("--audit-olean", nargs=2, metavar=("MODULE", "THEOREM"),
                        help="additional unconditional dependency audit in trusted Lean slot")
    parser.add_argument("--meta", type=Path, default=None,
                        help="optional kit *meta.json to cross-check axioms_observed during --audit-olean")
    parser.add_argument("--allow-def", action="store_true",
                        help="allow auditing a non-theorem def declaration in --audit-olean")
    parser.add_argument("--lean", default="lean")
    parser.add_argument("--forbid", action="append", default=[])
    args = parser.parse_args(argv)
    errs = check_all_kits(args.kb_root)
    if errs:
        print("LEAN KIT CHECK FAILED:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 1
    if args.audit_olean:
        try:
            report = audit_olean(
                args.lean,
                *args.audit_olean,
                set(args.forbid),
                meta_path=args.meta,
                allow_def=args.allow_def,
            )
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            print(f"Lean dependency audit failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(report, sort_keys=True))
        return int(
            bool(
                report["unexpected_axioms"]
                or report["conditional_hits"]
                or report.get("undeclared_meta_axioms")
            )
        )
    print("OK static Lean kit checks passed (no compiled dependency audit)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
