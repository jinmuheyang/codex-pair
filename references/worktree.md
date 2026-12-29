# Worktree & Multi-Wave Orchestration

Branch delta for `--worktree` tasks and multi-wave dependent subtasks. All Git inspection, merging, committing, and cleanup stay in the host agent.

## Worktree Guardrails

1. **Detaches from committed `HEAD`**: `codex_run.py start|fork --worktree` creates a detached worktree from current Git `HEAD`. Uncommitted working-tree edits in the main repo are invisible to Codex inside it.
2. **Resume by path**: continue inside an existing worktree via `resume --cwd <existing_worktree_path>` (omitting `--worktree`).
3. **Inspect before merge & preserve user edits**: review `=== GIT DIFF SUMMARY ===`, `git -C <worktree_path> status --short`, and `git -C <worktree_path> diff`, plus main-repo `git status` for overlapping edits. Keep worktree changes uncommitted in Tier 1; commit only on an approved Tier 2 integration branch.
4. **Clean up via Git only**: keep worktrees on disk until merge and verification pass (or the user confirms discarding them); audit lingering worktrees with `codex_run.py worktrees --existing-only` and remove them via `git -C <main_repo> worktree remove [--force] <worktree_path>` followed by `git -C <main_repo> worktree prune` (never `rm -rf`).

## Tier 1: Single-Wave Patch (Default)

Use for 1–2 independent or exploratory tracks where main-workspace changes should stay uncommitted.

### 1. Dispatch, verify & pause for approval

1. **Dispatch & verify**: run each track with `--worktree` (optionally `--receipt task`), then inspect every worktree diff and test output directly against its **blueprint**.
2. **Report & pause**: present the verified summary, then **end the turn without modifying the main workspace and wait for explicit user approval before Step 2**.

**Done when** every worktree diff/test is verified against its **blueprint**, the summary is sent, and the turn ends paused for user approval.

### 2. Apply & clean up

1. **Clean patch apply** (if approved): pre-check `<run_dir>/net-delta.patch` (when present for a single-turn worktree run) or tracked diffs (`git -C <worktree_path> diff`) with `git apply --check`, apply via `git apply --3way` in the main repo (plus any remaining in-scope untracked files if using `git diff`, excluding build/cache artifacts), and re-run verification checks in the main workspace.
2. **Cleanup & report**: prune the temporary worktree via Guardrail 4 once main-workspace verification is **green** (or immediately if the user declined), then deliver Step 5's **outcome-only reply**.

**Done when** approved changes are applied with **green** main-workspace checks (or declined changes are discarded), the worktree is pruned via Guardrail 4, and the **outcome-only reply** is delivered.

## Tier 2: Multi-Wave DAG (Local Integration Branch)

Use for complex specs where later waves depend on earlier waves being present in `HEAD`.

### 1. Plan the DAG & get one upfront approval

Decompose the spec into a task DAG with explicit dependencies and wave **frontiers** (only currently unblocked subtasks). Request **one upfront confirmation** (or accept an explicit user instruction) to create a dedicated local integration branch (e.g., `codex/<task>` off the base branch, e.g., `main`, preserving unrelated uncommitted edits) and run waves automatically on it.

**Done when** the user approves the integration branch and auto-flow (before any wave launches).

### 2. Advance frontier by frontier

For each wave:
1. Verify the local integration branch is checked out without conflicting uncommitted edits (stash or isolate if needed), then dispatch only the unblocked **frontier** concurrently via `--worktree`.
2. Confirm every completed worktree's `base_head` matches the wave's starting integration-branch `HEAD`, inspect its full diff, and verify its acceptance checks before merging.
3. Merge and commit each verified wave onto the local integration branch to advance `HEAD` and unlock the next frontier.

**Done when** every DAG node is verified and committed on the local integration branch.

### 3. Single review pass, consolidated fix & cleanup

1. Run one **fresh** `read-only` review ([`review.md`](review.md)) across the full integration branch diff.
2. Consolidate all verified findings into a single **fresh thread** (or fix directly in the host agent), re-run all checks, and apply the post-fix scope check and **high-risk fix** re-review from [`review.md`](review.md).
3. Prune all temporary task worktrees via Guardrail 4.

**Done when** all review findings pass [`review.md`](review.md) verification and post-fix checks, tests are **green**, and temporary worktrees are pruned via Guardrail 4.

### 4. Hard stop boundary

Stop at the verified local integration branch and deliver Step 5's **outcome-only reply** for user review. Leave the base branch, `git push`, and PRs untouched unless explicitly requested by the user.

**Done when** the **outcome-only reply** is delivered with the base branch and remotes untouched.
