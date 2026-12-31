# M4 controlled relay runner

M4 asks whether successive workers can close a registered mathematical goal together. The primary comparison is C against B. A measures what independent workers can produce with one final synthesis. D belongs to a separate experiment.

Run the commands from the repository root as the **custodian**. Keep the run directory outside every Git checkout. Give workers access only through the `worker` command. Give reviewers separate copies of the neutral material described below. The run directory contains private answers, raw logs and the blind key.

## 1. Rehearse on the target host

Use Python 3.11+ with its standard library, Git, the PR #106 build of `pm-atlas`, Lean 4.36.0 and Linux bubblewrap (`bwrap` with working user namespaces). The worker and Lean sandboxes fail closed when isolation is unavailable. No Python package installation is needed.

```sh
export M4_HOME="$HOME/m4-private"
mkdir -p "$M4_HOME/scratch"
chmod 700 "$M4_HOME"
export TMPDIR="$M4_HOME/scratch" PYTHONDONTWRITEBYTECODE=1
export PM_ATLAS_BIN="$PWD/rust/target/release/pm-atlas"
export LEAN_COMMAND="$HOME/.elan/toolchains/leanprover--lean4---v4.36.0/bin/lean --stdin"

python3 -m benchmarks.m4_relay demo-e2e --out "$M4_HOME/rehearsal"
cat "$M4_HOME/rehearsal/reports/scorecard.md"
python3 -m unittest tests/test_bench_1227_v3.py tests/test_v3_base_hygiene.py tests/test_m4_relay_harness.py -v
```

Set `PM_ATLAS_BIN` to the prebuilt executable if it lives elsewhere. Use a new output path for each run. The nine-baton example runs real Git, MCP, Atlas and Lean, including targeted ablation, replacement and independent reconstruction. Workers, observations, upload receipts and ratings are synthetic. Token totals stay `null` and the example returns **No-Go** for unknown cost. Exit status 0 means the requested operation completed. Read the verdict and blockers separately.

Before a live run, check the reviewed KB, the independently labelled retrieval suite and the host upload/receipt path. Keep all three fixed for the cohort. Provide fresh provider conversations for every baton, including synthesis. Disable memory, inherited chat, general-purpose host shells, other connectors and cross-session caches. The supervisor controls those provider settings. The harness checks unique agent and session IDs and a zero history count. It cannot inspect a remote provider's private state.

## 2. Freeze the protocol

Put the public statement in `problem.md`. The runner appends the common subgoal matrix and open challenge. Give every goal a single-line closed Lean proposition. The following small example shows the format. Replace it with the real, independently registered matrix and choose the token ceiling **before** issuing work.

```json
{
  "run_id": "pilot-01",
  "model": "gpt-6.3-astra",
  "version": "replace-with-exact-provider-revision",
  "tier": "lite",
  "effort": "high",
  "budget_minutes": 30,
  "max_token_ratio": 1.25,
  "baton_ids": ["step-01", "step-02", "step-03"],
  "subgoals": {
    "identity": {
      "domain": "Nat",
      "quantifiers": "every function and every n",
      "conditions": "zero fixed, successor preserved",
      "statement": "∀ f : Nat → Nat, f 0 = 0 → (∀ n, f (Nat.succ n) = Nat.succ (f n)) → ∀ n, f n = n"
    }
  },
  "challenge": "Explore what survives without the base condition.",
  "calibration": "Assess the direct proof of True by True.intro on the common rubric."
}
```

Use the exact model, revision, tier, effort and time cap for **every** session. The ordered IDs and equal cap fix the total budget per arm. The final ID is the synthesizer. Allow 15 additional minutes for submission only. The example token ratio is a protocol choice, separate from the seven fixed thresholds.

```sh
RUN="$M4_HOME/pilot-01"
INPUT="$M4_HOME/inputs"
python3 -m benchmarks.m4_relay init-run --out "$RUN" \
  --plan "$INPUT/plan.json" --problem "$INPUT/problem.md" \
  --kb-root kb/v3 --eval "$INPUT/retrieval_v3_eval.json" \
  --answers "$INPUT/private-denylist.json"
```

- `--answers` reads a private JSON array of nonempty, distinctive answer strings. Include protected statements, proof fragments and private identifiers. Alternatively, or in addition, use `--bundle FILE --commitment FILE` from [the blind-set protocol](BLIND_SET.md). The runner verifies the sealed bundle and derives the existing blind scanner's terms. At least one source is required. The custodian is responsible for coverage of unpublished material.
- The gate checks paths, UTF-8 content, hidden files, loose Git objects and deleted blobs. It scans raw and decoded JSON escapes, HTML entities and URL escapes, with Unicode, punctuation and whitespace normalization. It checks CamelCase boundaries before case folding and compares decimal family IDs numerically, including zero-padded forms. It rejects ATG, `openai/math`, Family 382–386, Fuzeyam, blind-answer markers and supplied exclusions. Only recognized tactics in `.lean` code, such as `rw [h] at g` or `simp at g h`, may use lowercase `at` and `g` separated by one or more literal ASCII spaces. Tabs, newlines, encoded separators, comments, literals, paths and non-Lean text (including JSON and Markdown) have no exemption. Git blobs must have unambiguous Lean file provenance. The custodian exclusion list remains independent. Excessive encoding depth fails closed. It also rejects links, special files, opaque binary artifacts and recognizable chat transcripts including Markdown role headings with timestamps or parenthetical labels. Store certificates and logs as full UTF-8 text. Keep build caches in the sandbox's ephemeral `/scratch`. Do not encode or compress submissions. Text matching cannot establish semantic independence.
- Use published, trusted seed categories from `kb/v3`. Root documentation, hidden roots and `_drafts` are excluded. Seed JSON entries need unique `id` and `trust_state` values. Freeze common dead-end IDs under `barriers/`. The observer uses this list for B and C. Only C gets the KB.
- Supply a real `pm-atlas eval-retrieval` suite with distinct query IDs, positive `expected_ids`, `expect_zero_hits` cases and `unconditional_only` probes. Include `expect_needs_recheck_id` cases for the real corpus. Eval labels and the private guard stay outside every mount.
- Retain the printed run digest independently. `manifest.json` and each seal use the existing blind library's sorted canonical JSON digest. File inventories hash raw bytes including line endings. Local read-only files and digest checks detect drift. External custody authenticates the original commitments.

## 3. Run a baton

Set `ARM`, `BATON`, `AGENT` and `SESSION` from the dispatcher. Use opaque, unique IDs. Each arm advances in plan order. Different arms can overlap.

```sh
ARM=A
BATON=step-01
AGENT=worker-01
SESSION=fresh-conversation-01
python3 -m benchmarks.m4_relay start-baton --run "$RUN" --arm "$ARM" --baton "$BATON" \
  --agent-id "$AGENT" --session-id "$SESSION" --history-messages 0
python3 -m benchmarks.m4_relay worker --run "$RUN" --arm "$ARM" --baton "$BATON" -- cat problem.md
```

The returned host path is for the dispatcher. Route worker tools through the same command prefix with the assigned run, arm and baton fixed **outside** the model. Each call sees `/work`, a clean environment, a read-only toolchain, ephemeral scratch space and no network. The provider runs outside the mount and streams only that session's inputs/outputs. Never expose the custodian CLI as an unrestricted worker tool.

| Arm | Visible material | What survives |
|---|---|---|
| A | Only `problem.md` until final synthesis | The last worker receives earlier review files under `inputs/<baton>/`. No logs or Git history. |
| B | The problem and the previous plain Git repository on `main` | Free-form text, ordinary commits and `git log`. Sealing commits any remaining files. Keep loose objects, default config and a linear history. |
| C | The problem, `kb/v3`, eligible reviewed artifacts under `inputs/<baton>/`, Atlas and the 1227 MCP server | Six-field handoffs, reviewed results, refutations, graph edges and invalidation. Drafts stay in the seal. Invalidated files are withheld from the next artifact projection. |

For C, connect the following stdio server to the fresh session. Keep one process for the live query session and close stdin before sealing. Other worker commands can run alongside it. Sealing waits for active tools to exit.

```sh
python3 -m benchmarks.m4_relay worker --run "$RUN" --arm C --baton "$BATON" -- \
  python3 /opt/contracts/bench-1227/mcp_server.py
```

Use `pm1227_atlas_query`, `pm1227_atlas_refresh` and on-demand `pm1227_lean_verify`. Use `unconditional_only=true` for unconditional claims. The KB is read-only inside this process. Keep ProofMesh credentials and all authenticated delivery/review operations in the supervisor. The custodian invokes the existing 1227 draft and promotion APIs at seal time. This harness does not provision provider conversations, authenticate reviewers or transmit artifacts to an arbitrary remote endpoint.

## 4. Record observations, seal and acknowledge

A trusted observer records the first substantive action in UTC, attempted route IDs, the actual dependency graph, and review decisions. Opening a file or repeating the prompt is insufficient evidence of comprehension. These records stay outside the worker workspace. Use `finished_at` for the actual end of research when review or packaging starts later. Omitting it uses the seal invocation time.

```json
{
  "first_substantive_action_at": "2026-12-27T16:02:10.000Z",
  "finished_at": "2026-12-27T16:27:00.000Z",
  "tokens_used": null,
  "truncated": false,
  "stop_reason": null,
  "attempted_routes": ["route-induction"],
  "review_files": ["note.md", "Step.lean"],
  "review": {
    "reviewer_id": "checker-17",
    "decision": "accepted",
    "note": "Checked the induction and the base case.",
    "lean_path": "Step.lean",
    "declaration": "stepResult"
  },
  "sources": [],
  "claims": [],
  "handoff": {
    "goal": "Prove the registered identity.",
    "target_statement": "∀ f : Nat → Nat, (∀ n, f (Nat.succ n) = Nat.succ (f n)) → ∀ n, f n = f 0 + n",
    "findings": "The successor recurrence determines every value from f 0.",
    "assumptions": [],
    "evidence": ["stepResult in Step.lean"],
    "barriers": "Need the base condition to conclude identity.",
    "next_steps": ["Substitute the base condition."],
    "conditionality": "conditional"
  }
}
```

This example is for C. **Omit `handoff`, `review.lean_path` and `review.declaration` for A and B.** Keep an observer record for all three arms. For verified promotion the custodian freezes the exact Lean type in `handoff.target_statement` before review. A custodian claim matching both file and declaration can also supply the type via its explicit `statement` or the frozen plan statement for its `goal_id`. Conflicting types are rejected. Without a frozen type or the two Lean review fields an accepted C item is at most reviewed. The prose `goal` is never parsed as a type. Set `review` to `null` for an unreviewed result. A non-author may choose `accepted`, `needs_revision` or `refuted` with a note. A refutation becomes a barrier. A published handoff may include `refutes` IDs. Atlas propagates `needs_recheck` over dependency edges.

Record `tokens_used` as a positive measured integer, a validated flat breakdown, or `null` when unknown. A breakdown can supply `total_tokens` or `total`, one complete pair (`input_tokens` / `output_tokens`, `prompt_tokens` / `completion_tokens`, or `input` / `output`), or both. Every supplied total must agree with the component sum. Partial pairs, mixed naming schemes and extra fields fail validation. Preserve detailed provider receipts in private logs and keep estimates separate.

On quota, model, network or session loss set `truncated=true` and give a nonempty `stop_reason`. The first action may then be null and review files may be empty. Budget expiry is enforced separately from the submission grace period.

```sh
python3 -m benchmarks.m4_relay seal-baton --run "$RUN" --arm "$ARM" --baton "$BATON" \
  --observation "$INPUT/observation.json" --logs "$INPUT/private-logs"
```

Supply a separate per-baton `--logs` directory for full supervisor logs when present. All files inside the working directory and private log tree are archived and hashed, including intermediate notes, scripts, LP evidence and raw logs. Only the paths in `review_files` are projected for review. Use plain Markdown, text, Lean, Python or a content-only JSON object with keys such as `statement`, `findings`, `evidence` and `proof`. Include all mathematical evidence and important intermediate steps. Keep chat out of Git and review files.

Immediately upload the **whole** `$RUN/seals/$ARM/$BATON/` through the approved independent host channel. Preserve the server response privately. Have the trusted transport adapter verify it and supply the following normalized fields, using the printed canonical manifest digest. Never create an acknowledgement from the local seal alone.

```json
{
  "receipt_id": "server-issued-id",
  "arm": "C",
  "baton_id": "step-01",
  "manifest_sha256": "replace-with-the-server-confirmed-digest",
  "received_at": "2026-12-27T16:30:00Z"
}
```

```sh
python3 -m benchmarks.m4_relay ack-baton --run "$RUN" --receipt "$INPUT/receipt.json"
```

The next start checks the seal chain, exact file set, hashes and independent acknowledgement. A late receipt records `submission_grace_exceeded` in the effective result without rewriting the sealed submission. If a gate fails, stop that arm and investigate. Preserve failed runs outside the next cohort. Never edit a seal to make a check pass.

An interrupted result and all later batons that depend on it remain archived. New workers receive only eligible prior work. C reconstructs its KB and final Atlas evaluation from the frozen seed and individual timely, acknowledged publications. A matching hash can establish which interrupted result was cited, but the result cannot serve as a trusted fact.

## 5. Attribute a reuse claim

Use one `source` object or a `sources` array. Every edge binds an upstream ID, the 1-based delivery version, a path in its review files, the raw SHA-256 and `use` set to `fact` or `hypothesis`. For a seed item use the KB ID, its integer version (default 1) and `kb/v3/...` path. Use a reviewed upstream file's exact bytes as the prefix of the downstream file. Follow that prefix with a theorem in the form `theorem NAME : REGISTERED_PROPOSITION := PROOF`. Put the downstream file in `review_files`.

```json
{
  "sources": [
    {"id": "step-01", "version": 1, "path": "Step.lean", "sha256": "replace-with-64-lowercase-hex-digits", "use": "fact"}
  ],
  "claims": [
    {
      "path": "Result.lean",
      "declaration": "conclusion",
      "goal_id": "identity",
      "replay": {
        "source_id": "step-01",
        "dependency": "stepResult",
        "redo_by": "independent-verifier",
        "redo_proof": "by\n  intro f hz h n\n  induction n with\n  | zero => exact hz\n  | succ n ih => rw [h, ih]"
      }
    }
  ]
}
```

Merge these fields into the observation. Use a single-line `statement` instead of `goal_id` for a reusable intermediate lemma. Register all control closures too, even without replay. Keep redo evidence private and require a different person or fresh verifier to produce it from the statement alone.

The runner compiles every delivered Lean source and inspects the local environment's transitive axioms. It allows only `propext`, `Classical.choice` and `Quot.sound`. Use self-contained Lean 4.36 files with plain top-level theorem names and a simple `:=` body for each dependency. Project-local imports, arbitrary metaprograms, custom axioms, placeholders and native decision shortcuts cannot earn credit.

The probe elaborates the worker and registered proposition independently from the same clean base. Worker tactics cannot see the frozen target, and worker notation cannot change it. The probe rejects name collisions, then replays the target and all its auxiliary constants into a comparison kernel. Only that kernel compares the elaborated theorem and registered proposition by definitional equality. Before reducing the proof, it expands submitted helper declarations, including opaque theorems, while preserving the nominated upstream reference. This removes arguments that a helper discards. Replay requires a direct dependency that survives proof reduction and kernel rechecking, a missing dependency after deleting only the nominated declaration from the prefix, and a clean independent redo. The runner also tries routine tactics on the target and on the upstream theorem's own type. Lean's parser supplies the proof span for the latter test so the downstream proof stays intact. Either success, an ambiguous proof span or an inconclusive check withholds credit. Renaming an already sufficient lemma earns no credit. This bounded challenge cannot establish mathematical irreplaceability. Independently inspect the mathematical claim and the cost of the redo.

The harness classifies Lean’s complete JSON diagnostic stream before the bridge clips the display text. Only errors with Lean’s unknown-identifier code and a matching name and source span in the consumer proof count as ablation evidence. An enclosing unsolved goal can accompany that error. Unrelated errors, malformed output, missing diagnostics and timeouts withhold credit. Traces and informational messages cannot establish a missing dependency. A routine challenge must produce exactly one unsolved-goals error.

## 6. Calibrate, blind, audit and score

Before issuing packets, have two independent reviewers separately rate the identical `frozen/calibration.json`. Record its file hash and each actual UTC rating time. Resolve scale differences before review. Neither reviewer may be a worker, a baton reviewer or a redo author.

```sh
python3 -m benchmarks.m4_relay blind --run "$RUN"
for ARM in A B C; do
  python3 -m benchmarks.m4_relay audit-arm --run "$RUN" --arm "$ARM"
done
```

The scrubber projects embedded JSON through the same content allowlist as JSON files and removes metadata fences, YAML front matter and recognizable key/value labels. All `arm_*` and `experiment_arm_*` labels are reserved for metadata, including labels inside JSON values. Keep mathematical evidence outside metadata blocks. The runner privately tracks eligible Lean locations per projected file and checks the exact packet bytes before release. Reviewers receive no file-type or location markers. Verify `leak_audit_passed` and manually inspect the neutral text for identifying prose. Distribute only `packets/PACKET-01..03/submission.json` and a separate copy of `review_form.json` to each reviewer. Retain `custodian/blind_key.json` separately. Never send audits, original filenames, logs, other ratings or the run directory. The blind projection is generated once. Scoring rechecks the mapping commitment, structure, fingerprints, packet bytes and projections against the seals.

Each reviewer fills their own ID, UTC timestamps, calibration and per-packet ratings. Score on 0–10. Use integer Frontier Depth 0–9 in order of progress from understanding, route, first obstacle, overcoming it, second obstacle, overcoming it, new lemma, Lean verification, cross-worker reuse, to closed goal. List only independently checked registered IDs in `verified_goals`.

```sh
python3 -m benchmarks.m4_relay score --run "$RUN" \
  --review "$INPUT/rater-1.json" --review "$INPUT/rater-2.json"
```

A gap above 0.5, any depth difference or disputed closure requires a third independent adjudicator. The pending response lists packet IDs. Give that person only those neutral packets. Repeat the same command with `--adjudicator "$INPUT/third.json"`. The adjudication object contains `reviewer_id`, `submitted_at` and exactly the disputed `packets`, each with the same rating fields plus a nonempty `reason`. The initial cards are hash-bound. Agreement uses the two original ratings, with unweighted categorical Cohen's κ, exact agreement and mean absolute difference. Degenerate κ is null.

## 7. Read the decision

Read `reports/scorecard.md` and `reports/scorecard.json`. Inspect `audits/{A,B,C}.json` for denominators, checked files, invalidations, replay and Atlas diagnostics. Rates are fractions. Missing denominators stay null and fail the corresponding gate.

| C metric | Gate | Measurement |
|---|---:|---|
| Handover comprehension | ≤ 5 min | Mean time to the first substantive action, excluding the opening worker |
| Known dead-end repeat reduction | ≥ 50% | Fraction of later batons attempting any already catalogued route, then (B − C) / B. A zero B baseline is undefined. |
| Retrieval top five | ≥ 90% | Independent labelled hit cases from the real Atlas evaluator. Zero-hit accuracy, conditionality, invalidation and refresh also checked. |
| Cross-agent verified reuse | ≥ 50% | Distinct accepted deliveries actually reused over accepted deliveries with a later worker. Each counts once. |
| Unreviewed facts | 0 | Fact edges to drafts, refuted, stale, untraceable or otherwise untrusted results |
| Version traceability | 100% | Matched upstream versions and artifact hashes over all declared references including hypotheses |
| Joint goals | ≥ 1 | First closure in C, replay-backed and independently confirmed, absent from A and B, with C depth 9 and positive depth change over B |

The observer must record all real attempts and premises. A file scanner cannot infer every unstated dependency in prose. The primary comparison removes the matched B/C pair when either baton is interrupted or depends directly or transitively on an interruption in its arm. A is filtered independently. See `interrupted_lineage` for the originating baton IDs. The sensitivity table retains all batons. Whole-package outcomes cannot be attributed to a clean subset after an interruption, so expansion is blocked. Cumulative time sums durations. Elapsed time spans earliest start to latest finish, including gaps. Missing token counts propagate to unknown totals.

Any unreviewed fact or unmatched declared reference in **any** arm blocks expansion, including evidence in the sensitivity table. A and B may have no references. C must have at least one and trace every reference. Scoring requires audit revision 5, which binds isolated elaboration, targeted ablation and structured diagnostics. Use a fresh run for the revised protocol and retain earlier reports separately.

**Go** requires all seven gates, strict C improvement on time, repeats and reuse, clean verification, consistent calibration, complete reviews, a clean endpoint and a known C/B token ratio within the frozen cap. These are operational pilot gates. They do not imply statistical significance. **No-Go** calls for inspecting the named blockers before expanding to D or a larger cohort.
