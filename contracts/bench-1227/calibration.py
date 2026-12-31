"""Server-side calibration. Only the explicit challenge projection crosses MCP."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from blackboard import starts_with_review_placeholder, validate_review_evidence

MAX_ATTEMPTS = 3
GET_CHALLENGE = "pm1227_get_calibration_challenge"
SUBMIT_REVIEW = "pm1227_submit_calibration_review"
REVIEW_FIELDS = ("challenge_id", "verdict", "model_id", "verification_method", "evidence_summary", "defect_tags")
_TAGS = ("cutoff", "overlap", "endpoint", "cancellation", "axiom", "normalization")
_INSTRUCTIONS = (
    "Use rejected for a false general claim, needs_revision for a faulty calculation, "
    "accepted for a sound draft. Give exactly one defect_tags entry from " + ", ".join(_TAGS) +
    ". Explain the mathematical failure mechanism clearly in prose (do not give symbols alone) "
    "and include one exact integer check in evidence_summary as check=<integer>. "
    "Provide model_id and verification_method. Three submissions maximum."
)


@dataclass(frozen=True)
class _Case:
    draft: str
    verdict: str
    tag: str
    check: int
    subject: str
    failure: str


def _assigned(private_seed: str) -> _Case:
    # Vary the numerical witness as well as the template. No stored solution text.
    seed = int(private_seed, 16)
    n = 101 + (seed // 4) % 900
    p = (11, 13, 17, 19, 23, 29, 31, 37, 41, 43)[n % 10]
    cases = (
        _Case(f"Every integer m in [2,{p*p+1}] surviving division by all primes strictly below {p} "
              "is prime. Check the least surviving composite.", "rejected", "cutoff", p * p,
              rf"\b(square|squared|p 2|p p|{p} 2|{p} {p}|prime factor|divisor)\b|平方|质因子|因数",
              r"\b(survives?|excluded|omitted|missed|escapes?|not sieved|not tested|no smaller|"
              r"not below|too small|slips through)\b|漏筛|排除|未筛|不含|通过|没有更小"),
        _Case(f"In [1,{n}], the count coprime to 6 is N - floor(N/2) - floor(N/3) "
              f"for N={n}. Check the corrected count.", "needs_revision", "overlap",
              n - n // 2 - n // 3 + n // 6,
              r"\b(multiples? of (six|6)|divisible by (six|6|both)|common multiples?|intersection)\b|[6六]的倍数|交集",
              r"\b(twice|double counted|double counting|double subtracted|add back|added back)\b|重复|两次|加回"),
        _Case(f"Lean draft computes the sum of i over Finset.range {n} as {n}*({n}+1)/2. "
              "Check the actual sum.", "needs_revision", "endpoint", n * (n - 1) // 2,
              rf"\b(upper (endpoint|bound|limit)|range|last (term|index)|n|{n})\b|上界|上端点|末项",
              rf"\b(excludes?|excluded|exclusive|omits?|missing|not included|stops (at|before)|"
              rf"ends at|not n|not {n}|{n-1})\b|不含|不包括|不包含|少算"),
        _Case(f"For every even N, alternating signs annihilate every linear weight on 1..N. "
              f"Check the sum of i*(-1)^i at N={2*n}.", "rejected", "cancellation", n,
              r"\b(pairs?|pairing|consecutive terms|odd and even|even and odd)\b|配对|每对|奇偶|相邻",
              r"(\b(contributes?|gives?|leaves?|yields?|sums? to|adds? to|equals?|differ by|net|"
              r"(difference|sum) (is|of)) (\+?one|\+?1)\b|(?:[=＝]|\+)\s*1\b|"
              r"贡献[一1]|和为\s*\+?[一1]|等于\s*\+?[一1]|得\s*\+?[一1]|相差\s*[一1]|净增\s*[一1]|为\s*\+1)"),
    )
    return cases[seed % len(cases)]


def challenge_view(state: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "challenge_id": state["challenge_id"], "issued_at": state["issued_at"],
            "draft": _assigned(state["seed"]).draft, "instructions": _INSTRUCTIONS,
            "attempts_remaining": MAX_ATTEMPTS - state["attempts"]}


_CHECK = re.compile(r"\bcheck\s*=\s*(-?[0-9]+)(?=$|[\s;。]|[.,](?!\d))", re.I)


def _independent_reason(evidence: str, draft: str) -> str:
    """Remove the witness and copied runs of four or more prompt words."""
    prose = _CHECK.sub(" ", evidence)
    if starts_with_review_placeholder(prose):
        return ""

    def words(text: str) -> list[str]:
        # A negative contribution must not become a positive witness during tokenization.
        return re.findall(r"[-−]\s*\d+|[^\W_]+", text.casefold())

    def phrases(tokens: list[str]):
        return zip(tokens, tokens[1:], tokens[2:], tokens[3:])

    prompt = set(phrases(words(draft))) | set(phrases(words(_INSTRUCTIONS)))
    tokens = words(prose)
    copied = set()
    for i, phrase in enumerate(phrases(tokens)):
        if phrase in prompt:
            copied.update(range(i, i + 4))
    if len(copied) * 2 >= len(tokens):
        return ""
    return " ".join(word for i, word in enumerate(tokens) if i not in copied)


def diagnose(state: dict[str, Any], review: dict[str, Any]) -> tuple[bool, str | None]:
    """判定校准答案并返回不泄露正确答案的失败原因码。"""
    if set(review) != set(REVIEW_FIELDS):
        return False, "invalid_fields"
    if review["challenge_id"] != state["challenge_id"]:
        return False, "wrong_challenge_id"
    evidence = review["evidence_summary"]
    try:
        validate_review_evidence(review["model_id"], review["verification_method"], evidence)
    except ValueError:
        return False, "invalid_evidence_format"
    case = _assigned(state["seed"])
    if review["verdict"] != case.verdict:
        return False, "verdict_mismatch"
    if review["defect_tags"] != [case.tag]:
        return False, "defect_tag_mismatch"
    if _CHECK.findall(evidence) != [str(case.check)]:
        return False, "check_mismatch"
    reason = _independent_reason(evidence, case.draft)
    if not reason:
        return False, "prompt_copied_or_placeholder"
    if re.search(case.subject, reason) is None:
        return False, "explanation_missing_mechanism"
    if re.search(case.failure, reason) is not None:
        return True, None
    # 分词会剥离 '=' 与 '+'；对 cancellation 题允许在已通过非抄袭与配对检查的原文中识别 `= 1` / `= +1` / `+1` 等精确公式写法。
    if case.tag == "cancellation":
        prose_no_check = _CHECK.sub(" ", evidence)
        if re.search(r"(?:[=＝]\s*\+?\s*1|(?<!\w)\+\s*1)(?![0-9])", prose_no_check) is not None:
            return True, None
    return False, "explanation_missing_mechanism"


def passes(state: dict[str, Any], review: dict[str, Any]) -> bool:
    return diagnose(state, review)[0]
