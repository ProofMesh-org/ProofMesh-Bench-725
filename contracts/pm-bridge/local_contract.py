#!/usr/bin/env python3
"""Offline, append-only lifecycle contract for proof attempts.

No network is used here.  The HTTP client remains an opt-in integration edge;
this file defines locally verifiable state and replay rules.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import secrets
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCHEMA = "proofmesh/local-contract/v1"
AXIOMS = ("propext", "Classical.choice", "Quot.sound")

def canonical(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()

def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

class ContractError(ValueError): pass

class Ledger:
    """JSONL event ledger; duplicate event ids are idempotent only for same bytes."""
    def __init__(self, path: str | Path): self.path = Path(path)
    def events(self) -> list[dict[str, Any]]:
        if not self.path.exists(): return []
        events = [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line]
        seen: dict[str, dict[str, Any]] = {}
        for event in events:
            if not isinstance(event, dict) or not isinstance(event.get("event_id"), str):
                raise ContractError("malformed ledger event")
            unsigned = dict(event)
            recorded = unsigned.pop("event_sha256", None)
            if recorded != digest(canonical(unsigned)):
                raise ContractError("ledger event digest mismatch")
            event_id = event["event_id"]
            if event_id in seen:
                raise ContractError("duplicate ledger event id")
            seen[event_id] = event
        return events
    def append(self, event_id: str, kind: str, binding: dict[str, str], data: dict[str, Any] | None = None) -> dict[str, Any]:
        event = {"schema": SCHEMA, "event_id": event_id, "kind": kind, "binding": binding, "data": data or {}}
        event["event_sha256"] = digest(canonical(event))
        for old in self.events():
            if old["event_id"] == event_id:
                if old != event: raise ContractError("event id replay payload mismatch")
                return {"replayed": True, **old}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as f:
            f.write(canonical(event) + b"\n"); f.flush(); os.fsync(f.fileno())
        return {"replayed": False, **event}

def binding(task: str, attempt: str, source_version: str, artifact: bytes, author: str) -> dict[str, str]:
    return {"task_id": task, "attempt_id": attempt, "source_version": source_version,
            "artifact_sha256": digest(artifact), "author_id": author}

def record_review(ledger: Ledger, *, event_id: str, bound: dict[str, str], reviewer: str, accepted: bool, receipt: dict[str, str], now: int | None = None) -> dict[str, Any]:
    if type(accepted) is not bool: raise ContractError("accepted must be boolean")
    t = int(time.time()) if now is None else now
    events = ledger.events()
    claims = [e for e in events if e["kind"] == "claim" and e["binding"] == bound]
    submissions = [e for e in events if e["kind"] == "submission"
                   and e["binding"].get("task_id") == bound["task_id"]
                   and e["binding"].get("attempt_id") == bound["attempt_id"]]
    if not claims or not submissions: raise ContractError("review requires matching claim and submission")
    if len(submissions) != 1:
        raise ContractError("review requires exactly one submission for task/attempt")
    submitter = submissions[0]["data"].get("submitter_id")
    if submissions[0]["binding"] != bound:
        raise ContractError("submission binding mismatch")
    if reviewer in (bound["author_id"], submitter):
        raise ContractError("author or submitter cannot review own attempt")
    payload = {"reviewer_id": reviewer, "accepted": accepted, "receipt": receipt,
               "submission_event_id": submissions[0]["event_id"], "submitter_id": submitter}
    prior = [e for e in events if e["kind"] == "review" and e["binding"] == bound]
    if prior:
        # Ledger.append accepts an exact same-event replay, while any altered
        # payload or second review event remains rejected.
        if len(prior) == 1 and prior[0]["event_id"] == event_id:
            return ledger.append(event_id, "review", bound, payload)
        raise ContractError("attempt already reviewed; duplicate accounting refused")
    validate_receipt(bound, receipt, now=t)
    if receipt.get("author_id") != bound["author_id"]: raise ContractError("receipt author mismatch")
    if receipt.get("reviewer_id") != reviewer: raise ContractError("reviewer identity mismatch")
    if not any(c["data"].get("worker_id") == submitter
               and int(c["data"].get("expires_at", 0)) > t for c in claims):
        raise ContractError("submitter claim lease expired or missing")
    return ledger.append(event_id, "review", bound, payload)

def claim(ledger: Ledger, *, event_id: str, bound: dict[str, str], worker: str, expires_at: int, now: int | None = None) -> dict[str, Any]:
    if not any(e["kind"] == "dispatch" and e["binding"] == bound for e in ledger.events()): raise ContractError("claim requires prior dispatch")
    if expires_at <= (int(time.time()) if now is None else now): raise ContractError("claim is expired")
    return ledger.append(event_id, "claim", bound, {"worker_id": worker, "expires_at": expires_at})

def submission(ledger: Ledger, *, event_id: str, bound: dict[str, str], submitter: str, request_id: str, content_sha256: str, receipt: dict[str, Any], now: int | None = None) -> dict[str, Any]:
    t = int(time.time()) if now is None else now
    events = ledger.events()
    claims = [e for e in events if e["kind"] == "claim" and e["binding"] == bound and int(e["data"].get("expires_at", 0)) > t]
    if not claims: raise ContractError("submission requires active claim")
    if submitter != claims[-1]["data"].get("worker_id"): raise ContractError("submission identity mismatch")
    prior = [e for e in events if e["kind"] == "submission"
             and e["binding"].get("task_id") == bound["task_id"]
             and e["binding"].get("attempt_id") == bound["attempt_id"]]
    if prior and not (len(prior) == 1 and prior[0]["event_id"] == event_id):
        raise ContractError("task/attempt already has a submission")
    return ledger.append(event_id, "submission", bound, {"submitter_id":submitter,"request_id":request_id,"content_sha256":content_sha256,"receipt":receipt})

def readback(ledger: Ledger, *, event_id: str, bound: dict[str, str], request_id: str, content_sha256: str, receipt: dict[str, Any]) -> dict[str, Any]:
    submissions = [e for e in ledger.events() if e["event_id"] == event_id]
    if len(submissions) != 1:
        raise ContractError("readback submission event missing or duplicated")
    event = submissions[0]
    if event["kind"] != "submission" or event["binding"] != bound:
        raise ContractError("readback target binding mismatch")
    data = event["data"]
    if data.get("request_id") != request_id:
        raise ContractError("readback request_id mismatch")
    if data.get("content_sha256") != content_sha256:
        raise ContractError("readback content digest mismatch")
    if data.get("receipt") != receipt:
        raise ContractError("readback receipt mismatch")
    return ledger.append(f"readback-{event_id}", "readback", bound,
                         {"request_id": request_id, "content_sha256": content_sha256,
                          "receipt": receipt, "matched": True})

def validate_receipt(bound: dict[str, str], receipt: dict[str, str], *, now: int | None = None) -> None:
    for key in ("task_id", "attempt_id", "source_version", "artifact_sha256"):
        if receipt.get(key) != bound.get(key): raise ContractError(f"receipt {key} mismatch")
    if "expires_at" not in receipt: raise ContractError("receipt expiry missing")
    if int(receipt["expires_at"]) <= (int(time.time()) if now is None else now):
        raise ContractError("receipt expired")


# This program, not the submission, is the input to Lean. The submitted text is
# a string literal parsed in a fresh environment with its own import header.
_LEAN_DRIVER = r"""
import Lean.Elab.Frontend
import Lean.Util.CollectAxioms
import Lean.Meta.Transform

open Lean
set_option Elab.async false

private def spanOf (name : Name) : Elab.Command.CommandElabM Json := do
  let some ranges ← findDeclarationRanges? name | return .null
  let r := ranges.range
  return toJson #[r.pos.line, r.pos.column, r.endPos.line, r.endPos.column]

-- Only compare terms in their common imported environment. Names introduced
-- by the two files can coincide while denoting different definitions.
private def commonType (base env : Environment) (ty : Expr) : CoreM Expr := do
  Core.transform ty (pre := fun e => do
    let .const name levels := e | return .continue
    if base.contains name then return .done e
    let some (.defnInfo d) := env.toKernelEnv.find? name | throwError "unshared constant"
    return .visit (d.value.instantiateLevelParams d.levelParams levels))

private def sameType (base : Environment) (header : Elab.HeaderSyntax)
    (original : String) (candidate : ConstantInfo) : Elab.Command.CommandElabM Bool := do
  let ctx := Parser.mkInputContext original "<original>"
  let (hdr, parser, msgs) ← Parser.parseHeader ctx
  if Elab.headerToImports hdr != header.imports || Elab.HeaderSyntax.isModule hdr != header.isModule ||
      msgs.hasErrors then return false
  let st ← Elab.IO.processCommands ctx parser (Elab.Command.mkState base msgs {})
  if st.commandState.messages.hasErrors || !st.commands.back?.any (·.isOfKind ``Parser.Command.eoi) then
    return false
  let env := st.commandState.env
  let some ref := env.toKernelEnv.find? candidate.name | return false
  if ref.levelParams.length != candidate.levelParams.length || ref.isTheorem != candidate.isTheorem then
    return false
  let ty := ref.instantiateTypeLevelParams (candidate.levelParams.map Level.param)
  let a ← Elab.Command.liftCoreM <| commonType base env ty
  let b ← Elab.Command.liftCoreM <| commonType base (← getEnv) candidate.type
  let .ok same := Kernel.isDefEq base {} a b | return false
  return same

private def steps (seq : Syntax) : Array Syntax :=
  if seq.isOfKind ``Parser.Tactic.tacticSeq && seq[0].isOfKind ``Parser.Tactic.tacticSeq1Indented
  then seq[0][0].getSepArgs else #[]

-- Match complete syntax nodes, never tokens found inside a nested proof.
private partial def routineStep (base : Environment) (t : Syntax) (allowExact : Bool) : Bool := Id.run do
  if t.isOfKind ``Parser.Tactic.«tactic_<;>_» then
    return (t[0].isOfKind ``Parser.Tactic.intros || routineStep base t[0] allowExact) &&
           routineStep base t[2] allowExact
  if allowExact && t.isOfKind ``Parser.Tactic.exact then
    let arg := t[1]
    return arg.isIdent || (arg.isOfKind ``Parser.Term.app && arg[0].isIdent &&
      arg[1].getArgs.all fun a => a.isIdent || a.isNatLit?.isSome)
  let keyword := t[0].getAtomVal
  unless ["simp", "simp_all", "omega", "decide", "trivial", "rfl", "grind", "aesop",
          "linarith", "norm_num", "ring", "tauto"].contains keyword do return false
  let .ok bare := Parser.runParserCategory base `tactic keyword | return false
  return t == bare

private def routineGoal (base : Environment) (proof : Syntax) : Option Syntax := do
  let ts := steps proof[1]
  if !ts.isEmpty && ts.all (fun t => routineStep base t true) then return proof[0]
  -- #109 uses first with one or more solve branches and a final goal check.
  let #[choice] := ts | none
  guard (choice.isOfKind ``Parser.Tactic.first)
  let branches := choice[1].getArgs
  guard (branches.size >= 2)
  for branch in branches.pop do
    let #[attempt] := steps branch[1] | none
    guard (attempt.isOfKind ``Lean.solveTactic)
    let #[alt] := attempt[1].getArgs | none
    let #[t] := steps alt[1] | none
    guard (routineStep base t false)
  let #[last] := steps (← branches.back?)[1] | none
  guard (last.isOfKind ``Parser.Tactic.done)
  return last

private def routineSpan (base : Environment) (commands : Array Syntax) (map : FileMap)
    (name : Name) : Json := Id.run do
  for cmd in commands do
    -- A local macro or tactic registration can give a trusted spelling new semantics.
    if [``Parser.Command.open, ``Parser.Command.section, ``Parser.Command.variable,
        ``Parser.Command.namespace, ``Parser.Command.set_option].contains cmd.getKind then continue
    unless cmd.isOfKind ``Parser.Command.declaration && cmd[0][1].isNone do return .null
    let d := cmd[1]
    unless d.isOfKind ``Parser.Command.theorem && d[1][0].getId == name &&
        d[3].isOfKind ``Parser.Command.declValSimple do continue
    let proof := d[3][1]
    unless proof.isOfKind ``Parser.Term.byTactic do continue
    let some goal := routineGoal base proof | continue
    let some start := goal.getPos? | continue
    let some r := proof.getRange? | continue
    let a := map.toPosition start
    let b := map.toPosition r.stop
    return toJson #[a.line, a.column, b.line, b.column]
  return .null

private def inspectSource (source target helper original : String) : Elab.Command.CommandElabM Json := do
  let ctx := Parser.mkInputContext source "<stdin>"
  let (hdr, parser, msgs) ← Parser.parseHeader ctx
  -- One synchronous frontend per process. Imported initializers need to run
  -- exactly as they do at Lean startup, before processing the submission.
  unsafe enableInitializersExecution
  let (base, msgs) ← Elab.processHeader hdr {} msgs ctx (leakEnv := true)
  if msgs.hasErrors then throwError "invalid imports"
  let st ← Elab.IO.processCommands ctx parser (Elab.Command.mkState base msgs {})
  unless st.commands.back?.any (·.isOfKind ``Parser.Command.eoi) do
    return Json.mkObj [("interrupted", toJson true)]
  let mut output := ""
  let mut errors := #[]
  let mut ends := #[]
  for msg in st.commandState.messages.toList do
    let m ← msg.serialize
    output := output ++ m.toString
    if m.severity == .error then
      errors := errors.push (Json.arr #[toJson m.pos.line, toJson m.pos.column, toJson (toString m.kind), toJson m.data])
      ends := ends.push (toJson m.endPos)
  let result := [("output", toJson output), ("errors", Json.arr errors),
                 ("errorEnds", Json.arr ends),
                 ("failed", toJson st.commandState.messages.hasErrors)]
  let env := st.commandState.env
  let name := target.toName
  if base.contains name then return Json.mkObj result
  withEnv env do
    let some info := env.toKernelEnv.find? name | return Json.mkObj result
    let axs ← collectAxioms name
    let mut fields := [("target", toJson (toString info.name)), ("axioms", toJson (axs.map toString)),
                       ("span", ← spanOf name)]
    unless helper.isEmpty do
      let dep := helper.toName
      let used := info.getUsedConstantsAsSet.contains dep
      let independent := !env.contains dep && !used && !st.commands.any (Syntax.hasIdent dep)
      fields := [("helperSpan", ← spanOf dep), ("direct", toJson used),
                 ("independent", toJson independent)] ++ fields
      if !original.isEmpty && (independent || !st.commandState.messages.hasErrors) then
        fields := [("sameType", toJson (← sameType base hdr original info)),
                   ("routineSpan", routineSpan base st.commands ctx.fileMap name)] ++ fields
    return Json.mkObj (fields ++ result)

private def report (tag source target helper original : String) : Elab.Command.CommandElabM Unit := do
  let (noise, data) ← IO.FS.withIsolatedStreams (inspectSource source target helper original)
  IO.println (tag ++ (Json.mkObj [("noise", toJson noise), ("data", data)]).compress)
"""


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    """Terminate a timed-out verifier and every child it launched."""
    if os.name == "posix":
        # start_new_session makes pid the group ID. The group can outlive
        # its leader when a descendant still holds a pipe open.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass  # Fall back to killing the direct child.
    proc.kill()


_LEAN_ENV_ALLOWLIST = (
    "PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL",
    "LEAN_PATH", "LEAN_SYSROOT", "ELAN_HOME",
    "SYSTEMROOT", "COMSPEC", "WINDIR",
)


def _sanitized_lean_env() -> dict[str, str]:
    """仅向 Lean 子进程传递最小白名单环境变量，剥离全部令牌与密钥。"""
    return {k: v for k, v in os.environ.items() if k in _LEAN_ENV_ALLOWLIST}


def _posix_lean_rlimits(timeout: float):
    def _apply() -> None:
        try:
            import resource
            cpu_secs = max(30, int(timeout) + 10)
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_secs, cpu_secs))
            fsize = 64 * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
        except Exception:
            pass
    return _apply


def _run_lean_command(command: list[str], program: str, timeout: float, *,
                      supervised: bool = False) -> tuple[int, str, str, bool]:
    """Run Lean in its own process group with minimal env and POSIX resource limits."""
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "encoding": "utf-8",
        "env": _sanitized_lean_env(),
        "start_new_session": (os.name == "posix" and not supervised),
    }
    if os.name == "posix":
        popen_kwargs["preexec_fn"] = _posix_lean_rlimits(timeout)
    proc = subprocess.Popen(command, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(program + "\n", timeout=timeout)
    except subprocess.TimeoutExpired:
        if supervised:
            proc.kill()  # The gateway owns the process group and checks it before releasing its slot.
        else:
            _kill_process_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=1.0)
        except subprocess.TimeoutExpired:
            # A detached child can retain a pipe even after the group dies.
            # Keep cleanup within the outer adapter's five-second grace.
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            proc.wait(timeout=1.0)
            stdout = stderr = ""
        return proc.returncode, stdout or "", stderr or "", True
    return proc.returncode, stdout or "", stderr or "", False


def _run_lean_driver(request: dict[str, Any]) -> int:
    """Only release authenticated kernel results on the contract's axiom channel."""
    nonce = secrets.token_hex(32)
    target = request["declaration"]
    args = (nonce, request["source"], target, request["helper"], request["original"])
    program = _LEAN_DRIVER + "run_cmd report " + " ".join(json.dumps(s, ensure_ascii=False) for s in args)
    try:
        deadline = request.get("online_deadline")
        timeout = request["timeout"]
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                print(json.dumps({"reason": "timeout"}), file=sys.stderr)
                return 2
        returncode, stdout, stderr, timed_out = _run_lean_command(
            request["command"], program, timeout, supervised=deadline is not None
        )
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        reason = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "lean_missing"
        print(json.dumps({"reason": reason}), file=sys.stderr)
        return 2

    if timed_out:
        print(json.dumps({"reason": "timeout", "stderr": stderr[-4000:]}), file=sys.stderr)
        return 2

    # Never forward the candidate's stdout as a receipt. One complete response
    # must come from the driver after processing the end-of-input command.
    try:
        if returncode or not stdout.startswith(nonce):
            raise ValueError("missing Lean receipt")
        packet = json.loads(stdout[len(nonce):])
    except ValueError:
        print(json.dumps({"reason": "lean_driver_failed", "stderr": stderr[-4000:]}), file=sys.stderr)
        return 2
    data = packet["data"]
    output = packet["noise"] + data.pop("output", "")
    axioms = data.pop("axioms", None)
    reason = None
    if data.get("interrupted"):
        reason = "lean_interrupted"
    elif any(line.strip().startswith(f"'{target}' ") for line in output.splitlines()):
        reason = "ambiguous_axiom_output"
    elif data.get("target") != target or axioms is None:
        # An ill-typed declaration may never reach the kernel. Its original
        # elaborator errors still matter for a deletion replay.
        if not data.get("failed"):
            reason = "missing_target"
    else:
        summary = f"depends on axioms: [{', '.join(axioms)}]" if axioms else "does not depend on any axioms"
        print(f"'{target}' {summary}")
    # Diagnostics are always data, even when they themselves resemble a receipt.
    meta = {"stdout": output, "stderr": stderr}
    # Preserve the typed error count and ranges for M4 before clipping display
    # output. These diagnostics cannot authorize a receipt or a replay verdict.
    ends = data.pop("errorEnds", [])
    if data.get("failed") and not reason and not stderr:
        errors = data.get("errors", [])
        meta["diagnostics"] = {
            "stdout_chars": len(output), "stderr_chars": 0,
            "single_unsolved": len(errors) == 1 and errors[0][2] == "Tactic.unsolvedGoals",
        }
        if len(output) <= 2000 and len(ends) == len(errors):
            meta["error_ranges"] = [
                {"pos": {"line": line, "column": col}, "endPos": end, "kind": kind, "data": message}
                for (line, col, kind, message), end in zip(errors, ends)
            ]
    if reason:
        meta["reason"] = reason
    if request["helper"]:
        if len(output) > 2000:
            data.pop("errors", None)
        meta["replay"] = data
    print(json.dumps(meta, ensure_ascii=True), file=sys.stderr)
    return 1 if data.get("failed") else 0


class _OnlineAbort(RuntimeError):
    """No online kernel receipt may survive this outcome."""


def _reap_online_driver(proc: subprocess.Popen[str]) -> bool:
    """The driver and its supervised child share one POSIX process group."""
    clean = True
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        clean = False
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        clean = False
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                clean = False
    # The group may outlive its leader until adopted children have been reaped.
    for _ in range(20):
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return clean
        except OSError:
            return False
        time.sleep(0.05)
    return False


def _online_driver(command: list[str], payload: str, deadline: float,
                   cancelled: Callable[[], bool] | None) -> subprocess.CompletedProcess[str]:
    if os.name != "posix":
        raise _OnlineAbort("lean_supervisor_unavailable")
    if cancelled and cancelled():
        raise _OnlineAbort("lean_disconnected")
    if time.monotonic() >= deadline:
        raise _OnlineAbort("timeout")
    proc = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", start_new_session=True, env=_sanitized_lean_env(),
    )
    try:
        data: str | None = payload
        while True:
            if cancelled and cancelled():
                raise _OnlineAbort("lean_disconnected")
            left = deadline - time.monotonic()
            if left <= 0:
                raise _OnlineAbort("timeout")
            try:
                stdout, stderr = proc.communicate(data, timeout=min(left, 0.25))
            except subprocess.TimeoutExpired:
                data = None  # Continue the same operation. Never resubmit the request.
                continue
            return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
    finally:
        try:
            clean = _reap_online_driver(proc)
        except Exception as exc:
            raise _OnlineAbort("lean_cleanup_unconfirmed") from exc
        if not clean:
            raise _OnlineAbort("lean_cleanup_unconfirmed")


def lean_check(source: str, *, declaration: str = "smoke_true", command: list[str] | None = None,
               timeout: float = 20.0, helper: str = "", original: str = "",
               online_deadline: float | None = None, cancelled: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Check the exact local target. Keep untrusted Lean output off the receipt channel."""
    if re.search(r"\b(sorry|sorryAx|admit)\b", source):
        return {"status": "rejected", "reason": "placeholder_proof_forbidden", "duration_ms": None}
    if not re.fullmatch(r"[\w']+(?:\.[\w']+)*", declaration):
        return {"status": "unverified", "reason": "invalid_declaration", "duration_ms": None}
    start = time.monotonic()
    request = dict(source=source, declaration=declaration, command=command or ["lean", "--stdin"],
                   timeout=timeout, helper=helper, original=original)
    # Only the adapter owns the raw Lean pipes. The online caller also supervises
    # the adapter itself and waits for group cleanup before accepting a receipt.
    driver = [sys.executable, "-I", "-B", "-X", "utf8", __file__, "--lean-driver"]
    try:
        if online_deadline is not None:
            deadline = min(online_deadline, start + timeout)
            request["online_deadline"] = deadline
            proc = _online_driver(driver, json.dumps(request), deadline, cancelled)
            if time.monotonic() >= deadline:
                raise _OnlineAbort("timeout")
            if cancelled and cancelled():
                raise _OnlineAbort("lean_disconnected")
        else:
            proc = subprocess.run(driver, input=json.dumps(request), encoding="utf-8",
                                  capture_output=True, timeout=timeout + 5)
        meta = json.loads(proc.stderr or "{}")
    except _OnlineAbort as exc:
        return {"status": "unverified", "reason": str(exc), "duration_ms": int((time.monotonic()-start)*1000)}
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        reason = ("timeout" if isinstance(exc, subprocess.TimeoutExpired) else
                  "lean_missing" if isinstance(exc, OSError) else "lean_driver_failed")
        return {"status": "unverified", "reason": reason, "duration_ms": int((time.monotonic()-start)*1000)}
    duration = int((time.monotonic() - start) * 1000)
    if proc.returncode not in (0, 1):
        return {"status": "unverified", "reason": meta.get("reason", "lean_driver_failed"),
                "duration_ms": duration, "stderr": meta.get("stderr", "")}
    line = proc.stdout.strip()
    axioms = None
    if line == f"'{declaration}' does not depend on any axioms":
        axioms = []
    elif listed := re.fullmatch(rf"'{re.escape(declaration)}' depends on axioms: \[(.*?)\]", line):
        body = listed.group(1).strip()
        parsed = [] if not body else [item.strip() for item in body.split(",")]
        if all(parsed) and len(set(parsed)) == len(parsed):
            axioms = parsed
    status = "unverified" if axioms is None else "kernel_checked"
    # An absent receipt cannot verify a standalone target. Deletion replays
    # still need the explicit compile rejection to classify a missing helper.
    if proc.returncode and axioms is None and not helper:
        meta.setdefault("reason", "lean_compile_failed")
    elif proc.returncode or (axioms is not None and any(a not in AXIOMS for a in axioms)):
        status = "rejected"
    output = meta.pop("stdout", "") + proc.stdout
    return {**meta, "status": status, "exit_code": proc.returncode, "axioms": axioms,
            "stdout_truncated": len(output) > 2000, "stdout": output[-2000:],
            "stderr": meta.get("stderr", "")[-4000:], "duration_ms": duration}


def stages(*, exploration: str, accepted: bool | None, kernel: dict[str, Any], axioms: list[str] | None) -> dict[str, Any]:
    if accepted is not None and type(accepted) is not bool: raise ContractError("accepted must be boolean or null")
    kernel_axioms = kernel.get("axioms")
    if (kernel.get("status") != "kernel_checked" or axioms is None
            or not isinstance(kernel_axioms, list)
            or any(a not in AXIOMS for a in kernel_axioms)):
        axiom_state = "unverified"
    else:
        axiom_state = "checked" if sorted(axioms) == sorted(kernel_axioms) else "rejected"
    return {"exploration_report": exploration, "human_acceptance": accepted,
            "lean_kernel": kernel.get("status", "unverified"),
            "axiom_check": axiom_state,
            "axioms": axioms if axioms is not None else []}


if __name__ == "__main__" and sys.argv[1:] == ["--lean-driver"]:
    raise SystemExit(_run_lean_driver(json.load(sys.stdin)))
