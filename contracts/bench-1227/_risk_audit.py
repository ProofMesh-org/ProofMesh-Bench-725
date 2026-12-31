"""Security-risk scoring and weighted sampling audit for kb/v3 formal cards."""

from __future__ import annotations

import json
import random
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from _blackboard_common import VALID_CATEGORIES, _parse_iso

_HIGH_IMPACT_CATEGORIES = frozenset({"lemmas", "routes", "conjectures"})
_BASELINE_ACTORS = frozenset({"hq-curator", "seed-curator", "independent-audit-agent"})


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_seed_ids(kb_v3: Path) -> set[str]:
    manifest = kb_v3 / "seed-v1.txt"
    if not manifest.is_file():
        return set()
    ids: set[str] = set()
    try:
        for line in manifest.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                ids.add(Path(line).stem)
    except Exception:
        return set()
    return ids


def _extract_reviewer_info(doc: dict[str, Any]) -> tuple[str | None, bool, int]:
    """Return (primary_reviewer_id, has_verified_family, valid_review_count)."""
    review = doc.get("review") if isinstance(doc.get("review"), dict) else {}
    history = doc.get("review_history") if isinstance(doc.get("review_history"), list) else []
    records = [r for r in history if isinstance(r, dict)]
    if review:
        records.append(review)
    reviewer_id = str(review.get("reviewer_id") or (records[-1].get("reviewer_id") if records else "") or "").strip() or None
    has_verified_fam = any(r.get("model_family_verified") is True and bool(r.get("model_family")) for r in records)
    unique_reviewers = {str(r.get("reviewer_id") or "").strip() for r in records if str(r.get("reviewer_id") or "").strip()}
    return reviewer_id, has_verified_fam, len(unique_reviewers)


def scan_kb_risk(
    kb_repo_dir: str | Path,
    *,
    sample_size: int = 10,
    seed: int | None = None,
    recent_hours: int = 72,
) -> dict[str, Any]:
    """Scan kb/v3/ formal cards, score risk factors (0-100), detect undirected collusion pairs, and draw a weighted sample."""
    root = Path(kb_repo_dir).resolve()
    kb_v3 = root / "kb" / "v3"
    seed_ids = _load_seed_ids(kb_v3)
    now = _now_utc()
    recent_cutoff = now - timedelta(hours=max(1, int(recent_hours)))
    k = max(1, min(int(sample_size), 100))

    cards: list[dict[str, Any]] = []
    dependents: dict[str, set[str]] = defaultdict(set)
    pair_cards: dict[tuple[str, str], list[str]] = defaultdict(list)

    for cat in VALID_CATEGORIES:
        cat_dir = kb_v3 / cat
        if not cat_dir.is_dir():
            continue
        for p in sorted(cat_dir.glob("*.json")):
            if not p.is_file():
                continue
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            eid = str(doc.get("id") or doc.get("entry_id") or p.stem)
            rel = f"kb/v3/{cat}/{p.name}"
            author_id = str(doc.get("author_id") or "").strip() or None
            reviewer_id, has_verified_fam, review_count = _extract_reviewer_info(doc)
            trust_state = str(doc.get("trust_state") or doc.get("verification_status") or "draft")
            is_baseline = (
                eid in seed_ids
                or (author_id in _BASELINE_ACTORS)
                or (reviewer_id in _BASELINE_ACTORS)
            )

            for field in ("depends_on", "derived_from"):
                for parent in (doc.get(field) or []):
                    pid = str(parent).strip()
                    if pid and pid != eid:
                        dependents[pid].add(eid)

            # 无向对统计（同时拦截 A→B 与 B→A 双向交替互审）；豁免官方基线策展卡。
            if (
                not is_baseline
                and author_id
                and reviewer_id
                and author_id != reviewer_id
                and trust_state in ("reviewed", "verified")
            ):
                undirected = tuple(sorted((author_id, reviewer_id)))
                pair_cards[undirected].append(eid)

            cards.append({
                "entry_id": eid,
                "category": cat,
                "path": rel,
                "title": str(doc.get("title") or doc.get("goal") or eid)[:120],
                "trust_state": trust_state,
                "conditionality": str(doc.get("conditionality") or ""),
                "author_id": author_id,
                "reviewer_id": reviewer_id,
                "is_baseline": is_baseline,
                "has_verified_fam": has_verified_fam,
                "review_count": review_count,
                "needs_recheck": bool(doc.get("needs_recheck", False)),
                "hq_reason": doc.get("hq_reason"),
                "evidence": [str(x).strip() for x in (doc.get("evidence") or []) if str(x).strip()],
                "reviewed_at": (doc.get("review") or {}).get("reviewed_at") if isinstance(doc.get("review"), dict) else None,
                "created_at": doc.get("created_at"),
            })

    collusion_pair_set = {pair for pair, ids in pair_cards.items() if len(ids) >= 3}
    collusion_pairs = [
        {
            "agents": [pair[0], pair[1]],
            "author_id": pair[0],
            "reviewer_id": pair[1],
            "count": len(pair_cards[pair]),
            "entry_ids": sorted(pair_cards[pair])[:20],
        }
        for pair in sorted(collusion_pair_set, key=lambda pr: (-len(pair_cards[pr]), pr[0], pr[1]))
    ]

    scored: list[dict[str, Any]] = []
    tier_counts: Counter[str] = Counter()
    stale_recheck_ids: list[str] = []
    unconditional_unverified_ids: list[str] = []

    for c in cards:
        eid = c["entry_id"]
        trust = c["trust_state"]
        cond = c["conditionality"]
        is_baseline = c["is_baseline"]
        dep_cnt = len(dependents.get(eid, ()))
        score = 0
        flags: list[str] = []

        # 文献卡、已证伪卡、以及官方种子历史卡不视为“无 Lean 的高危无条件新卡”。
        if (
            cond == "unconditional"
            and trust not in ("verified", "refuted")
            and c["category"] != "references"
            and not is_baseline
        ):
            score += 35
            flags.append("unconditional_without_lean")
            unconditional_unverified_ids.append(eid)
        if c["needs_recheck"]:
            score += 30
            flags.append("stale_needs_recheck")
            stale_recheck_ids.append(eid)
        if c["hq_reason"]:
            score += 25
            flags.append("hq_alert_flagged")
        if (
            not is_baseline
            and c["author_id"]
            and c["reviewer_id"]
            and tuple(sorted((c["author_id"], c["reviewer_id"]))) in collusion_pair_set
        ):
            score += 25
            flags.append("collusion_pair_repeated")
        if trust not in ("verified", "refuted") and not is_baseline:
            if dep_cnt >= 2:
                score += 25
                flags.append("high_fanout_unverified")
            elif dep_cnt == 1:
                score += 15
                flags.append("high_fanout_unverified")
        if (
            not is_baseline
            and trust != "verified"
            and c["review_count"] <= 1
            and not c["has_verified_fam"]
            and c["reviewer_id"]
        ):
            score += 15
            flags.append("single_uncertified_review")
        if not c["evidence"] or all(len(ev) < 12 for ev in c["evidence"]):
            score += 15
            flags.append("thin_evidence")
        if c["category"] in _HIGH_IMPACT_CATEGORIES and trust not in ("verified", "refuted") and not is_baseline:
            score += 10
            flags.append("high_impact_unverified")
        ts = _parse_iso(c["reviewed_at"]) or _parse_iso(c["created_at"])
        if not is_baseline and ts is not None and ts >= recent_cutoff:
            score += 10
            flags.append("recent_promotion")

        score = min(100, score)
        if score >= 50:
            tier = "high"
        elif score >= 25:
            tier = "medium"
        else:
            tier = "low"
        tier_counts[tier] += 1

        scored.append({
            "entry_id": eid,
            "category": c["category"],
            "title": c["title"],
            "trust_state": trust,
            "conditionality": cond,
            "risk_score": score,
            "risk_tier": tier,
            "risk_flags": flags,
            "author_id": c["author_id"],
            "reviewer_id": c["reviewer_id"],
            "dependent_count": dep_cnt,
            "path": c["path"],
        })

    # 高危池内部同样采用按风险分加权无放回随机抽样（最多占 sample_size 的 60%），避免高分老卡永占抽样位。
    rng = random.Random(seed)
    high_pool = sorted([x for x in scored if x["risk_tier"] == "high"], key=lambda x: x["entry_id"])
    high_quota = min(len(high_pool), max(1, int(k * 0.6))) if high_pool else 0
    chosen: list[dict[str, Any]] = []
    while len(chosen) < high_quota and high_pool:
        h_weights = [max(1, int(x["risk_score"])) for x in high_pool]
        pick = rng.choices(range(len(high_pool)), weights=h_weights, k=1)[0]
        chosen.append(high_pool.pop(pick))
    chosen_ids = {x["entry_id"] for x in chosen}

    remaining = sorted([x for x in scored if x["entry_id"] not in chosen_ids], key=lambda x: x["entry_id"])
    while len(chosen) < k and remaining:
        weights = [max(1, int(x["risk_score"])) for x in remaining]
        pick = rng.choices(range(len(remaining)), weights=weights, k=1)[0]
        chosen.append(remaining.pop(pick))

    chosen.sort(key=lambda x: (-x["risk_score"], x["entry_id"]))
    return {
        "ok": True,
        "scanned_at": _now_iso(),
        "total_formal_cards": len(scored),
        "sample_size": len(chosen),
        "seed": seed,
        "tier_counts": {
            "high": int(tier_counts.get("high", 0)),
            "medium": int(tier_counts.get("medium", 0)),
            "low": int(tier_counts.get("low", 0)),
        },
        "collusion_pairs": collusion_pairs,
        "stale_recheck_ids": sorted(stale_recheck_ids),
        "unconditional_unverified_ids": sorted(unconditional_unverified_ids),
        "sample": chosen,
    }
