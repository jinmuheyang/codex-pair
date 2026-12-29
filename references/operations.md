# Live Control, Maintenance & Recovery

On-demand reference for live inspection/control, run/worktree maintenance, sandbox-blocked visual QA, and failure recovery. Run `codex_run.py <subcommand> --help` for full flags (both `--thread-id` and `--session-id` are accepted on `resume`/`fork`).

## Live Inspection & Mid-Turn Control

Use only when the user asks to check progress, redirect an active turn, or stop early:

- **Inspect progress** (works on `exec`, `app-server`, and completed runs): runs emit bounded live progress to `stderr` by default (`--progress compact|full|off`, env `CLI_PAIR_PROGRESS`) so host terminal panels stay live without truncating the final report; run `codex_run.py status` or `codex_run.py watch --no-follow` for snapshots (live `watch` blocks, so reserve interactive tailing for the user's terminal or approved cross-platform `--watch-terminal`).
- **Redirect mid-turn** (requires `--backend app-server` at launch): `codex_run.py steer --message "..."` (supports `--message-file` and repeatable `--image`).
- **Stop early** (requires `--backend app-server` at launch): `codex_run.py interrupt` — the interrupted run exits `5` while preserving `thread_id` and logs for `resume`.

## Session, Worktree & Archive Maintenance

State defaults to `~/.cli-pair/{runs,worktrees}/codex`; see `codex_run.py <subcommand> --help` for path/env overrides (legacy `~/.gemini/codex-pair-*` directories are never touched automatically).

- **Diagnose environment & config (read-only)**: `codex_run.py doctor [--network] [--json]`
- **List sessions & token usage**: `codex_run.py runs`
- **Audit lingering worktrees**: `codex_run.py worktrees --existing-only` (remove via `worktree.md` Guardrail 4)
- **Clean old finished archives**: `codex_run.py prune --dry-run` (active runs and runs with active managed worktrees are untouched)

## Sandbox-Blocked Render / Visual QA

When a render step is blocked by the sandbox (e.g., headless Chrome PDF export), keep Codex **headless**: have Codex produce the source artifact, run the render command from the host agent, then run `codex_run.py resume --cwd <project> --thread-id <UUID> --image <png> --prompt-file <file>` to close visual QA.

## Recovery

- **Exit `1` (error, `timeout`, or `idle_timeout`)**: inspect `stderr.log` and `events.jsonl` in the run directory; `resume` with the preserved `thread_id` (re-pass `--mode read-only` if the original run was read-only) or distill verified progress into a fresh `start`.
- **Exit `2` (usage/config error or recursion guard — no `run_dir` created)**: check stderr. If blocked by hop-1 self-detection (`CODEX_SHELL` / `CODEX_THREAD_ID`) or `PAIR_CALL_STACK` / `PAIR_MAX_DEPTH`, stop and obtain explicit user approval before passing `--allow-nested`.
- **Exit `3` (preflight / network error)**: preflight failures exit before creating a `run_dir`; check network connectivity and auth first, and pass `--no-preflight` only for custom proxy or offline-gateway setups.
- **Exit `4` (`locked_by_desktop`)**: ChatGPT/Codex desktop holds the thread's active writer lock. Ask the user to switch away from or close that thread in the desktop app, then retry `resume` on the same `thread_id`.
- **Exit `5` (`interrupted`)**: graceful interrupt; `thread_id` and logs are intact for `resume` (re-pass `--mode read-only` if the original run was read-only).
