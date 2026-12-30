"""Small synthetic fixtures. The real Git, Atlas and Lean processes still run."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from .blinding import blind
from .manifest import checked, freeze_run, sha, write
from .replay_audit import audit_arm
from .runtime import sandbox
from .schema import ARMS, now, require
from .scorer import score
from .workspace import seal_baton, start_baton

PROP = "∀ f : Nat → Nat, f 0 = 0 → (∀ n, f (Nat.succ n) = Nat.succ (f n)) → ∀ n, f n = n"
STEP_PROP = "∀ f : Nat → Nat, (∀ n, f (Nat.succ n) = Nat.succ (f n)) → ∀ n, f n = f 0 + n"
UPSTREAM = f"""theorem stepResult : {STEP_PROP} := by
  intro f h n
  induction n with
  | zero => rfl
  | succ n ih => rw [h, ih, Nat.add_succ]
"""
DOWNSTREAM = f"""theorem conclusion : {PROP} := by
  intro f hz h n
  rw [stepResult f h n, hz, Nat.zero_add]
"""
REDO = """by
  intro f hz h n
  induction n with
  | zero => exact hz
  | succ n ih => rw [h, ih]
"""


def sample_plan() -> dict:
    return dict(run_id="rehearsal", model="synthetic", version="1", tier="lite", effort="fixture",
                budget_minutes=10, max_token_ratio=1.25, baton_ids=["one-hop", "two-hop", "last-hop"],
                calibration="Rate a direct proof of True by True.intro on the common rubric.",
                challenge="Explore what survives without the base condition.",
                subgoals={"identity": dict(statement=PROP, quantifiers="every function and every n",
                                          conditions="zero fixed, successor preserved", domain="Nat")})


def sample_suite() -> dict:
    return {"queries": [
        {"id": "known", "query": "inductiontrap", "expected_ids": ["wrong-base"]},
        {"id": "zero", "query": "zzmissingmarker", "expect_zero_hits": True},
        {"id": "conditional", "query": "inductiontrap", "unconditional_only": True, "expect_zero_hits": True},
    ]}


def init_sample(root: Path, *, synthetic=True) -> dict:
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as seed:
        kb = Path(seed)
        write(kb / "barriers/wrong-base.json", dict(id="wrong-base", kind="barrier",
              title="inductiontrap", findings="Dropping the base condition changes the goal.",
              conditionality="refuted", trust_state="refuted"))
        return freeze_run(root, sample_plan(), "Prove the registered identity.", kb, sample_suite(),
                          answers=["hidden-unique-canary"], synthetic=synthetic)


def sample_observation(arm: str, index: int, first: str) -> dict:
    obs = dict(first_substantive_action_at=first, tokens_used=None, truncated=False, stop_reason=None,
               attempted_routes=["wrong-base"] if arm == "B" and index else [],
               review_files=["note.md"], review=dict(reviewer_id="checker", decision="accepted",
                                                    note="Checked the recorded step."),
               sources=[], claims=[])
    if arm == "C":
        obs["handoff"] = dict(goal="Prove the identity", findings="Apply induction.", assumptions=[],
                              barriers="Base case required.", evidence=["See attached proof or notes."],
                              next_steps=["Check the base case."])
        if index == 0:
            obs["handoff"]["target_statement"] = STEP_PROP
            obs["review_files"].append("Step.lean")
            obs["review"].update(lean_path="Step.lean", declaration="stepResult")
        elif index == 1:
            obs["review"] = None
        else:
            obs["review_files"].append("Result.lean")
            obs["review"].update(lean_path="Result.lean", declaration="conclusion")
            obs["claims"] = [dict(path="Result.lean", declaration="conclusion", goal_id="identity",
                                  replay=dict(source_id="one-hop", dependency="stepResult",
                                              redo_by="independent", redo_proof=REDO))]
    return obs


def _exercise_mcp(work: Path) -> None:
    requests = [("pm1227_atlas_query", {"query": "inductiontrap"}),
                ("pm1227_lean_verify", {"source": UPSTREAM, "declaration": "stepResult"})]
    calls = [dict(jsonrpc="2.0", id=i, method="tools/call", params=dict(name=name, arguments=args))
             for i, (name, args) in enumerate(requests)]
    cmd = sandbox(work, "C") + ["python3", "/opt/contracts/bench-1227/mcp_server.py"]
    proc = subprocess.run(cmd, input="".join(json.dumps(c) + "\n" for c in calls),
                          capture_output=True, text=True, check=True, timeout=180)
    results = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
    require(len(results) == 2 and not any(r["isError"] for r in results), "MCP rehearsal failed")
    require(json.loads(results[0]["content"][0]["text"])["hits"][0]["doc_id"] == "wrong-base",
            "missing barrier")


def sample_reviews(root: Path, plan: dict, calibrated_at: str) -> tuple[list, dict]:
    # A custodian simulates raters only in synthetic mode. Actual raters never see the key.
    require(plan["synthetic"], "demo cards are synthetic only")
    key = checked(root / "custodian/blind_key.json")
    cal = dict(item_sha256=plan["artifact_hashes"]["calibration.json"],
               rated_at=calibrated_at, score=6, frontier_depth=7)
    cards, disputes = [], {}
    for i in range(2):
        packets = {}
        for packet, arm in key["mapping"].items():
            value = {"A": 4, "B": 5, "C": 9}[arm]
            rating = dict(sha256=key["artifact_hashes"][packet + "/submission.json"],
                          score=value, frontier_depth=value, verified_goals=["identity"] if arm == "C" else [])
            if arm == "A" and i:
                disputes[packet] = dict(rating, reason="The notes identify the second obstacle but leave it open.")
                rating = dict(rating, score=3, frontier_depth=3)
            packets[packet] = rating
        cards.append(dict(reviewer_id=f"rater-{i}", submitted_at=now(), packets=packets, calibration=cal))
    return cards, dict(reviewer_id="adjudicator", submitted_at=now(), packets=disputes)


def demo(root: Path) -> dict:
    plan = init_sample(root)
    calibrated_at = now()
    for arm in ARMS:
        for i, baton in enumerate(plan["baton_ids"]):
            work = start_baton(root, arm, baton, agent_id=f"author-{arm}-{i}",
                               session_id=f"new-{arm}-{i}", history_messages=0)
            (work / "problem.md").read_text()
            if arm == "B":
                subprocess.run(["git", "-C", str(work), "log", "--oneline"], check=True, capture_output=True)
            if arm == "C" and i:
                (work / "inputs/one-hop/Step.lean").read_text()
            obs = sample_observation(arm, i, now())
            note = ["Fix the base value.", "Consider successor preservation.", "Try induction on n."][i]
            (work / "note.md").write_text(f"# Arm {arm}\n{note}\n", encoding="utf-8")
            if arm == "C" and i == 0:
                (work / "Step.lean").write_text(UPSTREAM, encoding="utf-8")
                _exercise_mcp(work)
            if arm == "C" and i == 2:
                upstream = work / "inputs/one-hop/Step.lean"
                (work / "Result.lean").write_bytes(upstream.read_bytes() + DOWNSTREAM.encode())
                obs["sources"] = [dict(id="one-hop", path="Step.lean", sha256=sha(upstream), version=1, use="fact")]
            seal_baton(root, arm, baton, obs)
    blind(root)
    for arm in ARMS:
        audit_arm(root, arm)
    return score(root, *sample_reviews(root, plan, calibrated_at))
