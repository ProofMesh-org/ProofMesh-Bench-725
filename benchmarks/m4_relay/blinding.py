"""Randomized, allowlisted reviewer projections. No source tree is sent to a rater."""

from __future__ import annotations

import json
import re
import secrets
import unicodedata
from pathlib import Path

from benchmarks.blind.blindlib.canonical import canonical_bytes, digest_obj, load_json

from .leakcheck import CAMEL_BOUNDARY, _location_view, _scan_text, decoded_forms, folded, scan_text
from .manifest import checked, commit, inventory, read_run, seal_dir, stage, write
from .schema import ARMS, fields, now, require
from .workspace import history

PACKETS = tuple(f"PACKET-{i:02d}" for i in range(1, 4))
CONTENT = {"statement", "proof", "summary", "findings", "reasoning", "evidence",
           "conclusion", "result", "analysis", "assumptions", "barriers", "claim"}
# Reserve every suffix in the arm metadata namespace.
ARM_PREFIX = re.compile(r"(?<![a-z0-9])arm[ \t]*\\?[_-]", re.I)


def _arm_field(text: str) -> bool:
    return bool(ARM_PREFIX.search(CAMEL_BOUNDARY.sub("_", text)))


# Never delete just the key in a key/value line. The remaining value (often a
# single letter) would disclose the mapping just as effectively as the label.
METADATA = re.compile(
    r"(?<![a-z0-9])(?:(?:experiment(?:al)?|trial|study|control)[\W_]*)?"
    r"(?:arm|group|team|cohort)[\W_]*(?:id(?:entifier)?|label|code|name|assignment|type|key|number)(?![a-z])"
    r"|(?<![a-z0-9])(?:arm|group|team|cohort|experiment[\W_]*arm)\b[\s*_'\"\x60]*[:=|]"
    r"|(?<![a-z])arm[\W_]*[abc](?:\s*[/,]\s*[abc])+(?![a-z])"
    r"|(?:试验|实验|研究)?(?:分组|组别|组号|实验臂)(?:标签|代号|代码|编号|名称|标识)?"
    r"|(?:tokens?[\W_]*used(?:[\W_]*by[\W_]*task)?|(?:total|input|output)[\W_]*tokens?)"
    r"|(?:wall[\W_]*clock[\W_]*ms|parent[\W_]*ids?|(?:started|finished|created)[\W_]*at)"
    r"|(?:first_substantive_action_at|stop_reason|grace_minutes|budget_minutes|delivery_version)"
    r"|(?:\.git(?:ignore|attributes|modules|keep|config)?\b|refs/heads/|git[_-](?:head|commit|config))"
    r"|(?:^|[\W_])inputs[/\\]|(?:pm[\W_]*1227|pm[\W_]*atlas|kb[\W_]*v3|_drafts|trust[\W_]*state)",
    re.I,
)
FINGERPRINT = re.compile(
    r"(?<![a-z])(?:arm|group|team|cohort)[\W_]*(?:(?:is|was)[\W_]+)?[abc](?![a-z])|[abc]\s*组|[组臂]\s*[abc]"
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
FENCE = re.compile(r"^\s*(\x60{3,}|~{3,})\s*(?:ya?ml|toml|ini|metadata)\s*$", re.I)
JSON_START = re.compile(r'\{(?=\s*")')
RENDER_MARKERS = ("experimentarm", "armlabel", "armassignment", "gitignore", "gitattributes",
                  "tokensusedbytask", "wallclockms", "pm1227", "pmatlas", "kbv3", "truststate")


def _content(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _content(item)
    elif isinstance(value, dict):
        for key in sorted(value.keys() & CONTENT):
            yield from _content(value[key])


def _embedded_content(text: str) -> str:
    """Project JSON objects embedded in prose or fences, including multiline objects."""
    decoder = json.JSONDecoder()
    start = 0
    parts = []
    for hit in JSON_START.finditer(text):
        if hit.start() < start:
            continue
        try:
            obj, end = decoder.raw_decode(text, hit.start())
        except json.JSONDecodeError:
            continue  # malformed/escaped metadata still faces the line and release gates
        parts.extend((text[start:hit.start()], "\n".join(_content(obj))))
        start = end
    parts.append(text[start:])
    return "".join(parts)


def _visible_lines(text: str):
    """Drop metadata blocks and labelled values, including indented YAML continuations."""
    fence = None
    skip_indent = None
    for index, line in enumerate(_embedded_content(text).splitlines()):
        if fence:
            if line.strip() == fence or (fence == "---" and line.strip() == "..."):
                fence = None
            continue
        match = FENCE.match(line)
        if match or (index == 0 and line.strip() == "---"):
            fence = match[1] if match else "---"
            continue
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if skip_indent is not None and (indent > skip_indent or re.fullmatch(r"[\W_]*[abc][\W_]*", folded(line))):
            continue
        skip_indent = None
        if any(_arm_field(s) or METADATA.search(s) or TRACE.search(s)
               or (re.search(r"[:=|]", s) and FINGERPRINT.search(s)) for s in decoded_forms(line)):
            if re.search(r"[:=]\s*[|>{\[]?\s*$", folded(line)):
                skip_indent = indent
            continue
        yield line
    require(fence is None, "unterminated metadata block")


def _render_issues(text: str) -> int:
    """Count fingerprints that can arise after separate sections are joined."""
    issues = 0
    for value in decoded_forms(text):
        body = " ".join(value.casefold().split())
        compact = re.sub(r"[\W_]+", "", body)
        issues += int(_arm_field(value))
        issues += sum(compact.count(marker) for marker in RENDER_MARKERS)
        issues += len(FINGERPRINT.findall(body)) + len(METADATA.findall(body))
        issues += sum(1 for line in value.splitlines() if HEADING.search(line) or TRACE.search(line))
    return issues


def _drop_joined_fingerprints(text: str) -> str:
    """Remove metadata fragments that only become a fingerprint across lines."""
    lines = text.splitlines()
    while lines:
        current = "\n".join(lines)
        before = _render_issues(current)
        if before == 0:
            return current
        best_index, best_gain = None, 0
        for index in range(len(lines)):
            candidate = "\n".join(lines[:index] + lines[index + 1:])
            gain = before - _render_issues(candidate)
            if gain > best_gain:
                best_index, best_gain = index, gain
        if best_index is None:
            return current
        del lines[best_index]
    return ""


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
    for line in _visible_lines(unicodedata.normalize("NFC", value)):
        if any(unicodedata.category(c) == "Cf" for c in line):
            line = "".join(c for c in line if unicodedata.category(c) != "Cf")
        if line.strip().startswith(("```", "~~~")):
            continue
        original = line
        # _audit_rendered checks decoded compatibility forms.  Apply the same
        # decision before emitting a line so a full-width or otherwise
        # normalized fingerprint cannot reappear after scrubbing.
        if any(FINGERPRINT.search(decoded) for decoded in decoded_forms(line)):
            continue
        line = HEADING.sub("", line)
        line = FINGERPRINT.sub("", line)
        if identities:
            line = identities.sub("", line)
        line = re.sub(r"^\s*#+\s+", "", line).rstrip()
        if any(c.isalnum() for c in line) or (original == line and line.strip()):
            output.append(line)
    return _drop_joined_fingerprints("\n".join(output))


def _join_sections(sections: list[str], identities: re.Pattern) -> str:
    """Recheck cross-section metadata, retaining separators only if all lines survived."""
    joined = "\n\n".join(sections)
    cleaned = scrub(joined, identities)
    return joined if cleaned == "\n".join(sections) else cleaned


def _project(root: Path, rows: list[dict], identities: re.Pattern) -> tuple[dict, str]:
    """Build a private acronym-only view before joining Lean and prose sections."""
    work, views = [], []
    for row in rows:
        base = seal_dir(root, row["arm"], row["baton_id"]) / "snapshot/work"
        sections, masked = [], []
        for name in row["review_files"]:
            path = base / name
            parts = _content(load_json(path)) if path.suffix.lower() == ".json" else [path.read_text("utf-8")]
            for part in parts:
                section = scrub(part, identities)
                if section:
                    sections.append(section)
                    masked.append(_location_view(section) if path.suffix.lower() == ".lean" else section)
        # Scrub once more after joining.  Metadata can be split across JSON
        # values or Markdown/Lean file boundaries, and the rendered packet is
        # the security boundary checked by _audit_rendered.
        body = _join_sections(sections, identities)
        masked_body = _join_sections(masked, identities)
        require(body or row["truncated"], "projection empty after scrubbing")
        work.append(body)
        views.append(masked_body)
    problem = scrub((root / "frozen/problem.md").read_text("utf-8"), identities)
    require(problem, "projection problem empty after scrubbing")
    submission = {"problem": problem, "work": work}
    return submission, canonical_bytes(dict(submission, work=views)).decode() + "\n"


def _audit_rendered(text: str, *, work: bool) -> None:
    """Validate the serialized projection on its own, without reusing the scrubber."""
    for value in decoded_forms(text):
        body = " ".join(value.casefold().split())
        compact = re.sub(r"[\W_]+", "", body)
        require(not _arm_field(value) and not any(marker in compact for marker in RENDER_MARKERS)
                and not FINGERPRINT.search(body) and not METADATA.search(body)
                and not any(HEADING.search(line) or TRACE.search(line) for line in value.splitlines()),
                "arm/tool fingerprint in reviewer packet")
        # The common problem contains the registered matrix. All submitted JSON
        # objects must have been reduced to reviewable prose before publication.
        if work:
            require(not JSON_START.search(value) and not any(FENCE.match(s) for s in value.splitlines()),
                    "unprojected reviewer metadata")


def audit_packets(directory: Path, terms: list[str], count: int,
                  identities: re.Pattern | None = None, *,
                  projections: dict[str, tuple[dict, str]] | None = None) -> dict:
    hashes = inventory(directory)  # Reject links and special files before reading.
    for name in hashes:
        scan_text(name, terms)
    require(sorted(p.name for p in directory.iterdir()) == list(PACKETS), "unexpected packet layout")
    for packet in PACKETS:
        base = directory / packet
        require([p.name for p in base.iterdir()] == ["submission.json"], "packet side channel")
        path = base / "submission.json"
        submission = load_json(path)
        fields(submission, "problem work")
        require(isinstance(submission["work"], list) and len(submission["work"]) == count, "packet shape")
        raw = path.read_bytes().decode("utf-8")
        view = raw
        if projections is not None:
            expected, view = projections[packet]
            # Never grant exceptions based on a rater-visible tag or on text
            # that merely looks like Lean. Require the exact sealed projection.
            require(submission == expected and raw == canonical_bytes(expected).decode() + "\n",
                    "changed reviewer packet")
        _scan_text(raw, terms, chat=True, acronym_view=view)
        for index, s in enumerate([submission["problem"], *submission["work"]]):
            require(isinstance(s, str), "text-only packets required")
            _audit_rendered(s, work=index > 0)
        # A fingerprint can be split between adjacent work elements. Audit the
        # ordered work stream both as a normal rendered stream and as an
        # unseparated stream so the boundary itself cannot hide a marker.
        work = submission["work"]
        _audit_rendered("\n".join(work), work=True)
        _audit_rendered("".join(work), work=True)
        require(not identities or not any(identities.search(s) for s in submission["work"]),
                "worker identity in reviewer packet")
    return {"leak_audit_passed": True, "artifact_hashes": hashes}


def blind(root: Path) -> dict:
    plan, terms = read_run(root)
    events = {a: history(root, plan, a) for a in ARMS}
    identities = _identities(events)
    order = list(ARMS)
    secrets.SystemRandom().shuffle(order)
    mapping = dict(zip(PACKETS, order))
    with stage(root / "packets") as tmp:
        projections = {p: _project(root, events[a], identities) for p, a in mapping.items()}
        for packet, (submission, _) in projections.items():
            write(tmp / packet / "submission.json", submission)
        report = audit_packets(tmp, terms, len(plan["baton_ids"]), identities, projections=projections)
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
    projections = {p: _project(root, events[a], ids) for p, a in key["mapping"].items()}
    report = audit_packets(root / "packets", terms, len(plan["baton_ids"]), ids, projections=projections)
    require(key["leak_audit_passed"] and key["artifact_hashes"] == report["artifact_hashes"],
            "changed reviewer packet")
    return key
