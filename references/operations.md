# Live Control, Maintenance & Recovery

On-demand reference for mid-turn `--backend app-server` control, run/worktree maintenance, sandbox-blocked visual QA, and failure recovery. Run `codex_run.py <subcommand> --help` for exact flags (both `--thread-id` and `--session-id` are accepted on `resume`/`fork`).

## Mid-Turn Control (`--backend app-server`)

Use only when the user asks to check progress, redirect an active turn, or stop early:

- **Inspect progress**: `codex_run.py status`
- **Redirect mid-turn**: `codex_run.py steer --message "..."` (supports `--message-file` and repeatable `--image`)
- **Stop early**: `codex_run.py interrupt` — the `interrupt` command itself returns `0` on success / `1` on failure; the original interrupted `start`/`resume`/`fork` process exits with code `5` while preserving `thread_id` and logs for `resume`.

## Session, Worktree & Archive Maintenance

Run archives and wrapper-managed worktrees default to `~/.cli-pair/runs/codex` and `~/.cli-pair/worktrees/codex` (overridable in precedence order via `--runs-root` / `--worktrees-root`, `CODEX_PAIR_RUNS_ROOT` / `CODEX_PAIR_WORKTREES_ROOT`, `CLI_PAIR_RUNS_ROOT` / `CLI_PAIR_WORKTREES_ROOT`, or `CLI_PAIR_HOME`). Pre-existing legacy `~/.gemini/codex-pair-*` directories are never moved or deleted automatically; pass `CODEX_PAIR_RUNS_ROOT=~/.gemini/codex-pair-runs` to inspect or prune them.

- **List sessions & token usage**: `codex_run.py runs`
- **Audit lingering worktrees**: `codex_run.py worktrees`
- **Clean old finished archives**: `codex_run.py prune` (preview with `--dry-run`; active runs and runs with active managed worktrees are untouched)
- **Live event viewer**: `codex_run.py watch` (zero token cost)

## Sandbox-Blocked Render / Visual QA

When a render step is blocked by the sandbox (e.g., headless Chrome PDF export), keep Codex **headless**: have Codex produce the source artifact, run the render command from the host agent, then `resume --image <png>` to close visual QA.

## Recovery

- **Recursion / self-call guard blocked (exit code `2`)**: hop-1 host self-detection (`CODEX_SHELL` / `CODEX_THREAD_ID`) and `PAIR_CALL_STACK` / `PAIR_MAX_DEPTH` prevent nested Codex calls by default. Stop and obtain explicit user approval before passing `--allow-nested`.
- **Preflight / network failure (exit code `3`)**: check network connectivity and auth first; pass `--no-preflight` only for custom proxy or offline-gateway setups.
- **`locked_by_desktop` (exit code `4`)**: ChatGPT/Codex desktop holds the thread's `active writer` lock. Pause and ask the user to switch away from or close that thread in the desktop app, then retry `resume` on the same `thread_id`.
- **Idle hang (`--idle-timeout`, exit code `1`)**: aborts cleanly after silent seconds while preserving `thread_id` and logs; inspect `stderr.log` and `events.jsonl` before deciding to `resume` or `start` fresh.
