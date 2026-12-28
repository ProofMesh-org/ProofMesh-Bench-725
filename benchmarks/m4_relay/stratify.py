"""Deterministic model-family stratified assignment."""

from __future__ import annotations

import hashlib
import random
from collections import defaultdict
from typing import Any, Iterable, Mapping

from .schema import ARMS, require, text


def _seed(seed: int, family: str, stage: str) -> int:
    return int.from_bytes(hashlib.sha256(f"{seed}\0{family}\0{stage}".encode()).digest()[:8], "big")


def stratified_assignment(participants: Iterable[Any] | Mapping[str, Iterable[str]], *, seed: int = 0,
                          arms: tuple[str, ...] = ARMS) -> list[dict[str, str]]:
    require(type(seed) is int and arms and len(set(arms)) == len(arms), "invalid assignment parameters")
    rows = []
    if isinstance(participants, Mapping):
        participants = [{"participant_id": pid, "model_family": family} for family, ids in participants.items() for pid in ids]
    for item in participants:
        if isinstance(item, Mapping):
            pid, family, stage = item.get("participant_id", item.get("id")), item.get("model_family", item.get("family")), item.get("stage", "all")
        else:
            pid, family, stage = item
        rows.append({"participant_id": text(str(pid)), "model_family": text(str(family)), "stage": text(str(stage))})
    require(rows and len({row["participant_id"] for row in rows}) == len(rows), "participants must be unique")
    groups = defaultdict(list)
    for row in rows:
        groups[(row["model_family"], row["stage"])].append(row)
    assigned = []
    for (family, stage), group in sorted(groups.items()):
        seed_value = _seed(seed, family, stage)
        random.Random(seed_value).shuffle(group)
        for index, row in enumerate(group):
            assigned.append(dict(row, arm=arms[(seed_value + index) % len(arms)]))
    return sorted(assigned, key=lambda row: row["participant_id"])


assign = stratified_assignment


def balance_report(assignments: Iterable[Mapping[str, str]], *, arms: tuple[str, ...] = ARMS) -> dict[str, Any]:
    counts = defaultdict(lambda: defaultdict(lambda: {arm: 0 for arm in arms}))
    for row in assignments:
        require(row.get("arm") in arms, "unknown arm")
        counts[row["model_family"]][row.get("stage", "all")][row["arm"]] += 1
    violations = []
    for family, stages in counts.items():
        for stage, values in stages.items():
            if max(values.values()) - min(values.values()) > 1:
                violations.append({"model_family": family, "stage": stage, "counts": dict(values)})
    return {"counts": {family: dict(stages) for family, stages in counts.items()},
            "max_imbalance": max((max(v.values()) - min(v.values()) for stages in counts.values() for v in stages.values()), default=0),
            "balanced": not violations, "violations": violations}


check_balance = balance_report
