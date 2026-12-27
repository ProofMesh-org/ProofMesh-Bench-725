"""Read-only receipt and dependency audit. Pass --lean PATH for fresh kernel checks."""

import argparse
import hashlib
import json
import re
import subprocess
from collections import Counter, defaultdict
from graphlib import TopologicalSorter
from pathlib import Path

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


def read_entries(root):
    entries = {}
    for path in sorted(root.rglob("*.json")):
        doc = json.loads(path.read_bytes().decode("utf-8"), object_pairs_hook=unique_object)
        key = doc["id"]
        require(re.fullmatch("[a-z0-9-]+", key), f"invalid seed id {key}")
        require(key not in entries, f"duplicate id {key}")
        require(path == root / doc["category"] / (key + ".json"), f"misplaced {key}")
        require(doc["trust_state"] in {"reviewed", "verified", "refuted"}, f"trust at {key}")
        if doc["conditionality"] == "unconditional":
            require(doc["assumptions"] == [], f"unconditional assumptions at {key}")
        entries[key] = doc
    require(entries, "empty corpus")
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
        if entries[key]["trust_state"] == "verified":
            require(not reasons[key], f"stale proof {key}")
            require(all(entries[p]["trust_state"] == "verified" and
                        entries[p]["conditionality"] == "unconditional" for p in graph[key]),
                    f"unverified proof dependency at {key}")
    return {k: sorted(v) for k, v in reasons.items() if v}


def check_proof(doc, data, lean):
    r = doc["lean_verification"]
    name = r["declaration"]
    source = data.decode("utf-8")
    require(re.fullmatch(r"[A-Za-z0-9_.]+", name), f"bad declaration {name}")
    require(not re.search(r"\b(sorry|admit|axiom|unsafe|native_decide)\b", source),
            f"forbidden proof construct in {name}")
    require(r["lean_version"] == "4.36.0" and r["status"] == "kernel_checked"
            and r["exit_code"] == 0 and r["source_sha256"] == digest(data)
            and r["source_path"] == doc["artifact_paths"][0], f"invalid receipt for {name}")
    axioms = r["axioms"]
    require(isinstance(axioms, list) and set(axioms) <= AXIOMS, f"axioms for {name}")
    expected = (f"'{name}' depends on axioms: [{', '.join(axioms)}]" if axioms else
                f"'{name}' does not depend on any axioms")
    require(r["stdout"].strip() == expected and r["stderr"] == "", f"unexpected log for {name}")
    if lean:
        run = subprocess.run([lean, "--stdin"], input=source + f"\n#print axioms {name}\n",
                             capture_output=True, text=True, encoding="utf-8", timeout=180, check=True)
        require(run.stdout.strip() == expected and not run.stderr, f"replay mismatch for {name}")


def audit(root, lean=None):
    if lean:
        version = subprocess.check_output([lean, "--version"], text=True, timeout=20)
        require(version.startswith("Lean (version 4.36.0,"), "expected Lean 4.36.0")
    entries = read_entries(root)
    stale = dependencies(entries)
    seen = set()
    for key, doc in entries.items():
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
            check_proof(doc, data, lean)
        else:
            run = doc["execution"]
            require(run["exit_code"] == 0 and digest(run["stdout"].encode()) == run["stdout_sha256"],
                    f"output mismatch for {name}")
    files = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.suffix in {".lean", ".py"}}
    require(files == seen, f"unbound artifacts {sorted(files ^ seen)}")
    return {"categories": dict(Counter(d["category"] for d in entries.values())),
            "documents": len(entries), "invalidated_by": stale,
            "edges": sum(len(d[k]) for d in entries.values() for k in EDGES),
            "receipts": len(seen)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--lean", metavar="PATH", help="also replay the Lean sources")
    args = parser.parse_args()
    print(json.dumps(audit(args.root, args.lean), sort_keys=True))


if __name__ == "__main__":
    main()
