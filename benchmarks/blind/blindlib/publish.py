"""发布：从封存包生成候选可见包（只含题面、许可与来源版本；题序由封存的顺序种子决定）。"""

from __future__ import annotations

from typing import Any

from .canonical import BlindError, digest_obj, sha256_hex
from .seal import check_bundle_against_commitment
from .validate import require_valid

# 所有题目共用同一段题面，候选无法从题面措辞区分隐藏步 / 迁移题 / 负例。
QUESTION_TEMPLATES = {
    "bridge-v1": (
        "给定下列可见上下文与目标 G。请判断 G 能否由上下文推出：\n"
        "- 若能（verdict=derivable）：给出关键桥接引理，bridge.premises 列出它的全部前提（逐条，"
        "写法与上下文中出现的陈述保持一致），bridge.conclusion 给出它的结论；\n"
        "- 若不能（verdict=not_derivable）：给出原因代码 reason_code，取值为 missing_premise、"
        "equivalence_bypass、circular、cross_version、invalid_generalization、other 之一。\n"
        "- 题面里写作 `?` 的前提是缺失条件：请补全使陈述可证的那一条，并把它与其余前提一起列进 bridge.premises。\n"
        "不得引用上下文中没有出现的声明名。作答格式见 benchmarks/blind/schema/response.schema.json。"
    )
}


def public_item(item: dict[str, Any]) -> dict[str, Any]:
    qid = item["task"]["question_id"]
    return {
        "schema": "pm-blind/public-item/v1",
        "item_id": item["item_id"],
        "license": item["source"]["license"],
        "source_version": item["source"]["version"],
        "task": {
            "question_id": qid,
            "question": QUESTION_TEMPLATES[qid],
            "goal": item["task"]["goal"],
            "context": list(item["task"]["context"]),
        },
    }


def published_order(order_seed: str, item_ids: list[str]) -> list[str]:
    """题序 = 按 `sha256(order_seed || item_id)` 排序（确定性、与题号无关）。"""
    return sorted(item_ids, key=lambda i: (sha256_hex((order_seed + i).encode("utf-8")), i))


def build_public_pack(
    bundle: dict[str, Any], commitment: dict[str, Any], *, include_unqualified: bool = False
) -> dict[str, Any]:
    issues = check_bundle_against_commitment(bundle, commitment)
    if issues:
        raise BlindError("bundle does not match commitment: " + "; ".join(f"{i['item_id']}:{i['issue']}" for i in issues[:6]))
    by_id = {e["item"]["item_id"]: e["item"] for e in bundle["items"]}
    ids = [i for i, it in by_id.items() if include_unqualified or it["status"] != "unqualified"]
    order = published_order(bundle["order_seed"], ids)
    pack = {
        "schema": "pm-blind/public-pack/v1",
        "set_id": bundle["set_id"],
        "split": bundle["split"],
        "profile": bundle["profile"],
        "commitment_sha256": commitment["set_commitment_sha256"],
        "item_count": len(order),
        "items": [public_item(by_id[i]) for i in order],
    }
    pack["pack_sha256"] = pack_digest(pack)
    require_valid(pack, "documents.schema.json", "public pack", "#/$defs/PublicPack")
    return pack


def pack_digest(pack: dict[str, Any]) -> str:
    body = {k: v for k, v in pack.items() if k != "pack_sha256"}
    return digest_obj(body)
