"""Score only after the two packet-bound, independent reviews have been received."""

from __future__ import annotations

from collections import Counter
from statistics import mean

from .blinding import PACKETS
from .schema import FRONTIER, fields, identifier, require, strings, text, timestamp


def agreement(left: list, right: list) -> dict:
    require(left and len(left) == len(right), "unpaired ratings")
    n = len(left)
    a, b = Counter(left), Counter(right)
    matches = sum(x == y for x, y in zip(left, right))
    chance = sum(a[k] * b[k] for k in a)
    return dict(n=n, exact_agreement=matches / n,
                mean_absolute_difference=mean(abs(x - y) for x, y in zip(left, right)),
                cohens_kappa=(n * matches - chance) / (n * n - chance) if chance != n * n else None)


def _rating(rating: dict) -> None:
    score, depth = rating["score"], rating["frontier_depth"]
    require(type(score) in (float, int) and 0 <= score <= 10, "score must be in [0,10]")
    require(type(depth) is int and 0 <= depth < len(FRONTIER), "invalid Frontier Depth")


def _packet(rating: dict, key: dict, packet: str, plan: dict, *, third=False) -> None:
    fields(rating, "sha256 score frontier_depth verified_goals" + (" reason" if third else ""))
    require(rating["sha256"] == key["artifact_hashes"][packet + "/submission.json"], "wrong packet digest")
    _rating(rating)
    require(set(strings(rating["verified_goals"])) <= plan["subgoals"].keys(), "unknown reviewed goal")
    if third:
        text(rating["reason"])


def resolve(plan: dict, key: dict, reviews: list[dict], third: dict | None, participants: set) -> dict:
    require(len(reviews) == 2, "two independent reviews required")
    raters = set(participants)
    for card in reviews:
        fields(card, "reviewer_id calibration submitted_at packets")
        require(identifier(card["reviewer_id"]) not in raters, "reviewer conflict")
        raters.add(card["reviewer_id"])
        cal = card["calibration"]
        fields(cal, "item_sha256 rated_at score frontier_depth")
        _rating(cal)
        require(cal["item_sha256"] == plan["artifact_hashes"]["calibration.json"], "wrong calibration item")
        require(timestamp(plan["created_at"]) <= timestamp(cal["rated_at"]) <= timestamp(key["blinded_at"])
                <= timestamp(card["submitted_at"]), "calibrate before blind review")
        require(set(card["packets"]) == set(PACKETS), "incomplete review")
        for packet in PACKETS:
            _packet(card["packets"][packet], key, packet, plan)

    left, right = (r["packets"] for r in reviews)
    cal1, cal2 = (r["calibration"] for r in reviews)
    calibration = dict(score_difference=abs(cal1["score"] - cal2["score"]),
                       depth_agreement=cal1["frontier_depth"] == cal2["frontier_depth"])
    agreement_stats = {k: agreement([left[p][k] for p in PACKETS], [right[p][k] for p in PACKETS])
                       for k in ("score", "frontier_depth")}
    disputes, result = [], {}
    for packet in PACKETS:
        a, b = left[packet], right[packet]
        if (abs(a["score"] - b["score"]) > 0.5 or a["frontier_depth"] != b["frontier_depth"]
                or set(a["verified_goals"]) != set(b["verified_goals"])):
            disputes.append(packet)
        else:
            result[packet] = dict(a, score=(a["score"] + b["score"]) / 2)
    if third is not None:
        fields(third, "reviewer_id submitted_at packets")
        require(identifier(third["reviewer_id"]) not in raters, "adjudicator conflict")
        require(timestamp(third["submitted_at"]) >= max(timestamp(r["submitted_at"]) for r in reviews),
                "premature adjudication")
        require(disputes and set(third["packets"]) == set(disputes), "adjudicate exactly the disputed packets")
        for p, decision in third["packets"].items():
            _packet(decision, key, p, plan, third=True)
            result[p] = decision
    return dict(calibration=calibration, agreement=agreement_stats, disputes=disputes,
                unresolved=[] if third else disputes,
                resolved={key["mapping"][p]: rating for p, rating in result.items()})
