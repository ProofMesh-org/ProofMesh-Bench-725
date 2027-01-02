"""ProofMesh and blackboard handlers. Unhandled names fall through to the server."""

from __future__ import annotations

import json
import os
import time
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

import client as pm_bridge
from _risk_audit import resolve_risk_item, resolve_risk_items, scan_kb_risk
from handoff import handoff_from_dict, review_pm_handoff

if TYPE_CHECKING:
    from mcp_server import Research1227App


def _mcp_tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": is_error,
    }


def _call_pm_tool(
    app: Research1227App,
    name: str,
    args: dict[str, Any],
    t0: float,
    meta: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if name == "pm1227_pm_list_work":
        res = app._require_pm().list_work(
            str(args["project_id"]),
            claimable=bool(args.get("claimable", False)),
            limit=int(args.get("limit", 20)),
            after=args.get("after"),
        )
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            meta=meta,
        )
        return _mcp_tool_result(res)

    if name == "pm1227_pm_get_work":
        res = app._require_pm().get_work(
            str(args["project_id"]),
            str(args["work_id"]),
        )
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            meta=meta,
        )
        return _mcp_tool_result(res)

    if name == "pm1227_pm_get_delivery":
        res = app._require_pm().get_delivery(
            str(args["project_id"]),
            str(args["delivery_id"]),
        )
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            meta=meta,
        )
        return _mcp_tool_result(res)

    if name == "pm1227_pm_create_work":
        res = app._require_pm().create_work(
            project_id=str(args["project_id"]),
            work_id=str(args["work_id"]),
            bench_id=str(args["bench_id"]),
            manifest_version=str(args["manifest_version"]),
            kind=str(args["kind"]),
            title=str(args["title"]),
            spec=dict(args["spec"]),
            source=args.get("source"),
            sources=args.get("sources"),
        )
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            meta=meta,
        )
        return _mcp_tool_result(res)

    if name == "pm1227_pm_claim":
        res = app._require_pm().claim_work(
            str(args["project_id"]),
            str(args["work_id"]),
            work_version=int(args["work_version"]),
            expected_epoch=int(args["expected_epoch"]),
        )
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            meta=meta,
        )
        return _mcp_tool_result(res)

    if name == "pm1227_pm_submit_handoff":
        pm = app._require_pm()
        entry_id = str(args["entry_id"])
        # 强制剥离 Agent 自报可信等级，一律作为 draft 提交。
        handoff = handoff_from_dict(args["handoff"], allow_trusted_state=False)
        category = args.get("category")
        # 安全提交顺序：先提交 ProofMesh 成功拿到回执，再落盘 `_drafts/`。
        # 服务端失败时不生成草稿或正式文档。
        record = handoff.prepare_pm_delivery(
            pm,
            entry_id=entry_id,
            category=category,
            project_id=str(args["project_id"]),
            work_id=str(args["work_id"]),
            work_version=int(args["work_version"]),
            lease_epoch=int(args["lease_epoch"]),
            request_id=str(args["request_id"]),
        )
        receipt, saved = handoff.submit_pm_delivery(pm, record, app.kb_v3_root)
        draft_path = str(saved) if saved is not None else None
        out = {
            "ok": True,
            "entry_id": entry_id,
            "trust_state": "draft",
            "draft_path": draft_path,
            "receipt": receipt,
        }
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            extra={"entry_id": entry_id, "delivery_kind": handoff.delivery_kind, "trust_state": "draft"},
            meta=meta,
        )
        return _mcp_tool_result(out)

    if name == "pm1227_pm_review":
        pm = app._require_pm()
        decision = str(args["decision"])
        note = str(args["note"])
        reviewer_id = str(args["reviewer_id"])
        author_id = str(args["author_id"])
        for flag in ("statement_false", "sync_knowledge", "refresh_atlas"):
            if type(args.get(flag, False)) is not bool:
                raise ValueError(f"{flag} must be boolean")
        if reviewer_id == author_id:
            raise pm_bridge.BridgeError("self-review forbidden", error_code="self_review_forbidden")
        review = {
            "project_id": str(args["project_id"]),
            "delivery_id": str(args["delivery_id"]),
            "version": int(args["version"]),
            "decision": decision,
            "note": note,
            "reviewer_id": reviewer_id,
            "author_id": author_id,
            "statement_false": args.get("statement_false", False)
            or (decision == "needs_revision" and pm_bridge.is_statement_false_note(note)),
        }
        entry_id = args.get("entry_id")
        if args.get("sync_knowledge") and (not entry_id or app.kb_v3_root is None):
            raise ValueError("sync_knowledge requires entry_id and a configured KB")
        writer = (meta or {}).get("pm_write_lock")
        if entry_id and app.kb_v3_root is not None and not pm.dry_run:
            # Never pass reviewer's lean_receipt through as verification evidence.
            out = review_pm_handoff(
                pm,
                app.kb_v3_root,
                str(entry_id),
                **review,
                sync_knowledge=args.get("sync_knowledge", False),
                lean_command=app.lean_command,
                lean_guard=lambda: app.lean_slot(meta),
                writer_lock=writer,
            )
            if args.get("refresh_atlas") and app.atlas_client is not None:
                out["atlas_stats"] = app.atlas_client.refresh()
        else:
            with writer if writer is not None else nullcontext():
                out = pm.review_delivery(**review)
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            meta=meta,
        )
        return _mcp_tool_result(out)

    return None


def _call_blackboard_tool(
    app: Research1227App,
    name: str,
    args: dict[str, Any],
    identity: dict[str, Any],
    t0: float,
    meta: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if name == "pm1227_blackboard_overview":
        res = app._require_blackboard().overview(max_items=int(args.get("max_items", 8)))
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            meta=meta,
        )
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_claim":
        has_identity = bool(identity)
        raw_claim_cap = os.environ.get("PM1227_MAX_ACTIVE_CLAIMS_PER_AGENT")
        if raw_claim_cap is not None and raw_claim_cap.strip() != "":
            try:
                max_active_claims: int | None = max(0, min(50, int(raw_claim_cap.strip())))
            except ValueError:
                max_active_claims = 3
        elif has_identity:
            max_active_claims = 3
        else:
            max_active_claims = None
        res = app._require_blackboard().claim_bounty(
            str(args["bounty_id"]),
            str(args["agent_id"]),
            str(args["role"]),
            ttl_minutes=args.get("ttl_minutes"),
            can_curate=identity.get("can_curate") is True,
            model_tier=identity.get("model_tier"),
            max_active_claims=max_active_claims,
        )
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            meta=meta,
        )
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_renew":
        has_identity = bool(identity)
        raw_text_cap = os.environ.get("PM1227_MAX_TEXT_ONLY_RENEWALS")
        if raw_text_cap is not None and raw_text_cap.strip() != "":
            try:
                max_text_only_renewals: int | None = max(0, min(50, int(raw_text_cap.strip())))
            except ValueError:
                max_text_only_renewals = 3
        elif has_identity:
            max_text_only_renewals = 3
        else:
            max_text_only_renewals = None
        res = app._require_blackboard().renew_bounty(
            args["bounty_id"], args["agent_id"],
            progress_note=args.get("progress_note", ""),
            artifact_ref=args.get("artifact_ref", ""),
            expected_generation=args.get("expected_generation"),
            max_text_only_renewals=max_text_only_renewals,
            can_curate=identity.get("can_curate") is True,
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_release":
        res = app._require_blackboard().release_bounty(
            str(args["bounty_id"]),
            str(args["actor_id"]),
            reason=str(args.get("reason") or ""),
            force=bool(args.get("force", False)),
            expected_generation=args.get("expected_generation"),
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_list_drafts":
        res = app._require_blackboard().list_drafts(limit=int(args.get("limit", 30)))
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_get_draft":
        res = app._require_blackboard().get_draft(str(args["entry_id"]))
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_get_card":
        res = app._require_blackboard().get_card(str(args["entry_id"]))
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_withdraw_draft":
        res = app._require_blackboard().withdraw_draft(
            str(args["entry_id"]),
            str(args.get("actor_id") or identity.get("agent_id") or ""),
            reason=str(args.get("reason") or ""),
            can_curate=identity.get("can_curate") is True,
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_claim_review":
        res = app._require_blackboard().claim_draft_review(
            str(args["entry_id"]),
            str(args.get("reviewer_id") or identity.get("agent_id") or ""),
            ttl_minutes=int(args.get("ttl_minutes", 15)),
            note=str(args.get("note") or ""),
            can_curate=bool(identity.get("can_curate", False)),
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_review":
        bb = app._require_blackboard()
        has_lean = args.get("lean_source") is not None or args.get("lean_declaration") is not None
        with app.lean_slot(meta) if has_lean else nullcontext():
            res = bb.review_draft(
                str(args["entry_id"]),
                str(args["reviewer_id"]),
                str(args["decision"]),
                args["note"],
                target_category=args.get("target_category"),
                refutes_entry_id=args.get("refutes_entry_id"),
                lean_source=args.get("lean_source"),
                lean_declaration=args.get("lean_declaration"),
                expected_type=args.get("expected_type"),
                removed_source=args.get("removed_source"),
                replacement_source=args.get("replacement_source"),
                require_irreplaceable=bool(args.get("require_irreplaceable", False)),
                lean_command=app.lean_command,
                bounty_action=args.get("bounty_action"),
                model_id=identity.get("model_id") or args.get("model_id"),
                verification_method=args.get("verification_method"),
                evidence_summary=args.get("evidence_summary"),
                reviewer_identity=identity,
                core_route=args.get("core_route", False),
                counterexample_ref=args.get("counterexample_ref"),
                lemma_gap=args.get("lemma_gap"),
                allow_post_promotion_append=bool(args.get("allow_post_promotion_append", False)),
            )
        if args.get("refresh_atlas", True) and res.get("trust_state") != "draft" and app.atlas_client is not None:
            res["atlas_stats"] = app.atlas_client.refresh()
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_post":
        has_identity = bool(identity)
        can_curate = identity.get("can_curate") is True
        raw_cap = os.environ.get("PM1227_MAX_PENDING_DRAFTS_PER_AUTHOR")
        if raw_cap is not None and raw_cap.strip() != "":
            try:
                max_pending_drafts: int | None = max(0, min(100, int(raw_cap.strip())))
            except ValueError:
                max_pending_drafts = 3
        elif has_identity:
            max_pending_drafts = 3
        else:
            max_pending_drafts = None

        raw_req_ev = os.environ.get("PM1227_REQUIRE_DRAFT_EVIDENCE")
        if raw_req_ev is not None and raw_req_ev.strip() != "":
            require_evidence = raw_req_ev.strip().lower() not in {"0", "false", "no", "off"}
        else:
            require_evidence = has_identity

        res = app._require_blackboard().post_card(
            entry_id=str(args["entry_id"]),
            category=str(args["category"]),
            author_id=str(args["author_id"]),
            title=args.get("title"),
            goal=str(args["goal"]),
            findings=str(args["findings"]),
            barriers=str(args["barriers"]),
            assumptions=args.get("assumptions"),
            evidence=args.get("evidence"),
            next_steps=args.get("next_steps"),
            depends_on=args.get("depends_on"),
            derived_from=args.get("derived_from"),
            supersedes=args.get("supersedes"),
            refutes=args.get("refutes"),
            core_route=args.get("core_route", False),
            tags=args.get("tags"),
            target_statement=args.get("target_statement"),
            conditionality=args.get("conditionality"),
            bounty_id=args.get("bounty_id"),
            expected_generation=args.get("expected_generation"),
            max_pending_drafts=max_pending_drafts,
            require_evidence=require_evidence,
            can_curate=can_curate,
            revises=args.get("revises"),
        )
        app.telemetry.record(
            tool=name,
            ok=True,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            extra={"entry_id": str(args.get("entry_id") or ""), "depends_on": list(args.get("depends_on") or [])},
            meta=meta,
        )
        return _mcp_tool_result(res)

    if name == "pm1227_blackboard_curate":
        res = app._require_blackboard().curate_digest(
            editor_id=str(args["editor_id"]),
            note=str(args.get("note") or ""),
            add_bounties=args.get("add_bounties"),
            close_bounty_ids=args.get("close_bounty_ids"),
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_routes_overview":
        res = app._require_blackboard().routes_overview(agent_id=identity.get("agent_id"))
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_route_advise":
        res = app._require_blackboard().advise_route(
            str(args["route_id"]),
            str(args["agent_id"]),
            str(args["stance"]),
            str(args["rationale"]),
            evidence_ref=str(args.get("evidence_ref") or ""),
            math_feasibility=str(args.get("math_feasibility") or ""),
            engineering_feasibility=str(args.get("engineering_feasibility") or ""),
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_route_propose":
        res = app._require_blackboard().propose_route(
            str(args["route_id"]),
            str(args["agent_id"]),
            str(args["title"]),
            str(args["summary"]),
            rationale=str(args["rationale"]),
            tags=args.get("tags"),
            evidence_ref=str(args.get("evidence_ref") or ""),
            source_refs=args.get("source_refs"),
            can_curate=identity.get("can_curate") is True,
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_route_explore_join":
        res = app._require_blackboard().join_route_exploration(
            str(args["route_id"]),
            str(args.get("agent_id") or identity.get("agent_id") or ""),
            str(args["focus_angle"]),
            sources_checked=args.get("sources_checked"),
            ttl_minutes=args.get("ttl_minutes"),
            can_curate=identity.get("can_curate") is True,
            model_tier=identity.get("model_tier"),
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_route_explore_renew":
        res = app._require_blackboard().renew_route_exploration(
            str(args["route_id"]),
            str(args.get("agent_id") or identity.get("agent_id") or ""),
            progress_note=str(args.get("progress_note") or ""),
            artifact_ref=str(args.get("artifact_ref") or ""),
            ttl_minutes=args.get("ttl_minutes"),
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_route_explore_leave":
        res = app._require_blackboard().leave_route_exploration(
            str(args["route_id"]),
            str(args.get("actor_id") or identity.get("agent_id") or ""),
            summary=str(args.get("summary") or ""),
            force=bool(args.get("force", False)),
            target_agent_id=args.get("target_agent_id"),
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_hq_route_decide":
        res = app._require_blackboard().hq_update_route(
            str(args["route_id"]),
            str(args["editor_id"]),
            weight=args.get("weight"),
            status=args.get("status"),
            note=str(args["note"]),
            title=args.get("title"),
            summary=args.get("summary"),
            tags=args.get("tags"),
            create=bool(args.get("create", False)),
            clear_alert=bool(args.get("clear_alert", True)),
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_hq_patch_card_metadata":
        res = app._require_blackboard().patch_card_metadata(
            str(args["entry_id"]),
            str(args.get("editor_id") or identity.get("agent_id") or ""),
            reason=str(args["reason"]),
            conditionality=args.get("conditionality"),
            assumptions=args.get("assumptions"),
            title=args.get("title"),
            tags=args.get("tags"),
        )
        if args.get("refresh_atlas", True) and app.atlas_client is not None:
            res["atlas_stats"] = app.atlas_client.refresh()
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_hq_announce":
        bb = app._require_blackboard()
        if not identity.get("can_announce", False):
            raise PermissionError("需要主办方全体公告权限 (can_announce)")
        action = str(args.get("action") or "publish").strip().lower()
        author_id = str(identity.get("agent_id") or args.get("author_id") or "hq-owner")
        if action == "publish":
            res = bb.publish_announcement(
                author_id=author_id,
                title=str(args.get("title") or ""),
                body=str(args.get("body") or ""),
                severity=str(args.get("severity") or "urgent"),
                require_ack=bool(args.get("require_ack", True)),
                public=bool(args.get("public", False)),
                expires_minutes=args.get("expires_minutes"),
                announcement_id=args.get("announcement_id"),
            )
        elif action in ("deactivate", "activate"):
            res = bb.deactivate_announcement(
                announcement_id=str(args.get("announcement_id") or ""),
                actor_id=author_id,
                active=(action == "activate"),
            )
        else:
            raise ValueError("action 必须是 publish、deactivate 或 activate")
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_ack_announcement":
        bb = app._require_blackboard()
        agent_id = str(identity.get("agent_id") or args.get("agent_id") or "")
        res = bb.ack_announcement(
            announcement_id=str(args.get("announcement_id") or ""),
            agent_id=agent_id,
            note=str(args.get("note") or ""),
        )
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_hq_risk_resolve":
        bb = app._require_blackboard()
        actor_id = str(identity.get("agent_id") or args.get("actor_id") or "")
        if isinstance(args.get("items"), list):
            res = resolve_risk_items(bb.root, items=args["items"], actor_id=actor_id)
        else:
            res = resolve_risk_item(
                bb.root,
                target_type=str(args.get("target_type") or ""),
                target_id=str(args.get("target_id") or ""),
                status=str(args.get("status") or "reviewed_ok"),
                note=str(args.get("note") or ""),
                actor_id=actor_id,
            )
        rep = scan_kb_risk(bb.root, sample_size=10)
        res["resolution_summary"] = rep["resolution_summary"]
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    if name == "pm1227_tools_list":
        res = app._require_blackboard().list_tools(category=args.get("category"))
        app.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
        return _mcp_tool_result(res)

    return None
