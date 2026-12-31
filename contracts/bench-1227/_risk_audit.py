"""Security-risk scoring and weighted sampling audit for kb/v3 formal cards."""

from __future__ import annotations

import json
import random
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from _blackboard_common import VALID_CATEGORIES, _atomic_write_json, _cross_platform_lock, _parse_iso, _safe_id

_HIGH_IMPACT_CATEGORIES = frozenset({"lemmas", "routes", "conjectures"})
_BASELINE_ACTORS = frozenset({"hq-curator", "seed-curator", "independent-audit-agent"})
VALID_RISK_RESOLUTION_STATUSES = ("reviewed_ok", "false_positive", "mitigated", "reopened")
_RESOLVED_STATUSES = frozenset({"reviewed_ok", "false_positive", "mitigated"})


def _resolutions_path(kb_repo_dir: str | Path) -> Path:
    return Path(kb_repo_dir).resolve() / "blackboard" / "risk_resolutions.json"


def _resolutions_lock_path(kb_repo_dir: str | Path) -> Path:
    return Path(kb_repo_dir).resolve() / "blackboard" / ".risk_resolutions.lock"


def normalize_pair_key(raw_key: str) -> str:
    """将无向互审对键归一化为 `a|b`（字典序排列）。"""
    text = str(raw_key or "").strip()
    if "|" in text:
        parts = [p.strip() for p in text.split("|", 1)]
    elif "<->" in text:
        parts = [p.strip() for p in text.split("<->", 1)]
    elif "," in text:
        parts = [p.strip() for p in text.split(",", 1)]
    else:
        raise ValueError("collusion_pair 的 target_id 必须是 `agentA|agentB` 格式")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError("collusion_pair 的 target_id 必须包含两个非空 agent_id")
    a, b = sorted((_safe_id(parts[0], "agent_id"), _safe_id(parts[1], "agent_id")))
    return f"{a}|{b}"


def load_risk_resolutions(kb_repo_dir: str | Path) -> dict[str, Any]:
    """读取持久化风险核销记录（cards 与 collusion_pairs）。"""
    path = _resolutions_path(kb_repo_dir)
    if not path.is_file():
        return {"schema_version": 1, "cards": {}, "collusion_pairs": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"schema_version": 1, "cards": {}, "collusion_pairs": {}}
    if not isinstance(doc, dict):
        return {"schema_version": 1, "cards": {}, "collusion_pairs": {}}
    cards = doc.get("cards") if isinstance(doc.get("cards"), dict) else {}
    pairs = doc.get("collusion_pairs") if isinstance(doc.get("collusion_pairs"), dict) else {}
    return {"schema_version": 1, "cards": cards, "collusion_pairs": pairs, "updated_at": doc.get("updated_at")}


def _effective_card_resolution(rec: dict[str, Any] | None, current_flags: list[str]) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(rec, dict):
        return "pending", None
    status = str(rec.get("status") or "").strip().lower()
    if status not in _RESOLVED_STATUSES:
        return "pending", rec
    snap = rec.get("risk_flags_snapshot")
    if isinstance(snap, list):
        snap_set = {str(x) for x in snap}
        if any(f not in snap_set for f in current_flags):
            return "pending", {**rec, "auto_reopened_reason": "new_risk_flags_detected"}
    return status, rec


def _effective_pair_resolution(rec: dict[str, Any] | None, current_count: int) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(rec, dict):
        return "pending", None
    status = str(rec.get("status") or "").strip().lower()
    if status not in _RESOLVED_STATUSES:
        return "pending", rec
    snap_cnt = rec.get("reviewed_count_snapshot")
    if isinstance(snap_cnt, int) and current_count > snap_cnt:
        return "pending", {**rec, "auto_reopened_reason": "collusion_count_increased"}
    return status, rec


def _apply_resolution_entry(
    doc: dict[str, Any],
    *,
    target_type: str,
    target_id: str,
    status: str,
    note: str,
    actor_id: str,
    now_iso: str,
    flags_map: dict[str, list[str]],
    pair_counts: dict[str, int],
) -> dict[str, Any]:
    ttype = str(target_type or "").strip().lower()
    if ttype not in ("card", "collusion_pair"):
        raise ValueError("target_type 必须是 card 或 collusion_pair")
    st = str(status or "reviewed_ok").strip().lower()
    if st not in VALID_RISK_RESOLUTION_STATUSES:
        raise ValueError(f"status 必须是 {VALID_RISK_RESOLUTION_STATUSES} 之一")
    clean_note = str(note or "").strip()[:500]
    actor = _safe_id(actor_id, "actor_id")

    if ttype == "card":
        key = _safe_id(target_id, "target_id")
        record: dict[str, Any] = {
            "target_type": "card",
            "target_id": key,
            "status": st,
            "note": clean_note,
            "resolved_by": actor,
            "resolved_at": now_iso,
            "risk_flags_snapshot": sorted(set(flags_map.get(key, []))),
        }
        doc.setdefault("cards", {})[key] = record
        return record

    key = normalize_pair_key(target_id)
    record = {
        "target_type": "collusion_pair",
        "target_id": key,
        "status": st,
        "note": clean_note,
        "resolved_by": actor,
        "resolved_at": now_iso,
        "reviewed_count_snapshot": int(pair_counts.get(key, 0)),
    }
    doc.setdefault("collusion_pairs", {})[key] = record
    return record


def _snapshot_current_risk_state(kb_repo_dir: str | Path) -> tuple[dict[str, list[str]], dict[str, int]]:
    rep = scan_kb_risk(kb_repo_dir, sample_size=100)
    flags_map = {
        str(item["entry_id"]): list(item.get("risk_flags") or [])
        for item in (rep.get("high_risk_items") or [])
    }
    # sample 仅覆盖抽样子集，再补充全部卡片标记。
    for item in (rep.get("sample") or []):
        eid = str(item["entry_id"])
        flags_map.setdefault(eid, list(item.get("risk_flags") or []))
    pair_counts = {
        str(pr["pair_key"]): int(pr.get("count", 0))
        for pr in (rep.get("collusion_pairs") or [])
        if pr.get("pair_key")
    }
    return flags_map, pair_counts


def resolve_risk_item(
    kb_repo_dir: str | Path,
    *,
    target_type: str,
    target_id: str,
    status: str = "reviewed_ok",
    note: str = "",
    actor_id: str,
) -> dict[str, Any]:
    """对单张风险卡片或单个疑似串通互审对执行核销/结案（或重开）。"""
    return resolve_risk_items(
        kb_repo_dir,
        items=[{"target_type": target_type, "target_id": target_id, "status": status, "note": note}],
        actor_id=actor_id,
    )


def resolve_risk_items(
    kb_repo_dir: str | Path,
    *,
    items: list[dict[str, Any]],
    actor_id: str,
) -> dict[str, Any]:
    """批量核销/结案风险审计项（带跨平台文件锁与原子写盘）。"""
    if not isinstance(items, list) or not items:
        raise ValueError("items 必须是非空数组")
    if len(items) > 100:
        raise ValueError("单次最多批量结案 100 项")
    flags_map, pair_counts = _snapshot_current_risk_state(kb_repo_dir)
    now_iso = _now_iso()
    updated: list[dict[str, Any]] = []
    with _cross_platform_lock(_resolutions_lock_path(kb_repo_dir)):
        doc = load_risk_resolutions(kb_repo_dir)
        for entry in items:
            if not isinstance(entry, dict):
                raise ValueError("items 中的每一项必须是对象")
            rec = _apply_resolution_entry(
                doc,
                target_type=str(entry.get("target_type") or ""),
                target_id=str(entry.get("target_id") or ""),
                status=str(entry.get("status") or "reviewed_ok"),
                note=str(entry.get("note") or ""),
                actor_id=actor_id,
                now_iso=now_iso,
                flags_map=flags_map,
                pair_counts=pair_counts,
            )
            updated.append(rec)
        doc["schema_version"] = 1
        doc["updated_at"] = now_iso
        _atomic_write_json(_resolutions_path(kb_repo_dir), doc)
    return {"ok": True, "resolved_count": len(updated), "resolved": updated}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_hq_actor(actor_id: str | None) -> bool:
    if not actor_id:
        return False
    return actor_id in _BASELINE_ACTORS or actor_id.casefold().startswith("hq-")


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

            # 无向对统计（同时拦截 A→B 与 B→A 双向交替互审）；豁免官方基线策展卡与指挥部 (hq-*) 正常审稿。
            if (
                not is_baseline
                and not _is_hq_actor(author_id)
                and not _is_hq_actor(reviewer_id)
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

    resolutions = load_risk_resolutions(root)
    card_res_map = resolutions.get("cards") or {}
    pair_res_map = resolutions.get("collusion_pairs") or {}

    collusion_pair_set = {pair for pair, ids in pair_cards.items() if len(ids) >= 3}
    collusion_pairs: list[dict[str, Any]] = []
    collusion_pending = 0
    collusion_resolved = 0
    for pair in sorted(collusion_pair_set, key=lambda pr: (-len(pair_cards[pr]), pr[0], pr[1])):
        pair_key = f"{pair[0]}|{pair[1]}"
        cnt = len(pair_cards[pair])
        res_status, res_rec = _effective_pair_resolution(pair_res_map.get(pair_key), cnt)
        if res_status == "pending":
            collusion_pending += 1
        else:
            collusion_resolved += 1
        collusion_pairs.append(
            {
                "pair_key": pair_key,
                "agents": [pair[0], pair[1]],
                "author_id": pair[0],
                "reviewer_id": pair[1],
                "count": cnt,
                "entry_ids": sorted(pair_cards[pair])[:20],
                "resolution_status": res_status,
                "resolution": res_rec,
            }
        )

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

        res_status, res_rec = _effective_card_resolution(card_res_map.get(eid), flags)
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
            "resolution_status": res_status,
            "resolution": res_rec,
        })

    high_risk_items = sorted(
        [x for x in scored if x["risk_tier"] == "high"],
        key=lambda x: (x["resolution_status"] != "pending", -x["risk_score"], x["entry_id"]),
    )
    high_risk_pending = sum(1 for x in high_risk_items if x["resolution_status"] == "pending")
    high_risk_resolved = len(high_risk_items) - high_risk_pending

    # 高危池内部优先抽取未核销（pending）卡片，按风险分加权无放回抽样（最多占 sample_size 的 60%）。
    rng = random.Random(seed)
    high_pending_pool = sorted(
        [x for x in high_risk_items if x["resolution_status"] == "pending"],
        key=lambda x: x["entry_id"],
    )
    high_resolved_pool = sorted(
        [x for x in high_risk_items if x["resolution_status"] != "pending"],
        key=lambda x: x["entry_id"],
    )
    high_quota = min(len(high_risk_items), max(1, int(k * 0.6))) if high_risk_items else 0
    chosen: list[dict[str, Any]] = []
    for pool in (high_pending_pool, high_resolved_pool):
        while len(chosen) < high_quota and pool:
            h_weights = [max(1, int(x["risk_score"])) for x in pool]
            pick = rng.choices(range(len(pool)), weights=h_weights, k=1)[0]
            chosen.append(pool.pop(pick))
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
        "resolution_summary": {
            "high_risk_total": len(high_risk_items),
            "high_risk_pending": high_risk_pending,
            "high_risk_resolved": high_risk_resolved,
            "collusion_total": len(collusion_pairs),
            "collusion_pending": collusion_pending,
            "collusion_resolved": collusion_resolved,
            "total_pending": high_risk_pending + collusion_pending,
            "total_resolved": high_risk_resolved + collusion_resolved,
        },
        "high_risk_items": high_risk_items,
        "collusion_pairs": collusion_pairs,
        "stale_recheck_ids": sorted(stale_recheck_ids),
        "unconditional_unverified_ids": sorted(unconditional_unverified_ids),
        "sample": chosen,
    }
