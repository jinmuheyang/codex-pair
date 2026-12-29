# Blind Peer Collaboration

Branch delta for equal-footing second-model collaboration: joint architectural design, doc/spec/rule co-review, and open-ended trade-offs. Uses `codex_run.py` as a freeform Markdown transport in a **fresh thread** (`start`). For structured bug-finding code/diff audits, switch to [`review.md`](review.md).

## 1. Blind First Pass (Setup, Prompt & Dispatch Delta)

Work **blind** on the first pass so neither model anchors the other:

1. **Record the host's independent position**: write the host agent's independent position — covering your own stance, key risks/blind spots, and concrete trade-offs — to `<scratch>/<task>_host_draft.md` before drafting the blind prompt.
2. **Write the blind prompt**: give Codex only the user's raw goal, context, stated constraints, **sparse pointers** (absolute paths when files span directories) to every file in scope, and an explicit invitation to analyze independently, challenge premises, surface blind spots, and name concrete trade-offs — keeping the host's draft conclusions out of the prompt. For multi-directory or large-doc co-reviews, instruct Codex to use targeted search (`Grep`/`rg`) and bounded line-range reads rather than loading entire large files into context.
3. **Dispatch flags**: add `--mode read-only` to `codex_run.py start` for freeform Markdown output (omit `--receipt`). Keep default thread persistence so cross-examination `resume` remains available; add `--ephemeral` only for quick one-shot queries needing no follow-up.

**Done when** the host's independent draft is saved in scratch, the prompt for Codex conveys full problem context and **sparse pointers** with zero draft conclusions, and the run launches via `start --mode read-only`.

## 2. Optional Cross-Examination (1 Round Max)

Compare Codex's independent reply against `<task>_host_draft.md`:

- **Aligned or complementary**: proceed directly to Step 3 synthesis.
- **Substantive disagreement or tension**: run one `codex_run.py resume --mode read-only` turn on the same thread (via `--thread-id`) sharing the host agent's contrasting position and rationale; ask Codex to steelman/rebut with concrete evidence, explicitly state which new evidence changed its judgment and which did not (with rationale), and revise only where evidence outweighs its view.
- **New option surfaced in round 2**: surface the newly proposed option and open questions in Step 3 so the user decides whether to run an extra round.

**Done when** every major point in Codex's reply is compared point-by-point against `<task>_host_draft.md`, and either positions align/complement each other or the single `resume --mode read-only` cross-examination round completes.

## 3. Fact-Check & Dual-Perspective Synthesis (Steps 4–5)

1. Verify concrete file, line, config, version, or environment claims — including shared factual premises both models converged on — against actual sources; drop or correct ungrounded claims, state the verification basis for environment/version-dependent conclusions, and mark unverified external/runtime claims explicitly as uncertain.
2. In Step 5's **outcome-only reply**, structure the synthesis as:
   - **Consensus**: points both models independently converged on (with verification basis where grounded in facts/environment).
   - **Divergences & trade-offs**: genuine disagreements preserved intact with each side's rationale.
   - **Recommendation & decisions**: concrete next options (including any new round-2 option or decision on running an extra round) requiring the user's call.

**Done when** factual premises (both divergent and shared) are verified or explicitly marked uncertain, any substantive divergence was tested and preserved transparently, and the **outcome-only reply** presents clear options for the user.
