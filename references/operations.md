# Live Control, Maintenance & Recovery

On-demand reference for mid-turn `--backend app-server` control, run/worktree maintenance, and lock recovery. Run `codex_run.py <subcommand> --help` for exact flags.

## Mid-Turn Control (`--backend app-server`)

Use only when the user asks to check progress, redirect an active turn, or stop early:

- **Inspect progress**: `codex_run.py status`
- **Redirect mid-turn**: `codex_run.py steer --message "..."` (supports `--message-file` and repeatable `--image`)
- **Stop early**: `codex_run.py interrupt` — sends a `turn/interrupt` request (the `interrupt` command itself returns `0` on success / `1` on failure; the original interrupted `start`/`resume`/`fork` process exits with code `5` while preserving `thread_id` and logs for `resume`).

## Session, Worktree & Archive Maintenance

- **List sessions & token usage**: `codex_run.py runs` (`--active`, `--json`)
- **Audit lingering worktrees**: `codex_run.py worktrees` (`--existing-only`, `--dirty-only`, `--json`)
- **Clean old finished archives**: `codex_run.py prune --days 14 --keep 20` (preview with `--dry-run`; active runs are untouched)

## Recovery

- **`locked_by_desktop` (exit code `4`)**: ChatGPT/Codex desktop holds the thread's `active writer` lock. Pause and ask the user to switch away from or close that thread in the desktop app, then retry `resume` on the same `thread_id`.
- **Idle hang (`--idle-timeout`)**: aborts cleanly after silent seconds while preserving `thread_id` and logs; inspect `stderr` / `events.jsonl` before deciding to `resume` or `start` fresh.
