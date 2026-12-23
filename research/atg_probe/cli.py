"""Pinned Lean 4.37 consumer audit for AlphaLeakage (#46).

This command never invokes Lake or loads a lakefile. It accepts only the fixed
Git/manifest/source pin and already-built .olean files inside that checkout.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

EXPECTED_HEAD = "74a700e63781b4368f17f884ac9e849b5e3b043a"
EXPECTED_LEAN_TOOLCHAIN = "leanprover/lean4:v4.37.0"
EXPECTED_MATHLIB_REV = "435c53e99f12b8534ea80b5ca0248dc4d373ab29"
SOURCE_REL = Path("GoldbachATG/AlphaLeakage.lean")
SOURCE_SHA256 = "9cfbec42066b23bd5d9bfeeec87a32b51ad36b083d10b8c1b499326358100923"
DECL_SHA256 = {
    "alpha_rank_split": "291ce6185efc8219fd638f6d5bd15d99b4971e679d56a62d3e4d3e57292e229c",
    "leakage_factor_bound": "197a419bdad0241f447912a705070b06b8661772c9ef582b7621c752971b7498",
}
PROBE_SHA256 = {
    "positive": "a8c87287c06df62053f3084079d35d0706e504b5dde497fbc6775a3c7ee6e0d5",
    "negative": "1ef1ddcefbcc73b9e22a8d8acddde87324286290b0beb61a987a0ae60ae49c7f",
    "dependencies": "ac83bc60d1b2927baa9511a0537efdf70c2216c66a1518fd3a7591f44c451a14",
}
AXIOM_ALLOWLIST = {"propext", "Classical.choice", "Quot.sound"}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _declaration_bytes(source: bytes, name: str) -> bytes:
    text = source.decode("utf-8")
    lines = text.splitlines(keepends=True)
    start = next(
        (i for i, line in enumerate(lines) if re.match(rf"^theorem {re.escape(name)}\b", line)),
        None,
    )
    if start is None:
        raise ValueError(f"missing pinned declaration: {name}")
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.match(r"^(?:/--|theorem |lemma |def |noncomputable def |end GoldbachATG)", lines[i]):
            end = i
            break
    return "".join(lines[start:end]).rstrip().encode("utf-8")


def validate_source_bytes(source: bytes) -> dict[str, str]:
    file_hash = _sha256(source)
    if file_hash != SOURCE_SHA256:
        raise ValueError(f"AlphaLeakage source SHA-256 mismatch: {file_hash}")
    decls: dict[str, str] = {}
    for name, expected in DECL_SHA256.items():
        digest = _sha256(_declaration_bytes(source, name))
        if digest != expected:
            raise ValueError(f"{name} source SHA-256 mismatch: {digest}")
        decls[name] = digest
    return {"file_sha256": file_hash, **{f"{k}_sha256": v for k, v in decls.items()}}


def _load_json(path: Path) -> Any:
    raw = path.read_bytes()
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError(f"input exceeds size limit: {path.name}")
    return json.loads(raw.decode("utf-8"))


def validate_pin(root: Path) -> dict[str, Any]:
    if root.is_symlink():
        raise ValueError("pin root must not be a symlink")
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("pin root must be a non-symlink directory")
    head = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip().lower()
    if head != EXPECTED_HEAD:
        raise ValueError(f"pinned HEAD mismatch: {head}")
    toolchain = (root / "lean-toolchain").read_text(encoding="utf-8").strip()
    if toolchain != EXPECTED_LEAN_TOOLCHAIN:
        raise ValueError(f"lean-toolchain mismatch: {toolchain}")
    manifest = _load_json(root / "lake-manifest.json")
    mathlib = [package for package in manifest.get("packages", []) if package.get("name") == "mathlib"]
    if len(mathlib) != 1 or mathlib[0].get("rev", "").lower() != EXPECTED_MATHLIB_REV:
        raise ValueError("Mathlib manifest revision mismatch")
    mathlib_root = root / ".lake" / "packages" / "mathlib"
    mathlib_head = subprocess.run(
        ["git", "-C", str(mathlib_root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip().lower()
    if mathlib_head != EXPECTED_MATHLIB_REV:
        raise ValueError(f"checked-out Mathlib HEAD mismatch: {mathlib_head}")
    package_roots: list[Path] = [root / ".lake" / "build" / "lib" / "lean"]
    packages_dir = manifest.get("packagesDir", ".lake/packages")
    if not isinstance(packages_dir, str) or Path(packages_dir).is_absolute() or ".." in Path(packages_dir).parts:
        raise ValueError("unsafe manifest packagesDir")
    checked_package_heads: dict[str, str] = {}
    for package in manifest.get("packages", []):
        name = package.get("name") if isinstance(package, dict) else None
        if not isinstance(name, str) or not name or Path(name).name != name:
            raise ValueError("unsafe package name in pinned manifest")
        build_root = root / packages_dir / name / ".lake" / "build" / "lib" / "lean"
        package_root = root / packages_dir / name
        expected_rev = package.get("rev") if isinstance(package, dict) else None
        if package_root.is_dir() and package.get("type") == "git":
            actual_rev = subprocess.run(
                ["git", "-C", str(package_root), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            ).stdout.strip().lower()
            if not isinstance(expected_rev, str) or actual_rev != expected_rev.lower():
                raise ValueError(f"manifest dependency HEAD mismatch for {name}: {actual_rev}")
            checked_package_heads[name] = actual_rev
        if not build_root.is_dir():
            continue
        else:
            package_roots.append(build_root)
    source_path = root / SOURCE_REL
    source_lock = validate_source_bytes(source_path.read_bytes())
    return {
        "head": head,
        "lean_toolchain": toolchain,
        "mathlib_rev": EXPECTED_MATHLIB_REV,
        "mathlib_head": mathlib_head,
        "checked_package_heads": checked_package_heads,
        "package_search_roots": [str(path.relative_to(root)) for path in package_roots],
        "source": source_lock,
    }


def _run(command: list[str], *, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )


def _redact_output(text: str, pin_root: Path, fresh_root: Path | None = None) -> str:
    text = text.replace(str(pin_root), "<ATG_PIN>")
    text = text.replace(str(Path(__file__).resolve().parents[2]), "<WORKSPACE>")
    if fresh_root is not None:
        text = text.replace(str(fresh_root), "<FRESH_OLEAN>")
    return text


def audit(pin_root: Path, lean_arg: str) -> tuple[dict[str, Any], int]:
    receipt: dict[str, Any] = {
        "schema": "atg-alpha-leakage-consumer/v1",
        "status": "unverified_missing_input",
        "missing_inputs": [],
        "checks": {},
    }
    try:
        pin_root = pin_root.resolve(strict=True)
        pin = validate_pin(pin_root)
    except (OSError, ValueError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        receipt["status"] = "rejected_pin"
        receipt["error"] = str(exc)
        return receipt, 3
    receipt["pin"] = pin

    olean_root = pin_root / ".lake" / "build" / "lib" / "lean"
    package_roots = [pin_root / item for item in pin["package_search_roots"]]
    if not olean_root.is_dir():
        receipt["missing_inputs"].append("pinned build tree .lake/build/lib/lean")
    required_dependency = olean_root / "GoldbachATG" / "GlobalChenRank.olean"
    if not required_dependency.is_file():
        receipt["missing_inputs"].append("GoldbachATG.GlobalChenRank.olean")
    if receipt["missing_inputs"]:
        receipt["required_interface"] = {
            "atg_root": "pinned checkout via --atg-root",
            "olean_root": ".lake/build/lib/lean (under the pinned ATG checkout)",
            "lean_executable": "trusted Lean 4.37.0 executable path via --lean",
            "module": "GoldbachATG.AlphaLeakage",
            "expected_declarations": list(DECL_SHA256),
        }
        return receipt, 2

    lean = shutil.which(lean_arg) if not Path(lean_arg).is_absolute() else lean_arg
    if not lean or not Path(lean).is_file():
        receipt["status"] = "unverified_missing_input"
        receipt["missing_inputs"].append(f"Lean 4.37 executable: {lean_arg}")
        return receipt, 2
    version = _run([lean, "--version"], env=os.environ.copy(), cwd=pin_root)
    receipt["checks"]["lean_version_stdout"] = version.stdout.strip()
    if version.returncode != 0 or "version 4.37.0" not in version.stdout:
        receipt["status"] = "unverified_toolchain_mismatch"
        receipt["checks"]["lean_version_returncode"] = version.returncode
        return receipt, 2
    prefix_run = _run([lean, "--print-prefix"], env=os.environ.copy(), cwd=pin_root)
    if prefix_run.returncode != 0:
        receipt["status"] = "unverified_toolchain_mismatch"
        receipt["checks"]["lean_prefix_error"] = prefix_run.stderr
        return receipt, 2
    lean_prefix = Path(prefix_run.stdout.strip())

    probe_root = Path(__file__).with_name("probes")
    for label, filename in (
        ("positive", "AlphaLeakageConsumer.lean"),
        ("negative", "AlphaLeakageTargetRewriteNegative.lean"),
    ):
        digest = _sha256((probe_root / filename).read_bytes())
        if digest != PROBE_SHA256[label]:
            receipt["status"] = "rejected_probe_tampering"
            receipt["error"] = f"fixed {label} probe hash mismatch: {digest}"
            return receipt, 3
    dep_tool = Path(__file__).parents[1].parent / "kb" / "scripts" / "extract_transitive_deps.lean"
    if _sha256(dep_tool.read_bytes()) != PROBE_SHA256["dependencies"]:
        receipt["status"] = "rejected_probe_tampering"
        receipt["error"] = "fixed dependency extractor hash mismatch"
        return receipt, 3
    receipt["probe_sha256"] = dict(PROBE_SHA256)

    env = os.environ.copy()
    env["PATH"] = str(Path(lean).resolve().parent) + os.pathsep + env.get("PATH", "")
    env["LEAN_SYSROOT"] = str(lean_prefix)
    dependency_results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="atg-alpha-consumer-") as tmp:
        fresh_root = Path(tmp)
        fresh_module = fresh_root / "GoldbachATG" / "AlphaLeakage.olean"
        fresh_module.parent.mkdir(parents=True)
        fresh_goldbach = fresh_root / "GoldbachATG"
        fresh_goldbach.mkdir(exist_ok=True)
        package_root_olean = olean_root / "GoldbachATG.olean"
        if not package_root_olean.is_file():
            receipt["status"] = "unverified_missing_input"
            receipt["missing_inputs"].append("GoldbachATG.olean package root")
            return receipt, 2
        (fresh_root / "GoldbachATG.olean").symlink_to(package_root_olean)
        for built_olean in (olean_root / "GoldbachATG").glob("*.olean"):
            if built_olean.name == "AlphaLeakage.olean":
                continue
            (fresh_goldbach / built_olean.name).symlink_to(built_olean)
        env["LEAN_PATH"] = os.pathsep.join(
            [str(fresh_root), *(str(path) for path in package_roots)]
        )

        source_compile = _run(
            [
                lean,
                "-R",
                str(pin_root),
                "-o",
                str(fresh_module),
                str(pin_root / SOURCE_REL),
            ],
            env=env,
            cwd=pin_root,
        )
        receipt["checks"]["fixed_source_compile"] = {
            "returncode": source_compile.returncode,
            "stdout": _redact_output(source_compile.stdout, pin_root, fresh_root),
            "stderr": _redact_output(source_compile.stderr, pin_root, fresh_root),
        }
        if source_compile.returncode != 0 or not fresh_module.is_file():
            receipt["status"] = "failed_fixed_source_compile"
            return receipt, 1
        receipt["checks"]["fresh_olean_sha256"] = _sha256(fresh_module.read_bytes())

        positive = _run(
            [lean, "-R", str(pin_root), str(probe_root / "AlphaLeakageConsumer.lean")],
            env=env,
            cwd=pin_root,
        )
        receipt["checks"]["positive_typecheck"] = {
            "returncode": positive.returncode,
            "stdout": _redact_output(positive.stdout, pin_root, fresh_root),
            "stderr": _redact_output(positive.stderr, pin_root, fresh_root),
        }
        if positive.returncode != 0:
            receipt["status"] = "failed_positive_consumer"
            return receipt, 1
        if positive.stdout.count("depends on axioms:") < 2:
            receipt["status"] = "failed_consumer_axiom_print"
            return receipt, 1
        consumer_axioms: dict[str, list[str]] = {}
        for consumer_name in (
            "consumed_alpha_rank_split",
            "consumed_leakage_factor_bound",
        ):
            match = re.search(
                rf"'{consumer_name}' depends on axioms:\s*\[([^\]]*)\]",
                positive.stdout,
            )
            if match is None:
                receipt["status"] = "failed_consumer_axiom_print"
                receipt["checks"]["missing_consumer_axiom_output"] = consumer_name
                return receipt, 1
            axioms = [item.strip() for item in match.group(1).split(",") if item.strip()]
            unexpected = sorted(set(axioms) - AXIOM_ALLOWLIST)
            if unexpected:
                receipt["status"] = "failed_axiom_allowlist"
                receipt["checks"]["unexpected_consumer_axioms"] = unexpected
                return receipt, 1
            consumer_axioms[consumer_name] = axioms
        receipt["checks"]["consumer_axioms"] = consumer_axioms

        negative = _run(
            [lean, "-R", str(pin_root), str(probe_root / "AlphaLeakageTargetRewriteNegative.lean")],
            env=env,
            cwd=pin_root,
        )
        diagnostic = negative.stdout + "\n" + negative.stderr
        negative_line = re.search(
            r"AlphaLeakageTargetRewriteNegative\.lean:10:\d+: error: Type mismatch",
            diagnostic,
            re.IGNORECASE,
        )
        expected_negative = (
            negative.returncode != 0
            and "type mismatch" in diagnostic.lower()
            and negative_line is not None
            and "alphaRows 10 9 n" in diagnostic
            and "flattenInt n" in diagnostic
        )
        receipt["checks"]["target_rewrite_negative"] = {
            "returncode": negative.returncode,
            "expected_rejection": expected_negative,
            "diagnostic_mentions_type_mismatch": "type mismatch" in diagnostic.lower(),
            "diagnostic_matches_locked_target_line": negative_line is not None,
            "diagnostic_mentions_locked_declaration_target": (
                "alphaRows 10 9 n" in diagnostic and "flattenInt n" in diagnostic
            ),
            "stdout": _redact_output(negative.stdout, pin_root, fresh_root),
            "stderr": _redact_output(negative.stderr, pin_root, fresh_root),
        }
        if not expected_negative:
            receipt["status"] = "failed_negative_control"
            return receipt, 1

        for theorem in DECL_SHA256:
            dep_run = _run(
                [lean, "--run", str(dep_tool), "GoldbachATG.AlphaLeakage", f"GoldbachATG.{theorem}"],
                env=env,
                cwd=pin_root,
            )
            if dep_run.returncode != 0:
                receipt["status"] = "failed_dependency_audit"
                receipt["checks"]["dependency_stderr"] = _redact_output(
                    dep_run.stderr, pin_root, fresh_root
                )
                return receipt, 1
            try:
                report = json.loads(dep_run.stdout)
            except json.JSONDecodeError as exc:
                receipt["status"] = "failed_dependency_audit"
                receipt["checks"]["dependency_parse_error"] = str(exc)
                return receipt, 1
            if report.get("root") != f"GoldbachATG.{theorem}" or report.get("module") != "GoldbachATG.AlphaLeakage":
                receipt["status"] = "failed_dependency_audit"
                receipt["checks"]["dependency_root_mismatch"] = report
                return receipt, 1
            axioms = report.get("axioms")
            dependencies = report.get("dependencies")
            if not isinstance(axioms, list) or not isinstance(dependencies, list):
                receipt["status"] = "failed_dependency_audit"
                receipt["checks"]["invalid_dependency_report"] = report
                return receipt, 1
            if not set(axioms).issubset(AXIOM_ALLOWLIST):
                receipt["status"] = "failed_axiom_allowlist"
                receipt["checks"]["unexpected_axioms"] = sorted(set(axioms) - AXIOM_ALLOWLIST)
                return receipt, 1
            report["dependency_count"] = len(dependencies)
            report["dependency_names_sha256"] = _sha256(
                json.dumps(sorted(dependencies), separators=(",", ":")).encode("utf-8")
            )
            dependency_results[theorem] = report

    receipt["dependencies"] = dependency_results
    receipt["status"] = "verified_consumer_probe"
    return receipt, 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--atg-root", type=Path, default=Path(__file__).resolve().parents[2].parent / "atg-pin")
    parser.add_argument("--lean", default="lean", help="trusted Lean 4.37.0 executable; never runs Lake")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        receipt, code = audit(args.atg_root, args.lean)
    except subprocess.TimeoutExpired as exc:
        receipt = {
            "schema": "atg-alpha-leakage-consumer/v1",
            "status": "unverified_timeout",
            "error": f"trusted Lean probe exceeded {exc.timeout} seconds",
        }
        code = 2
    except OSError as exc:
        receipt = {
            "schema": "atg-alpha-leakage-consumer/v1",
            "status": "unverified_execution_error",
            "error": type(exc).__name__,
        }
        code = 2
    serialized = json.dumps(receipt, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        args.out.write_text(serialized, encoding="utf-8")
    summary: dict[str, Any] = {
        "schema": receipt.get("schema"),
        "status": receipt.get("status"),
        "outcome_code": code,
    }
    pin = receipt.get("pin", {})
    source_pin = pin.get("source", {})
    if pin:
        summary["source_lock"] = {
            "git_head": pin.get("head"),
            "lean_toolchain": pin.get("lean_toolchain"),
            "mathlib_rev": pin.get("mathlib_rev"),
            "source_sha256": source_pin.get("file_sha256"),
            "alpha_rank_split_sha256": source_pin.get("alpha_rank_split_sha256"),
            "leakage_factor_bound_sha256": source_pin.get("leakage_factor_bound_sha256"),
        }
    checks = receipt.get("checks", {})
    if "fresh_olean_sha256" in checks:
        summary["fresh_olean_sha256"] = checks["fresh_olean_sha256"]
    dependencies = receipt.get("dependencies", {})
    if dependencies:
        summary["dependencies"] = {
            name: {
                "dependency_count": report.get("dependency_count"),
                "dependency_names_sha256": report.get("dependency_names_sha256"),
                "axioms": report.get("axioms", []),
            }
            for name, report in dependencies.items()
        }
    negative = checks.get("target_rewrite_negative")
    if negative:
        summary["target_rewrite_negative"] = {
            "target": "alpha_rank_split at k=10,d=9 exact conclusion",
            "returncode": negative["returncode"],
            "expected_rejection": negative["expected_rejection"],
            "diagnostic_matches_locked_target_line": negative["diagnostic_matches_locked_target_line"],
        }
    if args.out:
        summary["receipt_written"] = args.out.name
    print(json.dumps(summary, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
