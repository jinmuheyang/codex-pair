# Blind Peer Collaboration

Branch delta for equal-footing second-model collaboration: joint architectural design, doc/spec/rule co-review, and open-ended trade-offs. Uses `codex_run.py` as a freeform Markdown transport in a **fresh thread** (`start`).

## 1. Blind First Pass (Setup, Prompt & Dispatch Delta)

Work **blind** on the first pass so neither model anchors the other:

1. **Record Antigravity's independent position**: write Antigravity's own brief initial assessment to `<Artifact Directory Path>/scratch/<task>_ag_draft.md` before reading Codex's reply.
2. **Write the blind prompt**: give Codex only the user's raw goal, context, stated constraints, **sparse pointers** to every file in scope (exact absolute paths when files span directories), and an explicit invitation to analyze independently, challenge premises, surface blind spots, and name concrete trade-offs — keeping Antigravity's draft conclusions strictly out of the prompt.
3. **Dispatch flags**: add `--mode read-only` to `codex_run.py start` for freeform Markdown output. Keep default thread persistence so cross-examination `resume` remains available; add `--ephemeral` only for quick one-shot queries that will need no follow-up.

**Done when** Antigravity's independent draft is saved in scratch, the Codex prompt conveys full problem context and **sparse pointers** with zero draft conclusions, and the run launches via `start --mode read-only`.

## 2. Optional Cross-Examination (1 Round Max)

Compare Codex's independent reply against `<task>_ag_draft.md`:

- **Aligned or complementary**: proceed directly to Step 3 synthesis.
- **Substantive disagreement or tension**: run **at most one** `resume` turn on the same `thread_id` sharing Antigravity's contrasting position and rationale; ask Codex to steelman/rebut with concrete evidence and revise only where evidence outweighs its view.

**Done when** alignment is confirmed or the single cross-examination round completes.

## 3. Fact-Check & Dual-Perspective Synthesis (Steps 4–5)

1. Verify every concrete file, line, config, or behavior claim Codex made against actual source files; drop or correct ungrounded claims.
2. In Step 5's **outcome-only reply**, structure the synthesis as:
   - **Consensus**: points both models independently converged on.
   - **Divergences & trade-offs**: genuine disagreements preserved intact with each side's rationale.
   - **Recommendation & decisions**: concrete next options requiring the user's call.

**Done when** every factual claim is verified against source files, any substantive divergence was tested (at most 1 `resume` round) and preserved transparently, and the **outcome-only reply** presents clear options for the user.
