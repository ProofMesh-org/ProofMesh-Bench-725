"""Server-side calibration. Only the explicit challenge projection crosses MCP."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from blackboard import validate_review_evidence

MAX_ATTEMPTS = 3
GET_CHALLENGE = "pm1227_get_calibration_challenge"
SUBMIT_REVIEW = "pm1227_submit_calibration_review"
REVIEW_FIELDS = ("challenge_id", "verdict", "model_id", "verification_method", "evidence_summary", "defect_tags")
_TAGS = ("cutoff", "overlap", "endpoint", "cancellation", "axiom", "normalization")
_INSTRUCTIONS = (
    "Use rejected for a false general claim, needs_revision for a faulty calculation, "
    "accepted for a sound draft. Give exactly one defect_tags entry from " + ", ".join(_TAGS) +
    ". Explain the defect and include one exact integer check in evidence_summary as check=<integer>. "
    "Provide model_id and verification_method. Three submissions maximum."
)


@dataclass(frozen=True)
class _Case:
    draft: str
    verdict: str
    tag: str
    check: int
    reason: str


def _assigned(private_seed: str) -> _Case:
    # Vary the numerical witness as well as the template. No stored solution text.
    seed = int(private_seed, 16)
    n = 101 + (seed // 4) % 900
    p = (11, 13, 17, 19, 23, 29, 31, 37, 41, 43)[n % 10]
    cases = (
        _Case(f"Every integer m in [2,{p*p+1}] surviving division by all primes strictly below {p} "
              "is prime. Check the least surviving composite.", "rejected", "cutoff", p * p,
              r"\b(square|factor|divisor|excluded|strict)\b|平方|因子|严格"),
        _Case(f"In [1,{n}], the count coprime to 6 is N - floor(N/2) - floor(N/3) "
              f"for N={n}. Check the corrected count.", "needs_revision", "overlap",
              n - n // 2 - n // 3 + n // 6, r"\b(twice|double|overlap|intersection|multiples)\b|重复|两次|交集"),
        _Case(f"Lean draft computes the sum of i over Finset.range {n} as {n}*({n}+1)/2. "
              "Check the actual sum.", "needs_revision", "endpoint", n * (n - 1) // 2,
              r"\b(excludes?|excluded|exclusive|omits?|missing|endpoint|stops)\b|不含|端点|不包括"),
        _Case(f"For every even N, alternating signs annihilate every linear weight on 1..N. "
              f"Check the sum of i*(-1)^i at N={2*n}.", "rejected", "cancellation", n,
              r"\b(pairs?|pairing|odd|even|consecutive|cancel|imbalance)\b|配对|奇偶|抵消"),
    )
    return cases[seed % len(cases)]


def challenge_view(state: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "challenge_id": state["challenge_id"], "issued_at": state["issued_at"],
            "draft": _assigned(state["seed"]).draft, "instructions": _INSTRUCTIONS,
            "attempts_remaining": MAX_ATTEMPTS - state["attempts"]}


def passes(state: dict[str, Any], review: dict[str, Any]) -> bool:
    if set(review) != set(REVIEW_FIELDS) or review["challenge_id"] != state["challenge_id"]:
        return False
    evidence = review["evidence_summary"]
    try:
        validate_review_evidence(review["model_id"], review["verification_method"], evidence)
    except ValueError:
        return False
    case = _assigned(state["seed"])
    # Require a unique numerical witness and an explanation specific to this draft.
    checks = re.findall(r"\bcheck\s*=\s*(-?[0-9]+)(?=$|[\s;。]|[.,](?!\d))", evidence, re.I)
    return (review["verdict"] == case.verdict and review["defect_tags"] == [case.tag]
            and checks == [str(case.check)] and re.search(case.reason, evidence, re.I) is not None)
