# Worktree & Multi-Wave Orchestration

Branch delta for `--worktree` tasks and multi-wave dependent subtasks. All Git inspection, merging, committing, and cleanup stay in the host agent.

## Worktree Guardrails

1. **Forks from committed `HEAD`**: `codex_run.py start|fork --worktree` creates a detached worktree from current Git `HEAD`. Uncommitted working-tree edits in the main repo are invisible to Codex inside it.
2. **Resume by path**: continue inside an existing worktree via `resume --cwd <existing_worktree_path>` (omitting `--worktree`).
3. **Inspect before merge & preserve user edits**: review `=== GIT DIFF SUMMARY ===`, `git -C <worktree_path> status --short`, and `git -C <worktree_path> diff`, plus main-repo `git status` for overlapping edits. Leave worktree changes uncommitted unless Tier 2 integration commits are approved.
4. **Clean up via Git only**: keep worktrees on disk until merge and verification pass (or the user confirms discarding them); audit lingering worktrees with `codex_run.py worktrees --existing-only` and remove them via `git -C <main_repo> worktree remove [--force] <worktree_path>` followed by `git -C <main_repo> worktree prune` (never `rm -rf`).

## Tier 1: Single-Wave Patch (Default)

Use for 1–2 independent or exploratory tracks where main-workspace changes should stay uncommitted.

### 1. Dispatch, verify & pause for approval

1. **Dispatch & verify**: run each track with `--worktree` (optionally `--receipt task`), then inspect every worktree diff and test output directly against its **blueprint**.
2. **Report & pause**: present the verified summary and stop to obtain user confirmation before modifying the main workspace.

**Done when** every worktree diff/test is verified against its **blueprint** and the user either approves applying changes or confirms discarding them.

### 2. Apply & clean up

1. **Clean patch apply** (if approved): pre-check tracked diffs (`git -C <worktree_path> diff`) with `git apply --check`, apply via `git apply --3way` in the main repo, copy only in-scope untracked files (excluding build/cache artifacts), and re-run verification checks in the main workspace.
2. **Cleanup**: prune the temporary worktree via Guardrail 4 once main-workspace verification is **green** (or immediately if the user declined the changes).

**Done when** either approved diffs and untracked files are applied cleanly with **green** main-workspace verification or declined changes are discarded, and the temporary worktree is pruned via Guardrail 4.

## Tier 2: Multi-Wave DAG (Local Integration Branch)

Use for complex specs where later waves depend on earlier waves being present in `HEAD`.

### 1. Plan the DAG & get one upfront approval

Decompose the spec into a task DAG with explicit dependencies and wave **frontiers** (only currently unblocked subtasks). Request **one upfront confirmation** (or accept an explicit user instruction) to create a dedicated local integration branch (e.g., `codex/<task>` off `main`, preserving unrelated uncommitted edits) and run waves automatically on it.

**Done when** the user approves the integration branch and auto-flow (before any wave launches).

### 2. Advance frontier by frontier

For each wave:
1. Dispatch only the unblocked **frontier** concurrently via `--worktree` from the integration branch.
2. Confirm every completed worktree's `base_head` matches the wave's starting integration-branch `HEAD`, inspect its full diff, and verify its acceptance checks before merging.
3. Merge and commit each verified wave onto the local integration branch to advance `HEAD` and unlock the next frontier.

**Done when** every DAG node is verified and committed on the local integration branch.

### 3. Single review pass, consolidated fix & cleanup

1. Run one **fresh** `read-only` review ([`review.md`](review.md)) across the full integration branch diff.
2. Consolidate all verified findings into a single **fresh thread** (or fix directly in the host agent), re-run all checks, confirm no unreviewed out-of-scope edits exist beyond those verified fixes, and run the targeted fix-diff re-review from [`review.md`](review.md) for any **high-risk fixes**.
3. Prune all temporary task worktrees via Guardrail 4.

**Done when** review findings are verified and fixed with no unreviewed out-of-scope edits (and **high-risk fixes** pass fix-diff re-review), all checks are **green**, and temporary worktrees are pruned via Guardrail 4.

### 4. Hard stop boundary

Stop at the verified local integration branch and deliver Step 5's **outcome-only reply** for user review. Leave `main`, `git push`, and PRs untouched unless explicitly requested by the user.

**Done when** the **outcome-only reply** is delivered with `main` and remotes untouched.
