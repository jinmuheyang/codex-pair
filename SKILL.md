---
name: codex-pair
description: >-
  Codex CLI delegation and second-model pairing: heavy coding, test-guarded
  fix loops, read-only code/diff review, parallel worktrees, or blind peer
  co-review. Use when targeting Codex.
---

# Codex Pair

## Dispatch Gate

Keep routine codebase exploration and small or ambiguous edits in the host agent. Route to local Codex CLI via `codex_run.py` for:

- **Heavy coding / migrations**: multi-file implementations or mechanical refactors once target files and interfaces are locked in a **blueprint**.
- **Test-guarded fix loops**: driving a failing test suite to **green** with assertions intact.
- **Code / diff review** (`standard` or `adversarial`): independent `read-only` audit of diffs or source files → read [`references/review.md`](references/review.md) before drafting the prompt.
- **Parallel worktree tracks & multi-wave DAGs**: isolated side tasks or dependent wave execution → read [`references/worktree.md`](references/worktree.md) before Step 1.
- **Blind peer collaboration**: equal second-model perspective for joint design, doc/rule co-review, or open-ended trade-offs → read [`references/peer.md`](references/peer.md) before drafting the prompt.

For mid-turn live control (`--backend app-server`: `status` / `steer` / `interrupt`), session/worktree maintenance (`runs` / `worktrees` / `prune` / `watch`), sandbox-blocked render/visual QA, or non-zero exit recovery, read [`references/operations.md`](references/operations.md).

## Thread Isolation

**One task per thread.** Track `task -> thread_id` per active task until Step 5 closes it.

- **`start`** (**fresh thread**): every new task, every independent review or **blind** peer session, and any **tight loop** that stalls or drifts after 2–3 rounds (distill current state into a fresh **blueprint** first).
- **`resume`** (**tight loop** / cross-examination): targeted follow-ups on the same task (1–3 rounds max for fix loops; see [`references/peer.md`](references/peer.md) for peer cross-examination).
- **`fork`**: branch an existing thread to test an alternative approach or fork into `--worktree` while keeping the source thread untouched.

## Workflow

### 1. Lock the setup (host agent)

Inspect target code or source files directly in the host agent first:

- *Coding / fixes* (including `--worktree`): lock a **blueprint** naming target files, interfaces/signatures, edge cases, confirmed constraints, any remaining open assumptions (resolve direction-changing assumptions with the user before dispatching), and exact verification commands. For non-worktree `workspace-write`, run `git status --short` and confirm target files have no conflicting uncommitted user edits (confirm with the user or isolate via `--worktree` if dirty); for `--worktree` or multi-wave work, follow [`references/worktree.md`](references/worktree.md).
- *Code / diff review* or *peer*: follow the branch's loaded reference file.

**Done when** the **blueprint**, verified workspace/worktree plan, and resolved direction-changing assumptions (or the active branch's setup) are locked.

### 2. Write the prompt file

Write a self-contained prompt to the host's scratch directory (e.g., `<Artifact Directory Path>/scratch/<task>_prompt.md` on Antigravity, or `/tmp/codex-pair-prompts/<task>_prompt.md` on Claude Code / other hosts) using **sparse pointers** (exact file paths, line ranges, spec notes, commit SHAs) so Codex reads source files directly. For coding/fix tasks, separate confirmed constraints from open assumptions and instruct Codex to stop and report `blocked` (listing specific questions in `open_issues` when using `--receipt task`) on any undefined constraint that changes direction. Attach local screenshots, mockups, or diagrams via repeatable `--image <file>` when visual context matters.

**Done when** the prompt file is written with the complete **blueprint** (including the `blocked` stop rule for coding/fixes), review scope, or **blind** peer framing via **sparse pointers**.

### 3. Dispatch asynchronously

Resolve `<skill_dir>/scripts/codex_run.py` relative to this skill's installed directory ([codex_run.py](./scripts/codex_run.py); on Windows run `python <skill_dir>/scripts/codex_run.py`). Pass `--cwd <project_or_common_dir>` (plus `--skip-git-repo-check` outside Git repos) so Codex loads the relevant `AGENTS.md`, `README.md`, and config.

```bash
<skill_dir>/scripts/codex_run.py start --cwd /abs/project --prompt-file /abs/prompt.md
<skill_dir>/scripts/codex_run.py resume|fork --cwd /abs/project --thread-id <UUID> --prompt-file /abs/followup.md
```

**Host Dispatch Adapter**:
- **Antigravity**: run via `run_command` with `BypassSandbox: true`, `WaitMsBeforeAsync: 500`, and `NotificationTimeoutSeconds: 600`–`900` (higher for large migrations), then end the turn with no further tool calls.
- **Claude Code / generic shell hosts**: launch asynchronously as a background task (e.g., `Bash` with `run_in_background: true`) with network and `~/.codex` access authorized, and wait passively.

Runtime policy (run `codex_run.py <subcommand> --help` for full flags):
- **Inherit defaults**: leave `--model`, `--effort`, and `--profile` unset to use `~/.codex/config.toml` unless overriding.
- **Explicit approval gates**: obtain explicit user authorization before passing `--mode full-access`, `--trust`, `--watch-terminal`, `--allow-nested`, or `--allow-desktop` (including any `-c` override re-enabling desktop/browser plugins or MCPs — `codex_run.py` runs **headless** by default).
- **Receipts**: pass `--receipt task` (or `--output-schema <file>`) when structured coding receipts help; branch-specific flags live in `review.md` and `peer.md`.
- **Long / hang-prone runs**: pass `--backend app-server` when mid-turn control helps, and `--idle-timeout <sec>` on hang-prone runs.

Send a one-sentence acknowledgment (same for parallel intermediate wakeups), then wait passively for completion. On non-zero exit, mid-turn control, or sandbox-blocked render/visual QA, read [`references/operations.md`](references/operations.md) (inspect `events.jsonl` only on failure).

**Done when** any triggered Explicit approval gates are approved, the background run is launched via the Host Dispatch Adapter, a one-sentence acknowledgment is sent, and the host waits passively (turn ended with no further tool calls or polling loop).

### 4. Verify exhaustively

Treat `report.md` and `receipt.json` as **claims, not proof** (when `--receipt` or `--output-schema` was used, confirm `receipt_valid=true`; on failure inspect `receipt_errors` and `report.md`).

- *Coding / fixes* (including `--worktree`): check `=== GIT DIFF SUMMARY ===`, inspect the full `git diff` (or every changed file outside Git) against every **blueprint** requirement, run verification commands directly with assertions intact, and confirm those checks exercise every new or changed acceptance criterion (record any uncovered gap); follow [`references/worktree.md`](references/worktree.md) for patch apply, Tier 2 merges, and pruning. If gaps remain, enter a **tight loop** via `resume` (or start fresh per Thread Isolation). If Codex returned `blocked`, verify the cited gap and prepare concrete questions for the user.
- *Code / diff review* or *peer*: run the verification procedure in the branch's reference file.

**Done when** every requirement, acceptance criterion, test assertion, or factual claim is verified against actual files/tests (with any coverage gaps recorded), and either all coding checks are **green** or a verified `blocked` state with concrete questions is ready for the user.

### 5. Close & report

Send an **outcome-only reply** covering: what changed (or verified findings / dual-perspective synthesis), key files, independent verification results, and any open decisions or coverage gaps. Keep orchestration metadata (run/prompt/worktree paths, `thread_id`, exit codes, timings, usage) internal unless debugging an error or explicitly asked.

**Done when** the **outcome-only reply** covers changes or verified findings/synthesis, key files, independent verification results, and open decisions/gaps, with internal orchestration metadata omitted.
