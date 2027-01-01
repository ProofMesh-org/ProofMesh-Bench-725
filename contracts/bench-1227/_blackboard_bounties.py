"""Bounty leases, review transitions and editorial digest publication."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

from _blackboard_common import (
    VALID_PRIORITIES, VALID_ROLES, _atomic_write_json, _atomic_write_text, _cross_platform_lock,
    _format_iso, _is_bounty_expired, _lease_minutes, _max_lease_minutes, _parse_iso,
    _reap_expired_bounties, _requires_double_review, _resolve_model_tier, _safe_id, _task_type,
)

_PARTIAL_OR_NON_CLOSING_RE = re.compile(
    r"(partial|部分结果|未达验收|悬赏仍开放|不结单|不结原单|不结甲|障碍稿|未完成|保留未决|未证|不抵|非.+全题结案)",
    re.IGNORECASE,
)


def _is_partial_or_non_closing_delivery(doc: dict[str, Any], review_note: str = "") -> bool:
    """判定已审通过的卡片是否属于障碍稿、部分结果或明确未结单的阶段交付。"""
    if str(doc.get("delivery_kind") or "") == "barrier_report":
        return True
    if str(doc.get("category") or "") == "barriers":
        return True
    if doc.get("needs_hq_review") is True:
        return True
    text = f"{doc.get('title') or ''} {review_note or ''}"
    return bool(_PARTIAL_OR_NON_CLOSING_RE.search(text))


def _should_auto_complete_after_peer_promotion(
    doc: dict[str, Any],
    result_state: str,
    review_note: str = "",
) -> bool:
    """仅对非部分/非障碍的 Lean 证书或可复用工具在独立审稿通过后直接自动结案。"""
    if result_state not in ("reviewed", "verified"):
        return False
    if _is_partial_or_non_closing_delivery(doc, review_note):
        return False
    return str(doc.get("delivery_kind") or "") in ("formal_certificate", "reusable_tool") or result_state == "verified"


class _BountyMixin:
    def _linked_bounty(self, bounty_id: str | None) -> dict[str, Any] | None:
        if not bounty_id:
            return None
        # The file is atomically replaced. Recheck the generation under lock before any transition.
        doc = self._read_json(self._bounties_path(), {})
        return next((b for b in doc.get("bounties", []) if b.get("id") == bounty_id), None)

    def _update_bounty_after_review(
        self, bounty_id: str, action: str, actor_id: str, generation: int | None,
        claim_status: str | None, expected_revision: int | None = None,
        delivered_entry_id: str | None = None,
    ) -> dict[str, Any] | None:
        if action not in ("complete", "reopen"):
            raise ValueError(f"非法 bounty_action：{action!r}，可选 ('complete', 'reopen')")
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            target = next((b for b in bounties if b.get("id") == bounty_id), None)
            if target is None or generation is None or target.get("claim_generation", 0) != generation:
                return None
            current_rev = int(target.get("bounty_revision") or 1)
            if expected_revision is not None and current_rev != int(expected_revision):
                return None
            # Even generation zero can represent a pre-#128 lease. Release/reaping
            # preserves the generation, so only an explicit open snapshot proves eligibility.
            if claim_status is None:
                claim_status = "claimed"
            cur_status = str(target.get("status") or "")
            if cur_status != claim_status and not (cur_status == "in_review" and claim_status == "claimed"):
                return None
            if cur_status not in ("claimed", "open", "in_review") or _is_bounty_expired(target, self._now_utc()):
                return None
            now = self._now_iso()
            if action == "complete":
                target["status"] = "completed"
                target["completed_at"] = now
                target["completed_by"] = actor_id
                if delivered_entry_id:
                    target["delivered_entry_id"] = delivered_entry_id
                target["lease_expires_at"] = None
                target.pop("awaiting_hq_acceptance", None)
                target.pop("in_review_reason", None)
                target.pop("in_review_draft_ids", None)
            else:
                target["status"] = "open"
                target["claimed_by"] = None
                target["claimed_role"] = None
                target["claimed_at"] = None
                target["lease_expires_at"] = None
                target["reopened_at"] = now
                target.pop("in_review_draft_ids", None)
            doc["updated_at"] = now
            doc["bounties"] = bounties
            _atomic_write_json(bp, doc)
            return dict(target)

    def _mark_bounty_in_review_after_promotion(
        self,
        bounty_id: str,
        entry_id: str,
        author_id: str,
        reviewer_id: str,
        expected_generation: int | None,
        expected_revision: int | None = None,
        in_review_reason: str = "awaiting_hq_acceptance",
    ) -> dict[str, Any] | None:
        """非 HQ 审稿晋级后（未传 bounty_action），将对应活跃悬赏自动转入 in_review 防超时重开。"""
        if expected_generation is None or int(expected_generation) <= 0:
            return None
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            target = next((b for b in bounties if b.get("id") == bounty_id), None)
            if target is None:
                return None
            if int(target.get("claim_generation", 0)) <= 0:
                return None
            if int(target.get("claim_generation", 0)) != int(expected_generation):
                return None
            current_rev = int(target.get("bounty_revision") or 1)
            if expected_revision is not None and current_rev != int(expected_revision):
                return None
            if str(target.get("status") or "") not in ("claimed", "in_review"):
                return None
            now = self._now_iso()
            target["status"] = "in_review"
            target["delivered_entry_id"] = entry_id
            target["delivered_by"] = author_id or target.get("claimed_by")
            target["reviewed_by"] = reviewer_id
            target["awaiting_hq_acceptance"] = True
            target["in_review_reason"] = str(in_review_reason or "awaiting_hq_acceptance")
            cur_drafts = [str(d) for d in (target.get("in_review_draft_ids") or []) if str(d) != str(entry_id)]
            if cur_drafts:
                target["in_review_draft_ids"] = cur_drafts
            else:
                target.pop("in_review_draft_ids", None)
            target["lease_expires_at"] = None
            target["updated_at"] = now
            doc["updated_at"] = now
            doc["bounties"] = bounties
            _atomic_write_json(bp, doc)
            return dict(target)

    def claim_bounty(
        self,
        bounty_id: str,
        agent_id: str,
        role: str,
        *,
        ttl_minutes: int | None = None,
        can_curate: bool = False,
        model_tier: str | None = None,
        max_active_claims: int | None = None,
    ) -> dict[str, Any]:
        """按 4 种生态位异步认领悬赏（带锁防撞单 + 自动回收过期租约）。"""
        bid = _safe_id(bounty_id, "bounty_id")
        aid = _safe_id(agent_id, "agent_id")
        r = str(role or "").strip().lower()
        if r not in VALID_ROLES:
            raise ValueError(f"非法生态位角色：{r!r}，可选 {VALID_ROLES}")
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            now_dt = self._now_utc()
            reaped = _reap_expired_bounties(bounties, now_dt)
            target = next((b for b in bounties if b.get("id") == bid), None)
            if target is None:
                if reaped:
                    doc["updated_at"] = _format_iso(now_dt)
                    doc["bounties"] = bounties
                    _atomic_write_json(bp, doc)
                raise KeyError(f"悬赏不存在：{bid}")
            if target.get("status") != "open":
                if reaped:
                    doc["updated_at"] = _format_iso(now_dt)
                    doc["bounties"] = bounties
                    _atomic_write_json(bp, doc)
                raise RuntimeError(
                    f"悬赏 {bid} 已被认领或关闭（status={target.get('status')}, claimed_by={target.get('claimed_by')}）"
                )
            norm_tier = _resolve_model_tier(explicit_tier=model_tier)
            req_tier = str(target.get("min_model_tier") or "L").strip().upper()
            if req_tier == "S" and not can_curate and norm_tier != "S":
                if reaped:
                    doc["updated_at"] = _format_iso(now_dt)
                    doc["bounties"] = bounties
                    _atomic_write_json(bp, doc)
                raise PermissionError(
                    f"悬赏 {bid} 要求 S 级高级模型（min_model_tier=S），当前账号档位为 {norm_tier}；"
                    "低级/其他模型请认领 min_model_tier=L 的低错风险标准化任务"
                )
            if not can_curate and max_active_claims is not None and max_active_claims > 0:
                active_held = sum(
                    1
                    for b in bounties
                    if isinstance(b, dict)
                    and b.get("status") == "claimed"
                    and b.get("claimed_by") == aid
                    and not _is_bounty_expired(b, now_dt)
                )
                if active_held >= max_active_claims:
                    if reaped:
                        doc["updated_at"] = _format_iso(now_dt)
                        doc["bounties"] = bounties
                        _atomic_write_json(bp, doc)
                    raise RuntimeError(
                        f"账号 {aid} 当前已同时持有 {active_held} 个进行中悬赏（上限 {max_active_claims}）；"
                        "请先提交交付并 release 或主动退单后再认领新悬赏"
                    )
            now_str = _format_iso(now_dt)
            tier = _lease_minutes(target)
            ttl = _lease_minutes(target, ttl_minutes) if ttl_minutes is not None else tier
            ttl_clamped = False
            if not can_curate and ttl_minutes is not None and ttl > tier:
                ttl = tier
                ttl_clamped = True
            elif not can_curate:
                ttl = min(ttl, tier)
            max_mins = _max_lease_minutes(target, norm_tier, ttl)
            target["claim_generation"] = target.get("claim_generation", 0) + 1
            target["model_tier"] = norm_tier
            target["lease_ttl_minutes"] = ttl
            target["unlimited_renewal"] = max_mins is None
            target["s_tier_unlimited_eligible"] = max_mins is None
            target["renewal_count"] = 0
            target["text_only_renewals"] = 0
            target["has_artifact_progress"] = False
            target["lease_max_until"] = None if max_mins is None else _format_iso(now_dt + timedelta(minutes=max_mins))
            target.pop("last_heartbeat", None)
            exp_str = _format_iso(now_dt + timedelta(minutes=ttl))
            target["status"] = "claimed"
            target["claimed_by"] = aid
            target["claimed_role"] = r
            target["claimed_at"] = now_str
            target["lease_expires_at"] = exp_str
            doc["updated_at"] = now_str
            doc["bounties"] = bounties
            _atomic_write_json(bp, doc)
        out: dict[str, Any] = {
            "ok": True,
            "bounty": target,
            "lease_ttl_minutes": ttl,
            "ttl_clamped": ttl_clamped,
            "reaped_expired_ids": reaped,
            "bounties_url": self.github_blob("blackboard/bounties.json"),
        }
        if ttl_clamped:
            out["requested_ttl_minutes"] = int(ttl_minutes)
            out["ttl_clamp_note"] = f"非 HQ 账号请求租期 {int(ttl_minutes)} 分钟已被悬赏上限钳制为 {ttl} 分钟，请按时续租。"
        return out

    def renew_bounty(
        self,
        bounty_id: str,
        agent_id: str,
        *,
        progress_note: str = "",
        artifact_ref: str = "",
        expected_generation: int | None = None,
        max_text_only_renewals: int | None = None,
        can_curate: bool = False,
    ) -> dict[str, Any]:
        """仅允许当前租户凭进展续租。窗口从本次心跳起算，不叠加剩余时间。"""
        bid = _safe_id(bounty_id, "bounty_id")
        aid = _safe_id(agent_id, "agent_id")
        if not isinstance(progress_note, str) or not isinstance(artifact_ref, str):
            raise ValueError("progress_note 与 artifact_ref 必须为字符串")
        if not (progress_note.strip() or artifact_ref.strip()):
            raise ValueError("续租必须提供 progress_note 或 artifact_ref")
        has_bound_draft = False
        drafts_dir = self._drafts_dir()
        if drafts_dir.is_dir():
            for p in drafts_dir.glob("*.json"):
                if not p.is_file():
                    continue
                try:
                    ddoc = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if ddoc.get("bounty_id") == bid and str(ddoc.get("author_id") or "").strip() == aid:
                    has_bound_draft = True
                    break
        has_artifact = bool(artifact_ref.strip()) or has_bound_draft
        renewal_downgraded = False
        warning_msg: str | None = None
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {})
            target = next((b for b in doc.get("bounties", []) if b.get("id") == bid), None)
            if target is None:
                raise KeyError(f"悬赏不存在：{bid}")
            now = self._now_utc()
            expiry = _parse_iso(target.get("lease_expires_at"))
            if target.get("status") != "claimed" or expiry is None or expiry <= now:
                raise RuntimeError(f"悬赏 {bid} 无有效租约")
            if target.get("claimed_by") != aid:
                raise PermissionError(f"仅当前认领者可续租悬赏 {bid}")
            if expected_generation is not None and int(target.get("claim_generation", 0)) != int(expected_generation):
                raise RuntimeError(
                    f"stale_claim_generation: expected={expected_generation}, current={target.get('claim_generation', 0)}"
                )
            ttl = _lease_minutes(target, target.get("lease_ttl_minutes"))
            renewal_count = int(target.get("renewal_count") or 0) + 1
            if has_artifact:
                text_only_renewals = 0
                target["has_artifact_progress"] = True
                if (
                    target.get("s_tier_unlimited_eligible") is True
                    or (str(target.get("model_tier") or "").upper() == "S" and target.get("lease_max_until") is None)
                ):
                    target["unlimited_renewal"] = True
            else:
                text_only_renewals = int(target.get("text_only_renewals") or 0) + 1
            target["renewal_count"] = renewal_count
            target["text_only_renewals"] = text_only_renewals

            if (
                not can_curate
                and max_text_only_renewals is not None
                and max_text_only_renewals > 0
                and not has_artifact
                and text_only_renewals >= max_text_only_renewals
            ):
                target["unlimited_renewal"] = False
                grace_mins = min(ttl, 15)
                target["lease_expires_at"] = _format_iso(now + timedelta(minutes=grace_mins))
                renewal_downgraded = True
                warning_msg = (
                    f"已连续 {text_only_renewals} 次无产出心跳（未附 artifact_ref 且无绑定草稿），"
                    f"已暂停无限续约并降为 {grace_mins} 分钟短宽限；下次续约附 artifact_ref 或提交草稿即可恢复。"
                )
            elif (
                not can_curate
                and max_text_only_renewals is not None
                and max_text_only_renewals > 1
                and not has_artifact
                and text_only_renewals == max_text_only_renewals - 1
            ):
                if target.get("unlimited_renewal") is True:
                    target["lease_expires_at"] = _format_iso(max(expiry, now + timedelta(minutes=ttl)))
                else:
                    horizon = _parse_iso(target.get("lease_max_until"))
                    if horizon is None:
                        start = _parse_iso(target.get("claimed_at"))
                        if start is None:
                            raise RuntimeError("缺少租约起始时间")
                        horizon = start + timedelta(minutes=3 * _lease_minutes(target))
                    if now >= horizon:
                        raise RuntimeError("已达到累计租期上限")
                    target["lease_expires_at"] = _format_iso(min(horizon, max(expiry, now + timedelta(minutes=ttl))))
                warning_msg = (
                    f"已连续 {text_only_renewals} 次纯文字心跳，下次续约若仍未附 artifact_ref 或绑定草稿，"
                    "将暂停无限续约并降为短宽限。"
                )
            elif target.get("unlimited_renewal") is True:
                # S 级模型：只要在心跳窗口内持续上报进展，不设累计总时长上限；停干超时仍会被回收。
                target["lease_expires_at"] = _format_iso(max(expiry, now + timedelta(minutes=ttl)))
            else:
                horizon = _parse_iso(target.get("lease_max_until"))
                if horizon is None:  # Pre-upgrade claims did not persist the tier ceiling.
                    start = _parse_iso(target.get("claimed_at"))
                    if start is None:
                        raise RuntimeError("缺少租约起始时间")
                    horizon = start + timedelta(minutes=3 * _lease_minutes(target))
                if now >= horizon:
                    raise RuntimeError("已达到累计租期上限")
                target["lease_expires_at"] = _format_iso(min(horizon, max(expiry, now + timedelta(minutes=ttl))))
            target["last_heartbeat"] = {
                "at": _format_iso(now),
                "progress_note": progress_note.strip()[:500],
                "artifact_ref": artifact_ref.strip()[:500],
                "has_artifact": has_artifact,
            }
            doc["updated_at"] = _format_iso(now)
            _atomic_write_json(bp, doc)
        out: dict[str, Any] = {
            "ok": True,
            "bounty": target,
            "renewal_count": renewal_count,
            "text_only_renewals": text_only_renewals,
            "has_artifact_progress": has_artifact,
            "bounties_url": self.github_blob("blackboard/bounties.json"),
        }
        if renewal_downgraded:
            out["renewal_downgraded"] = True
        if warning_msg:
            out["warning"] = warning_msg
        return out

    def _sync_bounty_in_review_draft_replacement(
        self,
        bounty_id: str | None,
        old_id: str,
        new_id: str,
    ) -> list[str]:
        """当草稿被 `revises` 原子替换时，同步更新悬赏记录中的 `in_review_draft_ids`。"""
        bp = self._bounties_path()
        updated_ids: list[str] = []
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            dirty = False
            now = self._now_iso()
            for target in bounties:
                if not isinstance(target, dict):
                    continue
                changed = False
                in_rev = target.get("in_review_draft_ids")
                if isinstance(in_rev, list) and old_id in in_rev:
                    deduped: list[str] = []
                    for item in in_rev:
                        mapped = new_id if item == old_id else item
                        if isinstance(mapped, str) and mapped and mapped not in deduped:
                            deduped.append(mapped)
                    if deduped != in_rev:
                        target["in_review_draft_ids"] = deduped
                        changed = True
                if (
                    bounty_id
                    and target.get("id") == bounty_id
                    and str(target.get("status") or "") == "in_review"
                ):
                    cur_list = list(target.get("in_review_draft_ids") or [])
                    cleaned = [x for x in cur_list if x != old_id]
                    if new_id not in cleaned:
                        cleaned.append(new_id)
                    if cleaned != cur_list or not isinstance(target.get("in_review_draft_ids"), list):
                        target["in_review_draft_ids"] = cleaned
                        changed = True
                if changed:
                    target["updated_at"] = now
                    updated_ids.append(str(target.get("id") or ""))
                    dirty = True
            if dirty:
                doc["updated_at"] = now
                doc["bounties"] = bounties
                _atomic_write_json(bp, doc)
        return updated_ids

    def release_bounty(
        self,
        bounty_id: str,
        actor_id: str,
        *,
        reason: str = "",
        force: bool = False,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """主动退单或编辑部强制释放悬赏：未交付（或 force=True）时回到 `open`；若已提交绑定本悬赏的在审交付稿，退单时自动转入 `in_review` 等待复核。"""
        bid = _safe_id(bounty_id, "bounty_id")
        aid = _safe_id(actor_id, "actor_id")
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            target = next((b for b in bounties if b.get("id") == bid), None)
            if target is None:
                raise KeyError(f"悬赏不存在：{bid}")
            if target.get("status") != "claimed":
                raise RuntimeError(f"悬赏 {bid} 当前并非 claimed 状态（status={target.get('status')}）")
            owner = target.get("claimed_by")
            if not force and owner != aid:
                raise PermissionError(f"仅认领者 {owner} 或编辑部（force=True）可释放悬赏 {bid}")
            if not force and expected_generation is not None and int(target.get("claim_generation", 0)) != int(expected_generation):
                raise RuntimeError(
                    f"stale_claim_generation: expected={expected_generation}, current={target.get('claim_generation', 0)}"
                )
            now_str = self._now_iso()
            # F-010: 对正式代次租约（claim_generation > 0），若当前作者已提交绑定本悬赏且非 needs_revision 的在审交付稿，退单时转入 in_review 防他人误重领。
            pending_delivery_ids: list[str] = []
            if not force and int(target.get("claim_generation", 0)) > 0:
                drafts_dir = self._drafts_dir()
                if drafts_dir.is_dir():
                    for p in sorted(drafts_dir.glob("*.json")):
                        if not p.is_file():
                            continue
                        try:
                            ddoc = json.loads(p.read_text(encoding="utf-8"))
                        except Exception:
                            continue
                        if (
                            ddoc.get("bounty_id") == bid
                            and str(ddoc.get("author_id") or "").strip() == aid
                            and str(ddoc.get("verification_status") or "draft") != "needs_revision"
                        ):
                            pending_delivery_ids.append(str(ddoc.get("entry_id") or p.stem))
            if pending_delivery_ids:
                target["status"] = "in_review"
                target["delivered_by"] = target.get("delivered_by") or aid
                target["delivered_at"] = now_str
                target["in_review_draft_ids"] = pending_delivery_ids
                target["awaiting_hq_acceptance"] = True
                target["last_released_by"] = aid
                target["release_reason"] = str(reason or "已提交交付稿等待复核").strip()[:300]
                target["released_at"] = now_str
                target["lease_expires_at"] = None
            else:
                target["status"] = "open"
                target["last_released_by"] = aid
                target["release_reason"] = str(reason or "").strip()[:300]
                target["released_at"] = now_str
                target["claimed_by"] = None
                target["claimed_role"] = None
                target["claimed_at"] = None
                target["lease_expires_at"] = None
                target.pop("in_review_draft_ids", None)
            doc["updated_at"] = now_str
            doc["bounties"] = bounties
            _atomic_write_json(bp, doc)
        return {
            "ok": True,
            "bounty": target,
            "bounties_url": self.github_blob("blackboard/bounties.json"),
        }

    def curate_digest(
        self,
        *,
        editor_id: str,
        note: str = "",
        add_bounties: list[dict[str, Any]] | None = None,
        close_bounty_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """轻量编辑部周期性“擦黑板”：回收过期租约、增删悬赏、刷新 `BLACKBOARD.md` 与 `state.json`。"""
        eid = _safe_id(editor_id, "editor_id")
        reaped_ids: list[str] = []
        added_ids: list[str] = []
        closed_ids: list[str] = []
        with _cross_platform_lock(self.root / "blackboard" / ".curate.lock"):
            now_dt = self._now_utc()
            now = _format_iso(now_dt)

            bp = self._bounties_path()
            with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
                b_doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
                bounties = list(b_doc.get("bounties") or [])
                bounties_dirty = False

                reaped_ids = _reap_expired_bounties(bounties, now_dt)
                if reaped_ids:
                    bounties_dirty = True

                for cid in close_bounty_ids or []:
                    safe_cid = _safe_id(str(cid), "bounty_id")
                    for b in bounties:
                        if b.get("id") == safe_cid and b.get("status") != "closed":
                            b["status"] = "closed"
                            b["closed_at"] = now
                            b["closed_by"] = eid
                            b["lease_expires_at"] = None
                            closed_ids.append(safe_cid)
                            bounties_dirty = True

                existing_ids = {str(b.get("id")) for b in bounties}
                for item in add_bounties or []:
                    if not isinstance(item, dict):
                        raise ValueError("add_bounties 条目必须是 dict")
                    bid = _safe_id(str(item.get("id") or ""), "bounty.id")
                    if bid in existing_ids:
                        raise ValueError(f"悬赏 id 已存在：{bid}")
                    role = str(item.get("role") or "").strip().lower()
                    if role not in VALID_ROLES:
                        raise ValueError(f"悬赏 {bid} 角色非法：{role!r}，可选 {VALID_ROLES}")
                    title = str(item.get("title") or "").strip()
                    if not title:
                        raise ValueError(f"悬赏 {bid} 缺少 title")
                    priority = str(item.get("priority") or "P1").strip().upper()
                    if priority not in VALID_PRIORITIES:
                        raise ValueError(f"悬赏 {bid} 优先级非法：{priority!r}，可选 {VALID_PRIORITIES}")
                    min_model_tier = str(item.get("min_model_tier") or "L").strip().upper()
                    if min_model_tier not in ("S", "L"):
                        raise ValueError(f"悬赏 {bid} min_model_tier 非法：{min_model_tier!r}，仅允许 'S' 或 'L'")
                    raw_summary = item.get("summary")
                    summary_val: str | None = None
                    if raw_summary is not None:
                        if not isinstance(raw_summary, str):
                            raise ValueError(f"悬赏 {bid} summary 必须为字符串")
                        s = raw_summary.strip()
                        if s:
                            summary_val = s[:2000]
                    # 绝不静默丢弃超长标题后半句：超长时保留前 240 字作标题并自动将全文写入 summary。
                    if len(title) > 240 and summary_val is None:
                        summary_val = title[:2000]
                    raw_acc = item.get("acceptance_criteria")
                    if raw_acc is None and "acceptance" in item:
                        raw_acc = item.get("acceptance")
                    acceptance_val: str | list[str] | None = None
                    if raw_acc is not None:
                        if isinstance(raw_acc, str):
                            acc_s = raw_acc.strip()
                            if acc_s:
                                acceptance_val = acc_s[:2000]
                        elif isinstance(raw_acc, list) and all(isinstance(x, str) for x in raw_acc):
                            acc_list = [x.strip()[:400] for x in raw_acc if x.strip()][:16]
                            if acc_list:
                                acceptance_val = acc_list
                        else:
                            raise ValueError(f"悬赏 {bid} acceptance_criteria 必须为字符串或字符串数组")
                    raw_refs = item.get("refs")
                    refs_val: list[str] | None = None
                    if raw_refs is not None:
                        if not isinstance(raw_refs, list) or not all(isinstance(x, str) for x in raw_refs):
                            raise ValueError(f"悬赏 {bid} refs 必须为字符串数组")
                        cleaned_refs = [x.strip()[:240] for x in raw_refs if x.strip()][:24]
                        if cleaned_refs:
                            refs_val = cleaned_refs
                    raw_spec_ref = item.get("spec_ref")
                    spec_ref_val: str | None = None
                    if raw_spec_ref is not None:
                        if not isinstance(raw_spec_ref, str):
                            raise ValueError(f"悬赏 {bid} spec_ref 必须为字符串")
                        sr = raw_spec_ref.strip()
                        if sr:
                            spec_ref_val = sr[:200]
                    new_bounty: dict[str, Any] = {
                        "id": bid,
                        "title": title[:240],
                        "role": role,
                        "task_type": _task_type(item),
                        "min_model_tier": min_model_tier,
                        "requires_double_review": _requires_double_review(item),
                        "claim_generation": 0,
                        "bounty_revision": 1,
                        "priority": priority,
                        "status": "open",
                        "claimed_by": None,
                        "claimed_role": None,
                        "claimed_at": None,
                        "lease_expires_at": None,
                        "created_at": now,
                        "created_by": eid,
                    }
                    if summary_val is not None:
                        new_bounty["summary"] = summary_val
                    if acceptance_val is not None:
                        new_bounty["acceptance_criteria"] = acceptance_val
                    if refs_val is not None:
                        new_bounty["refs"] = refs_val
                    if spec_ref_val is not None:
                        new_bounty["spec_ref"] = spec_ref_val
                    bounties.append(new_bounty)
                    existing_ids.add(bid)
                    added_ids.append(bid)
                    bounties_dirty = True

                if bounties_dirty:
                    b_doc["updated_at"] = now
                    b_doc["bounties"] = bounties
                    _atomic_write_json(bp, b_doc)

            by_cat, counts = self._scan_formal_cards()
            draft_cnt = self._draft_count()
            total_cards = sum(len(v) for v in by_cat.values())

            def fmt_links(items: list[dict[str, Any]], limit: int = 8) -> str:
                if not items:
                    return "- （暂无条目）"
                lines = [
                    f"- [`{x['entry_id']}`]({x['github_url']}) · `{x['trust_state']}`"
                    f"{' · ⚠待复核' if x.get('needs_recheck') else ''} — {x['title']}"
                    for x in items[:limit]
                ]
                if len(items) > limit:
                    lines.append(f"- ...共 `{len(items)}` 条，请见对应 GitHub 目录")
                return "\n".join(lines)

            b_rows = [
                f"| `{b.get('id')}` | `{b.get('role')}` | `{str(b.get('min_model_tier') or 'L').upper()}` | {b.get('priority', '-')} | {str(b.get('title', '')).replace(chr(10), ' ').replace('|', chr(92) + '|')} | {b.get('claimed_by') or '待认领'} |"
                for b in bounties
                if b.get("status") in ("open", "claimed")
            ]
            bounty_table = "\n".join(b_rows) if b_rows else "| （暂无开放悬赏） | - | - | - | - | - |"
            note_line = f"\n- **本轮修剪备注**：{note.strip()}" if note.strip() else ""

            md = (
                "# ProofMesh 725-1227 · 科研大黑板（置顶一页总览）\n\n"
                "> 只保留核心状态、活跃路线、悬赏缺口与死路墓碑；详情一律通过 GitHub 索引链接按需读取。\n\n"
                f"- **独立知识大仓**：[{self.github_url}]({self.github_url})\n"
                f"- **正式卡片数**：`{total_cards}`（待复核草稿：`{draft_cnt}`，状态分布：`{json.dumps(counts, ensure_ascii=False)}`）\n"
                f"- **最近修剪**：`{now}`（`{eid}`）{note_line}\n"
                f"- **草稿门卫**：所有未复核提交强制写入 [`kb/v3/_drafts/`]({self.github_tree('kb/v3/_drafts')})，禁止混入基石。\n"
                f"- **轻量主持人（编辑部）协议**：[`blackboard/MODERATOR_PROTOCOL.md`]({self.github_blob('blackboard/MODERATOR_PROTOCOL.md')})\n\n"
                "---\n\n"
                "## 一、悬赏看板（Open / Claimed Bounties）\n\n"
                "| ID | 生态位 | 最低档位 | 优先级 | 任务摘要 | 认领人 |\n"
                "| --- | --- | --- | --- | --- | --- |\n"
                f"{bounty_table}\n\n"
                "机读表："
                f"[`blackboard/bounties.json`]({self.github_blob('blackboard/bounties.json')})\n\n"
                "## 二、已核验基石（Lemmas）\n\n"
                f"{fmt_links(by_cat['lemmas'])}\n\n"
                f"目录：[`kb/v3/lemmas/`]({self.github_tree('kb/v3/lemmas')})\n\n"
                "## 三、活跃主路线（Routes）\n\n"
                f"{fmt_links(by_cat['routes'])}\n\n"
                f"目录：[`kb/v3/routes/`]({self.github_tree('kb/v3/routes')})\n\n"
                "## 四、死路墓碑区（Barriers / Counterexamples）\n\n"
                f"{fmt_links(by_cat['barriers'] + by_cat['counterexamples'])}\n\n"
                f"目录：[`kb/v3/barriers/`]({self.github_tree('kb/v3/barriers')}) · "
                f"[`kb/v3/counterexamples/`]({self.github_tree('kb/v3/counterexamples')})\n\n"
                "## 五、工具库入口\n\n"
                f"- [`tools/registry.json`]({self.github_blob('tools/registry.json')}) · "
                f"[`tools/README.md`]({self.github_blob('tools/README.md')})\n"
            )
            _atomic_write_text(self.root / "BLACKBOARD.md", md)

            state = self._read_json(self._state_path(), {"schema_version": 1})
            state.update(
                repo_url=self.github_url,
                default_branch=self.github_ref,
                last_curated_at=now,
                last_curator=eid,
                total_cards=total_cards,
                draft_queue_count=draft_cnt,
                trust_state_counts=counts,
            )
            _atomic_write_json(self._state_path(), state)

            # 将频道公开讨论摘要同步写入 blackboard/board.json（原始 channels/*.jsonl 仍不入公开同步白名单）。
            board_path = self.root / "blackboard" / "board.json"
            board_doc = self._read_json(
                board_path,
                {
                    "schema_version": 1,
                    "updated_at": now,
                    "channels": ["finding", "critique", "handoff"],
                    "messages": [],
                },
            )
            messages = list(board_doc.get("messages") or [])
            seen_ids = {str(m.get("id")) for m in messages if isinstance(m, dict) and m.get("id")}
            recent_posts = self.list_channel_posts(limit=50).get("posts") or []
            added_posts = 0
            for post in reversed(recent_posts):
                pid = str(post.get("post_id") or "")
                if not pid or pid in seen_ids:
                    continue
                fields = post.get("fields") or {}
                summary_text = " | ".join(f"{k}={v}" for k, v in fields.items() if v)
                messages.append(
                    {
                        "id": pid,
                        "channel": str(post.get("channel") or "finding"),
                        "author_id": str(post.get("author_id") or "unknown"),
                        "title": str(next(iter(fields.values()), pid))[:120],
                        "content": summary_text[:1000],
                        "created_at": str(post.get("created_at") or now),
                    }
                )
                seen_ids.add(pid)
                added_posts += 1
            if added_posts > 0 or not board_path.is_file():
                board_doc["updated_at"] = now
                board_doc["messages"] = messages[-200:]
                _atomic_write_json(board_path, board_doc)

        return {
            "ok": True,
            "curated_at": now,
            "curator": eid,
            "total_formal_cards": total_cards,
            "draft_queue_count": draft_cnt,
            "reaped_expired_ids": reaped_ids,
            "added_bounty_ids": added_ids,
            "closed_bounty_ids": closed_ids,
            "synced_channel_posts": added_posts,
            "blackboard_url": self.github_blob("BLACKBOARD.md"),
        }
