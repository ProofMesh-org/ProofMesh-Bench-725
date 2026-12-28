"""Audit published cards, or replay the original manifest with --seed-only."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from graphlib import TopologicalSorter
from pathlib import Path

# Only load the contract from this checkout. A supplied --root is data.
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "contracts" / "bench-1227"))

AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
EDGES = ("depends_on", "derived_from", "refutes", "supersedes")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique_object(items):
    result = {}
    for key, value in items:
        require(key not in result, f"duplicate JSON key {key}")
        result[key] = value
    return result


def digest(data):
    return hashlib.sha256(data).hexdigest()


def seed_paths(root):
    names = (root / "seed-v1.txt").read_text(encoding="utf-8").splitlines()
    require(len(set(names)) == len(names) == 55, "invalid seed-v1 manifest")
    require(all(re.fullmatch(r"[a-z]+/[a-z0-9-]+\.json", name) for name in names),
            "invalid seed path")
    return {root / name for name in names}


def published_files(root):
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != "_drafts"]
        for name in files:
            yield Path(base) / name


def check_promotion(doc):
    import handoff

    key = doc["id"]
    item = handoff.handoff_from_dict(doc, allow_trusted_state=True)
    canonical = item.to_dict(entry_id=key, category=doc["category"])
    # Promotion adds review and possibly delivery receipts outside the handoff.
    require(all(k in doc and doc[k] == v for k, v in canonical.items()),
            f"noncanonical handoff {key}")
    review = doc.get("review")
    require(isinstance(review, dict), f"missing review at {key}")
    author, reviewer = review.get("author_id"), review.get("reviewer_id")
    require(all(isinstance(v, str) and v.strip() for v in (author, reviewer))
            and author != reviewer and item.author_id in ("", author),
            f"invalid independent review at {key}")
    if review.get("decision") == "needs_revision":
        require(review.get("statement_false") is True and doc["category"] == "barriers"
                and item.conditionality == "refuted", f"invalid refutation at {key}")
        expected = "refuted"
    else:
        require(review.get("decision") == "accepted", f"unaccepted promotion at {key}")
        checked = handoff._is_valid_lean_verified_receipt(review.get("lean_receipt"))
        expected = "verified" if checked else "reviewed"
    require(item.trust_state == item.verification_status == expected, f"invalid trust at {key}")


def read_entries(root, paths, seeds):
    entries = {}
    for path in sorted(paths):
        doc = json.loads(path.read_bytes().decode("utf-8"), object_pairs_hook=unique_object)
        key = doc["id"]
        if path not in seeds:
            check_promotion(doc)
        require(key not in entries, f"duplicate id {key}")
        require(path == root / doc["category"] / (key + ".json"), f"misplaced {key}")
        require(doc["trust_state"] in {"reviewed", "verified", "refuted"}, f"trust at {key}")
        if doc["conditionality"] == "unconditional" and (path in seeds or doc["trust_state"] == "verified"):
            require(doc["assumptions"] == [], f"unconditional assumptions at {key}")
        entries[key] = doc
    return entries


def dependencies(entries):
    graph = {}
    reasons = defaultdict(set)
    for key, doc in entries.items():
        for rel in EDGES:
            ids = doc[rel]
            require(isinstance(ids, list) and len(ids) == len(set(ids)), f"bad {rel} at {key}")
            for target in ids:
                require(target != key and target in entries, f"invalid {rel} {key} -> {target}")
        graph[key] = doc["depends_on"] + doc["derived_from"]
        if doc["trust_state"] == "refuted":
            reasons[key].add(key)
        else:
            for target in doc["refutes"]:
                reasons[target].add(key)
    # Independent of the resident engine's reverse breadth-first traversal.
    for key in TopologicalSorter(graph).static_order():
        for parent in graph[key]:
            reasons[key].update(reasons[parent])
        if entries[key]["trust_state"] == "verified" and entries[key]["conditionality"] == "unconditional":
            require(not reasons[key], f"stale proof {key}")
            require(all(entries[p]["trust_state"] == "verified" and
                        entries[p]["conditionality"] == "unconditional" for p in graph[key]),
                    f"unverified proof dependency at {key}")
    return {k: sorted(v) for k, v in reasons.items() if v}


def check_proof(r, data, lean):
    name = r["declaration"]
    source = data.decode("utf-8")
    require(re.fullmatch(r"[A-Za-z0-9_.]+", name), f"bad declaration {name}")
    require(not re.search(r"\b(sorry|admit|axiom|unsafe|native_decide)\b", source),
            f"forbidden proof construct in {name}")
    require(r["status"] == "kernel_checked" and r["exit_code"] == 0, f"invalid receipt for {name}")
    axioms = r["axioms"]
    require(isinstance(axioms, list) and set(axioms) <= AXIOMS, f"axioms for {name}")
    expected = (f"'{name}' depends on axioms: [{', '.join(axioms)}]" if axioms else
                f"'{name}' does not depend on any axioms")
    require(r["stdout"].strip() == expected and r["stderr"] == "", f"unexpected log for {name}")
    if lean:
        run = subprocess.run([lean, "--stdin"], input=source + f"\n#print axioms {name}\n",
                             capture_output=True, text=True, encoding="utf-8", timeout=180, check=True)
        require(run.stdout.strip() == expected and not run.stderr, f"replay mismatch for {name}")


def check_live_artifacts(root, doc, lean):
    """Bind local sources without treating a promoted tool as an executable seed."""
    local = set()
    proofs = []
    for name in doc["artifact_paths"]:
        if not name.startswith("kb/v3/"):
            continue
        rel = name.removeprefix("kb/v3/")
        path = root / rel
        require(path.resolve().is_relative_to(root.resolve()) and "_drafts" not in Path(rel).parts,
                f"invalid artifact path {name}")
        data = path.read_bytes()
        require(doc["artifact_hashes"].get(name) == digest(data), f"hash mismatch for {name}")
        if path.suffix in {".lean", ".py"}:
            local.add(rel)
        if path.suffix == ".lean":
            proofs.append(data)
    if doc["trust_state"] == "verified" and doc["conditionality"] == "unconditional":
        require(len(proofs) == 1, f"expected one bound Lean source at {doc['id']}")
        check_proof(doc["review"]["lean_receipt"], proofs[0], lean)
    return local


def audit(root, lean=None, *, seed_only=False):
    if lean:
        version = subprocess.check_output([lean, "--version"], text=True, timeout=20)
        require(version.startswith("Lean (version 4.36.0,"), "expected Lean 4.36.0")
    seeds = seed_paths(root)
    paths = seeds
    if not seed_only:
        published = list(published_files(root))
        paths = {p for p in published if p.suffix == ".json"}
        require(seeds <= paths, f"missing seeds {sorted(seeds - paths)}")
    entries = read_entries(root, paths, seeds)
    stale = dependencies(entries)
    seen = set()
    live = set()
    for key, doc in entries.items():
        if root / doc["category"] / (key + ".json") not in seeds:
            live.update(check_live_artifacts(root, doc, lean))
            continue
        kind = doc["kind"]
        require((kind == "lemma") == (doc["trust_state"] == "verified"), f"trust at {key}")
        if kind not in {"lemma", "experiment", "tool"}:
            continue
        folder, ext = {"lemma": ("lemmas/lean", "lean"), "experiment": ("experiments", "py"),
                       "tool": ("tools", "py")}[kind]
        name, = doc["artifact_paths"]
        rel = f"{folder}/{Path(name).name}"
        require(name == "kb/v3/" + rel and name.endswith("." + ext), f"bad path {name}")
        require(rel not in seen, f"duplicate artifact {name}")
        seen.add(rel)
        data = (root / rel).read_bytes()
        require(doc["artifact_hashes"] == {name: digest(data)}, f"hash mismatch for {name}")
        if kind == "lemma":
            require(doc["conditionality"] == "unconditional", f"conditional proof {key}")
            r = doc["lean_verification"]
            require(r["lean_version"] == "4.36.0" and r["source_sha256"] == digest(data)
                    and r["source_path"] == name, f"invalid receipt for {key}")
            check_proof(r, data, lean)
        else:
            run = doc["execution"]
            require(run["exit_code"] == 0 and digest(run["stdout"].encode()) == run["stdout_sha256"],
                    f"output mismatch for {name}")
    seen.update(live)
    if not seed_only:
        files = {p.relative_to(root).as_posix() for p in published if p.suffix in {".lean", ".py"}}
        require(files == seen, f"unbound artifacts {sorted(files ^ seen)}")
    return {"categories": dict(Counter(d["category"] for d in entries.values())),
            "documents": len(entries), "invalidated_by": stale,
            "edges": sum(len(d[k]) for d in entries.values() for k in EDGES),
            "receipts": len(seen)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--lean", metavar="PATH", help="also replay the Lean sources")
    parser.add_argument("--seed-only", action="store_true", help="replay only the seed-v1 manifest")
    args = parser.parse_args()
    print(json.dumps(audit(args.root, args.lean, seed_only=args.seed_only), sort_keys=True))


if __name__ == "__main__":
    main()
