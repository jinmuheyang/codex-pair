# Code & Diff Review

Branch delta for independent `read-only` code/diff audits. Always run in a **fresh thread** (`start`). For open-ended design debates or doc/rule co-reviews, switch to [`peer.md`](peer.md).

## Modes

Pick the mode matching the change's risk:

- **Standard (`mode: "standard"`)**: check diffs or target files against the **blueprint**/spec for logic bugs, regressions, edge cases, null/error handling, race conditions, and contract mismatches.
- **Adversarial (`mode: "adversarial"`)**: assume hidden flaws exist and try to break the change — attack architectural assumptions, failure/retry/rollback paths, auth/permission/trust boundaries, untrusted inputs, concurrency/ordering hazards, partial-failure state corruption, and spec loopholes. Focus exclusively on substantive defects beyond linter/typechecker coverage.

## Setup, Prompt & Dispatch Delta

1. **Setup**: lock exact scope (`git diff <base>...HEAD`, commit SHA, or explicit file list), spec/invariants to check against, review mode, and focus areas.
2. **Prompt**: write using **sparse pointers** naming the scope, invariants, chosen mode, and calibration bar — require every finding to cite concrete trigger and impact, anchor `confidence` (`high` = verified execution path, `medium` = plausible unexecuted path, `low` = inferential/uncertain), and return `findings: []` when no real defect exists. For multi-directory or large-doc reviews, instruct Codex to use targeted search (`Grep`/`rg`) and bounded line-range reads rather than loading entire large files into context (preventing compaction loops).
3. **Dispatch flags**: add `--mode read-only --receipt review` to `codex_run.py start`. This binds `schemas/review-receipt.json`, saves validated JSON to `receipt.json`, and runs a path/line grounding pre-check (`grounding_warnings`).

**Done when** the review prompt carries exact scope, mode, calibration bar, and bounded-read/`Grep` guidance (for large scopes), and launches via `start --mode read-only --receipt review`.

## Exhaustive Finding Verification (Steps 4–5)

Treat every entry in `receipt.json` (`findings[]`) as a **claim, not proof**:

1. Confirm the reviewed baseline/scope matches the deliverable diff before verification (flag or re-check any unreviewed edits that landed after the review started) and triage any `grounding_warnings` (missing paths or out-of-range `line`/`end_line`) first; if `receipt_valid=false` (no `receipt.json` is written), inspect `receipt_errors` and verify findings from `report.md` or re-run.
2. Open the cited `file` and surrounding context for **every** finding (ordered `critical` → `low`, `high` → `low` confidence) and verify whether the defect exists in the current code. If a `critical`/`high` finding stays ambiguous under static reading and is cheaply reproducible, run a minimal PoC/reproduction check before accepting or dismissing it.
3. Report only source-verified findings in the actionable list; keep a one-line dismissal rationale for every excluded `critical`/`high` candidate (and note briefly if all candidates turned out false).
4. **If fixing verified findings**: after applying fixes, confirm the fix diff stays within the verified findings' scope and run one lightweight `read-only` re-review on the **fix diff** for **high-risk fixes** (fixes touching auth/permission boundaries, concurrency/sync, state machines, or structural refactors).
5. In Step 5's **outcome-only reply**, present verified findings ordered by severity (`critical` → `low`) with verified file/line references, impact, recommended fix, any real `residual_risks`, and a brief list of excluded `critical`/`high` findings with their dismissal rationales.

**Done when** baseline/scope match and all `grounding_warnings` are resolved, every finding in `receipt.json` (or `report.md` fallback) is verified against source files (with targeted reproduction where ambiguous), any applied fixes stay in scope (and **high-risk fixes** pass fix-diff re-review), and the **outcome-only reply** reports verified defects plus any excluded `critical`/`high` rationales.
