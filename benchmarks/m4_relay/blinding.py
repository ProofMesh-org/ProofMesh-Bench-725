"""Randomized, allowlisted reviewer projections. No source tree is sent to a rater."""

from __future__ import annotations

import re
import secrets
import unicodedata
from pathlib import Path

from benchmarks.blind.blindlib.canonical import digest_obj, load_json

from .leakcheck import folded, scan_tree
from .manifest import checked, commit, inventory, read_run, seal_dir, stage, write
from .schema import ARMS, fields, now, require
from .workspace import history

PACKETS = tuple(f"PACKET-{i:02d}" for i in range(1, 4))
CONTENT = {"statement", "proof", "summary", "findings", "reasoning", "evidence",
           "conclusion", "result", "analysis", "assumptions", "barriers", "claim"}
FINGERPRINT = re.compile(
    r"(?<![a-z])(?:arm|group|team)[\W_]*[abc](?![a-z])|[abc]\s*组|[组臂]\s*[abc]"
    r"|\b[abc][-_ ](?:arm|group)\b|(?:six|6)[\W_]*field[\W_]*handoff|(?:六|6)字段交接单"
    r"|research[\W_]*1227|(?:pm[\W_]*)?1227(?:[\W_]*研究台|_[a-z0-9_]+)"
    r"|pm[\W_]*atlas|kb[\W_]*v3|_+drafts?|trust[\W_]*state|needs[\W_]*recheck"
    r"|proofmesh|pm[\W_]*bridge|research[\W_]*handoff|handoff[\W_]*(?:schema|template)"
    r"|\b(?:github|git|mcp|jsonrpc|calltoolresult)\b|\b(?:mcp|pm1227)_[\w.-]+|tools?/(?:call|list)"
    r"|(?:commit|parent|tree)\s+[0-9a-f]{7,64}|\b[0-9a-f]{40,64}\b"
    r"|(?:author|committer|reviewer|agent|session|model|baton)[_-]?id|delivery_kind"
    r"|verification_status|telemetry_calls|artifact_(?:hashes|paths)|(?:refutes|depends_on|derived_from)"
    r"|(?:lean_receipt|conditionality|evidence_level|next_steps|invalidated_by|pm_delivery_receipt)"
    r"|(?:[a-z]:[\\/]|/(?:home|users|work|opt|root)/)[^\s]+"
    r"|[\w./-]+\.(?:lean|md|py|jsonl?|log)\b|[\w.+-]+@[\w.-]+\.[a-z]{2,}"
    r"|\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d\S*",
    re.I,
)
TRACE = re.compile(
    r"^(?:[-#>*\s]*)(?:author(?:date)?|commit(?:ter|date)?|date|merge|signed-off-by|"
    r"co-authored-by|diff --git|index [\da-f]|@@|\+\+\+ |--- |from [0-9a-f]{7})\b"
    r"|jsonrpc|tools?/call|mcp[\W_]|pm1227_|\btool[_ ]?(?:calls?|result|trace)\b"
    r"|(?:^|\s)git(?:@|\s+(?:log|show|commit|diff|add|status|push)\b)|github\.com/"
    r'|["\'](?:tool|arguments|params|request_id|duration_ms|retrieval_status)["\']\s*:',
    re.I,
)
HEADING = re.compile(
    r'^[\s#>*_"\'-]*(?:goal|findings|assumptions|evidence|barriers|next[ _]steps|'
    r'目标|发现|前提|证据|障碍|下一步|交接单|六字段)[\s_"\'*-]*(?:[:：]|$)', re.I,
)


def _content(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _content(item)
    elif isinstance(value, dict):
        for key in sorted(value.keys() & CONTENT):
            yield from _content(value[key])


def _identities(events: dict) -> re.Pattern:
    ids = set()
    for rows in events.values():
        for row in rows:
            ids.update((row["agent_id"], row["session_id"], row["baton_id"]))
            if row["review"]:
                ids.add(row["review"]["reviewer_id"])
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(i) for i in sorted(ids, key=len, reverse=True))
                      + r")(?!\w)", re.I)


def scrub(value: str, identities: re.Pattern | None = None) -> str:
    output = []
    # Compatibility normalization is for detection only. NFKC changes ℕ and x₀.
    for line in unicodedata.normalize("NFC", value).splitlines():
        if any(unicodedata.category(c) == "Cf" for c in line):
            line = "".join(c for c in line if unicodedata.category(c) != "Cf")
        if TRACE.search(line) or line.strip().startswith(("```", "~~~")):
            continue
        original = line
        line = HEADING.sub("", line)
        line = FINGERPRINT.sub("", line)
        if identities:
            line = identities.sub("", line)
        line = re.sub(r"^\s*#+\s+", "", line).rstrip()
        if any(c.isalnum() for c in line) or (original == line and line.strip()):
            output.append(line)
    return "\n".join(output)


def _project(root: Path, rows: list[dict], identities: re.Pattern) -> dict:
    work = []
    for row in rows:
        base = seal_dir(root, row["arm"], row["baton_id"]) / "snapshot/work"
        sections = []
        for name in row["review_files"]:
            path = base / name
            parts = _content(load_json(path)) if path.suffix.lower() == ".json" else [path.read_text("utf-8")]
            sections.extend(scrub(s, identities) for s in parts)
        body = "\n\n".join(filter(None, sections))
        require(body or row["truncated"], "projection empty after scrubbing")
        work.append(body)
    return {"problem": (root / "frozen/problem.md").read_text("utf-8"), "work": work}


def audit_packets(directory: Path, terms: list[str], count: int,
                  identities: re.Pattern | None = None) -> dict:
    scan_tree(directory, terms)
    require(sorted(p.name for p in directory.iterdir()) == list(PACKETS), "unexpected packet layout")
    for packet in PACKETS:
        base = directory / packet
        require([p.name for p in base.iterdir()] == ["submission.json"], "packet side channel")
        submission = load_json(base / "submission.json")
        fields(submission, "problem work")
        require(isinstance(submission["work"], list) and len(submission["work"]) == count, "packet shape")
        for s in [submission["problem"], *submission["work"]]:
            require(isinstance(s, str), "text-only packets required")
            body = folded(s)
            require(not FINGERPRINT.search(body) and not TRACE.search(body)
                    and not any(HEADING.search(line) or TRACE.search(line) for line in s.splitlines()),
                    "arm/tool fingerprint in reviewer packet")
        require(not identities or not any(identities.search(s) for s in submission["work"]),
                "worker identity in reviewer packet")
    return {"leak_audit_passed": True, "artifact_hashes": inventory(directory)}


def blind(root: Path) -> dict:
    plan, terms = read_run(root)
    events = {a: history(root, plan, a) for a in ARMS}
    identities = _identities(events)
    order = list(ARMS)
    secrets.SystemRandom().shuffle(order)
    mapping = dict(zip(PACKETS, order))
    with stage(root / "packets") as tmp:
        for packet, arm in mapping.items():
            write(tmp / packet / "submission.json", _project(root, events[arm], identities))
        report = audit_packets(tmp, terms, len(plan["baton_ids"]), identities)
        key = dict(report, mapping=mapping, salt=secrets.token_hex(32), blinded_at=now(),
                   run_sha256=digest_obj(plan), seal_sha256=digest_obj(events))
        commit(root / "custodian/blind_key.json", key)
        form = dict(reviewer_id=None, submitted_at=None,
                    calibration=dict(item_sha256=plan["artifact_hashes"]["calibration.json"],
                                     rated_at=None, score=None, frontier_depth=None),
                    packets={p: dict(sha256=report["artifact_hashes"][p + "/submission.json"],
                                     score=None, frontier_depth=None, verified_goals=[]) for p in PACKETS})
        write(root / "review_form.json", form)
    return report


def verify_blind(root: Path) -> dict:
    plan, terms = read_run(root)
    key = checked(root / "custodian/blind_key.json")
    events = {a: history(root, plan, a) for a in ARMS}
    require(key["run_sha256"] == digest_obj(plan) and key["seal_sha256"] == digest_obj(events)
            and set(key["mapping"]) == set(PACKETS) and set(key["mapping"].values()) == set(ARMS),
            "mismatched blind key")
    ids = _identities(events)
    report = audit_packets(root / "packets", terms, len(plan["baton_ids"]), ids)
    require(key["leak_audit_passed"] and key["artifact_hashes"] == report["artifact_hashes"],
            "changed reviewer packet")
    for packet, arm in key["mapping"].items():
        require(load_json(root / "packets" / packet / "submission.json") == _project(root, events[arm], ids),
                "packet projection mismatch")
    return key
