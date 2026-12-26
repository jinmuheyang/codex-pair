# Code & Diff Review

Branch delta for independent `read-only` code/diff audits. Always run in a **fresh thread** (`start`). For open-ended design debates or doc/rule co-reviews, switch to [`peer.md`](peer.md).

## Modes

Pick the mode matching the change's risk:

- **Standard (`mode: "standard"`)**: check diffs or target files against the **blueprint**/spec for logic bugs, regressions, edge cases, null/error handling, race conditions, and contract mismatches.
- **Adversarial (`mode: "adversarial"`)**: assume hidden flaws exist and try to break the change — attack architectural assumptions, failure/retry/rollback paths, auth/permission/trust boundaries, untrusted inputs, concurrency/ordering hazards, partial-failure state corruption, and spec loopholes. Focus exclusively on substantive defects beyond linter/typechecker coverage.

## Setup, Prompt & Dispatch Delta

1. **Setup**: lock exact scope (`git diff <base>...HEAD`, commit SHA, or explicit file list), spec/invariants to check against, review mode, and focus areas.
2. **Prompt**: write using **sparse pointers** naming the scope, invariants, chosen mode, and calibration bar — require every finding to cite concrete trigger and impact, calibrate `confidence` (`high`/`medium`/`low`) honestly, and return an empty `findings` array when no real defect exists (rather than inventing low-value nitpicks).
3. **Dispatch flags**: add `--mode read-only --receipt review` to `codex_run.py start`. This binds `schemas/review-receipt.json`, saves validated JSON to `receipt.json`, and runs a zero-token path/line grounding pre-check (`grounding_warnings`).

**Done when** the review prompt carries exact scope, mode, and calibration bar, and launches via `start --mode read-only --receipt review`.

## Exhaustive Finding Verification (Step 4)

Treat every entry in `receipt.json` (`findings[]`) as a **claim, not proof**:

1. Triage any `grounding_warnings` (missing paths or out-of-range `line`/`end_line`) first.
2. Open the cited `file` and surrounding context for **every** finding (ordered `critical` → `low`, `high` → `low` confidence) and verify whether the defect exists in the current code.
3. Exclude unverified findings or misread lines from the actionable list (note briefly if all candidates turned out false).
4. In Step 5's **outcome-only reply**, present verified findings ordered by severity (`critical` → `low`) with verified file/line references, impact, recommended fix, and any real `residual_risks`.

**Done when** every finding in `receipt.json` has been checked against source files and only verified defects enter the **outcome-only reply**.
