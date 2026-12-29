---
name: codex-pair
description: >-
  Delegate to local Codex CLI: heavy coding, test-guarded fix loops, read-only code/diff reviews (standard or adversarial), blind peer collaboration, or parallel worktrees.
---

# Codex Pair

## Dispatch Gate

Keep routine codebase exploration and small or ambiguous edits in the host agent. Route to local Codex CLI via `codex_run.py` for:

- **Heavy coding / migrations**: multi-file implementations or mechanical refactors once target files and interfaces are locked in a **blueprint**.
- **Test-guarded fix loops**: driving a failing test suite to **green** with assertions intact.
- **Code / diff review** (`standard` or `adversarial`): independent `read-only` audit of diffs or source files → read [`references/review.md`](references/review.md) before Step 1.
- **Parallel worktree tracks & multi-wave DAGs**: isolated side tasks or dependent wave execution → read [`references/worktree.md`](references/worktree.md) before Step 1.
- **Blind peer collaboration**: equal second-model perspective for joint design, doc/rule co-review, or open-ended trade-offs → read [`references/peer.md`](references/peer.md) before Step 1.

For standalone maintenance (`runs`, `worktrees`, `prune`), live `status`/`steer`/`interrupt`, sandbox-blocked visual QA, or failure recovery, skip Steps 1–5 and read [`references/operations.md`](references/operations.md).

## Thread Isolation

**One task per thread.**

- **`start`** (**fresh thread**): every new task, every independent review or **blind** peer run, and any **tight loop** that stalls or drifts after 2–3 rounds (distill verified state into a fresh **blueprint** first).
- **`resume`** (**tight loop** / cross-examination): targeted follow-ups on the same task (1–3 rounds max for fix loops; see [`references/peer.md`](references/peer.md) for peer cross-examination).
- **`fork`**: branch an existing thread to test an alternative approach or fork into `--worktree` while keeping the source thread untouched.

## Workflow

### 1. Lock the setup (host agent)

Inspect target code or source files directly in the host agent first:

- *Coding / fixes*: lock a **blueprint** naming target files, interfaces/signatures, edge cases, confirmed constraints, open assumptions (resolve direction-changing assumptions with the user before dispatching), and exact verification commands. For non-worktree `workspace-write`, run `git status --short` and confirm target files have no conflicting uncommitted user edits (confirm with the user or isolate via `--worktree` if dirty); for `--worktree` / multi-wave tracks, follow [`references/worktree.md`](references/worktree.md).
- *Code / diff review* or *peer*: follow the branch's loaded reference file.

**Done when** the **blueprint**, verified workspace/worktree plan, and resolved direction-changing assumptions (or the active branch's setup) are locked.

### 2. Write the prompt file

Write a self-contained prompt to your host scratch directory (or `/tmp/codex-pair-prompts/<task>_prompt.md`) using **sparse pointers** (exact file paths, line ranges, spec notes, commit SHAs) so Codex reads source files directly. For coding/fix tasks, separate confirmed constraints from open assumptions and instruct Codex to stop and report `blocked` (listing specific questions in `open_issues` when using `--receipt task`) on any undefined constraint that changes direction.

**Done when** the prompt file is written with the complete **blueprint** (including the `blocked` stop rule for coding/fixes), review scope, or **blind** peer framing via **sparse pointers**.

### 3. Dispatch asynchronously

Resolve `<skill_dir>/scripts/codex_run.py` relative to this skill's installed directory ([codex_run.py](./scripts/codex_run.py); on Windows run `python <skill_dir>/scripts/codex_run.py`). Pass `--cwd <project_or_common_dir>` (plus `--skip-git-repo-check` outside Git repos) so Codex loads the relevant `AGENTS.md`, `README.md`, and config.

```bash
<skill_dir>/scripts/codex_run.py start --cwd /abs/project --prompt-file /abs/prompt.md
<skill_dir>/scripts/codex_run.py <resume|fork> --cwd /abs/project --thread-id <UUID> --prompt-file /abs/followup.md
```

**Host Dispatch Adapter**:
- **Antigravity**: run via `run_command` with `BypassSandbox: true`, `WaitMsBeforeAsync: 500`, and `NotificationTimeoutSeconds: 600`–`900` (higher for large migrations).
- **Claude Code / generic shell hosts**: launch asynchronously as a background task (e.g., `Bash` with `run_in_background: true`) with network and `~/.codex` access authorized.

Runtime policy (run `codex_run.py <subcommand> --help` for full flags):
- **Inherit defaults**: leave `--model`, `--effort`, and `--profile` unset to inherit `~/.codex/config.toml` unless overriding.
- **Explicit approval gates**: obtain explicit user authorization before passing `--mode full-access`, `--trust`, `--watch-terminal`, `--allow-nested`, or `--allow-desktop` (including any `-c` override re-enabling desktop/browser plugins or MCPs — `codex_run.py` runs **headless** by default).
- **Visual & receipt flags**: attach local screenshots, mockups, or diagrams via repeatable `--image <file>` when visual context matters; pass `--receipt task` for multi-file or worktree tasks needing structured status/`open_issues` (or `--output-schema <file>` for custom JSON; review and peer branches set their own flags).
- **Execution & control**: default backend is `exec`; pass `--backend app-server` at launch when mid-turn `steer`/`interrupt` is needed, and `--idle-timeout <sec>` on hang-prone runs.

Send a one-sentence acknowledgment (same for parallel intermediate wakeups), then **end the turn with zero further tool calls** to await completion (if the user asks to check, steer, or stop an active run, read [`references/operations.md`](references/operations.md)).

**Done when** triggered approval gates are approved, the background run is launched via the Host Dispatch Adapter, a one-sentence acknowledgment is sent, and the turn ends with zero further tool calls.

### 4. Verify exhaustively

Once the run finishes: on non-zero exit or sandbox-blocked render/visual QA, read [`references/operations.md`](references/operations.md) for triage and recovery. Treat `report.md` and `receipt.json` as **claims, not proof**; when `--receipt` or `--output-schema` was used, confirm `receipt_valid=true` (on `receipt_valid=false`, inspect `receipt_errors` and `report.md`).

- *Coding / fixes*: check `=== GIT DIFF SUMMARY ===` (and `<run_dir>/net-delta.patch` when isolating this run's net changes on a dirty workspace), inspect the full `git diff` (or every changed file outside Git) against every **blueprint** requirement, run verification commands directly with assertions intact, and confirm those checks exercise every new or changed acceptance criterion (record any uncovered gap); apply, merge, and prune `--worktree` tracks via [`references/worktree.md`](references/worktree.md). If gaps remain, enter a **tight loop** via `resume` (or start fresh per Thread Isolation). If Codex returned `blocked`, verify the cited gap and prepare concrete questions for the user.
- *Code / diff review* or *peer*: run the verification procedure in the branch's reference file.

**Done when** any non-zero exit, soft-denial, or receipt error is triaged, and either coding/fix checks are **green** (with every **blueprint** requirement verified and any coverage gap recorded), a verified `blocked` state with concrete questions is ready, or the active `review`/`peer` verification checklist is complete.

### 5. Report outcome

Send an **outcome-only reply** covering: (1) what changed (or verified findings / dual-perspective synthesis), (2) key files, (3) independent verification results, and (4) any open decisions or coverage gaps. Keep orchestration metadata (run/prompt/worktree paths, `thread_id`, exit codes, timings, usage) internal unless debugging an error or explicitly asked.

**Done when** the **outcome-only reply** covers all four items (using the active branch's Step 5 layout when applicable) with internal orchestration metadata omitted unless debugging or requested.
