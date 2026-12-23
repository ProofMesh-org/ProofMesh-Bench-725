"""冻结：对候选作答与候选可见包取摘要，评分前固定输入。"""

from __future__ import annotations

from typing import Any

from .canonical import BlindError, digest_obj, utc_now
from .publish import pack_digest
from .validate import require_valid


def freeze_responses(responses_doc: dict[str, Any], pack: dict[str, Any], *, now: str | None = None) -> dict[str, Any]:
    require_valid(responses_doc, "documents.schema.json", "responses document", "#/$defs/ResponsesDoc")
    require_valid(pack, "documents.schema.json", "public pack", "#/$defs/PublicPack")
    if pack["pack_sha256"] != pack_digest(pack):
        raise BlindError("public pack digest mismatch (pack edited after publishing)")
    responses = responses_doc["responses"]
    ids = [r["item_id"] for r in responses]
    if len(set(ids)) != len(ids):
        raise BlindError("duplicate item_id in responses document")
    for r in responses:
        require_valid(r, "response.schema.json", f"response for {r['item_id']}")
    frozen = {
        "schema": "pm-blind/frozen/v1",
        "run_id": responses_doc["run_id"],
        "system_id": responses_doc["system_id"],
        "frozen_at": now or utc_now(),
        "pack_sha256": pack["pack_sha256"],
        "responses_sha256": digest_obj(responses),
        "response_count": len(responses),
        "responses": sorted(
            ({"item_id": r["item_id"], "response_sha256": digest_obj(r)} for r in responses),
            key=lambda x: x["item_id"],
        ),
    }
    require_valid(frozen, "documents.schema.json", "frozen receipt", "#/$defs/Frozen")
    return frozen
