# codex-pair

[![CI](https://github.com/jinmuheyang/cli-pair/actions/workflows/ci.yml/badge.svg)](https://github.com/jinmuheyang/cli-pair/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/jinmuheyang/codex-pair)](https://github.com/jinmuheyang/codex-pair/releases)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B%20stdlib--only-3776ab.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](./LICENSE)

[中文指南 (GUIDE.md)](./GUIDE.md) · [Monorepo 中文说明](https://github.com/jinmuheyang/cli-pair/blob/main/README_zh.md) · [Changelog](https://github.com/jinmuheyang/cli-pair/blob/main/CHANGELOG.md)

Pair your AI coding agent (Antigravity, Claude Code, or any shell-capable host) with local **OpenAI Codex CLI** — zero external dependencies, zero polling.

> **Using more than one CLI?** If you also pair with Claude Code or Antigravity CLI, check out the unified [`cli-pair`](https://github.com/jinmuheyang/cli-pair) skill to manage all three from a single installation.

## What You Can Do

- **Heavy coding & migrations**: Let your host agent explore the codebase and lock down the blueprint, then delegate multi-file edits to Codex and verify the diff and tests.
- **Test-guarded fix loops**: Hand failing tests to Codex and iterate via `resume` until everything passes with assertions intact.
- **Independent read-only code reviews (`standard` or `adversarial`)**: Get a fresh, read-only audit of code or diffs with schema-validated JSON findings and automatic file/line verification.
- **Blind peer collaboration**: Get an unanchored second opinion on architecture, RFCs, or agent rules — both models write independent views first, cross-examine substantive disagreements in at most one follow-up round, and synthesize consensus vs. trade-offs.
- **Isolated parallel Git worktrees**: Run side tracks or multi-wave dependent changes in managed detached worktrees without touching your main working tree until you approve.

## Example Prompts

Once installed, just ask your host agent in natural language:

- *"Lock the interfaces first, then use `codex-pair` to have Codex implement the refactor and verify the diff and tests."*
- *"Use `codex-pair` to run a read-only adversarial review on my current branch diff and verify each finding against the code."*
- *"Do a blind peer review of `AGENTS.md` with Codex — think independently first, cross-examine any disagreements, and summarize the trade-offs."*
- *"Split tasks A and B into parallel `--worktree` Codex runs and show me both diffs before applying."*

## Key Features & Safety Defaults

- **Automatic CLI & config discovery**: Finds `codex` from `PATH`, `/Applications/ChatGPT.app`, `/Applications/Codex.app`, Homebrew, or Windows install paths (or `--codex-bin` / `CODEX_BIN`), and inherits `~/.codex/config.toml` defaults with per-run overrides (`--model`, `--effort`, `--profile`, `-c`, `--image`).
- **Full session lifecycle**: Supports `start`, `resume`, and `fork` (`--thread-id` or `--session-id`), plus optional `--backend app-server` for live mid-turn `status`, `steer` (with optional `--image`), and graceful `interrupt` (exit `5`).
- **Structured receipts & per-run net-delta patches**: Supports `--receipt review`, `--receipt task`, or custom `--output-schema` with JSON Schema validation, file/line grounding checks on reviews, and automatic zero-pollution `<run_dir>/net-delta.patch` + `=== GIT DIFF SUMMARY ===` on write and `--worktree` runs (excludes pre-existing uncommitted edits and writes nothing to `.git/`).
- **Headless & lock-safe by default**: Disables desktop/browser control plugins and MCPs per run so background tasks never hijack your keyboard, mouse, or active browser (opt in with `--allow-desktop`), detects Codex desktop active-writer lock collisions (exit `4`), and blocks accidental self-nesting unless `--allow-nested` is approved.
- **Clean shared state**: Archives and managed worktrees default to `~/.cli-pair/runs/codex` and `~/.cli-pair/worktrees/codex` (overridable via `--runs-root` / `--worktrees-root`, `CODEX_PAIR_*`, `CLI_PAIR_*`, or `CLI_PAIR_HOME`). Existing legacy `~/.gemini/codex-pair-*` directories are never moved or deleted.

## Requirements

- **Python 3.9+** (standard library only; no `pip install` required)
- **OpenAI Codex CLI** installed locally (standalone `codex` or bundled inside `ChatGPT.app` / `Codex.app`) and signed in
- **Git** (optional; required only for `--worktree` workflows)

## Installation

**Ask your agent (fastest):**

> Read `https://raw.githubusercontent.com/jinmuheyang/codex-pair/main/INSTALL_FOR_AGENTS.md` (or local [`INSTALL_FOR_AGENTS.md`](./INSTALL_FOR_AGENTS.md)) and follow its steps to install and verify `codex-pair`.

**Or install directly:**

```bash
# Generic skills installer
npx skills add jinmuheyang/codex-pair --skill codex-pair

# Manual git clone into your host agent's skills directory
git clone https://github.com/jinmuheyang/codex-pair.git ~/.gemini/config/skills/codex-pair  # Antigravity
git clone https://github.com/jinmuheyang/codex-pair.git ~/.claude/skills/codex-pair         # Claude Code
```

Verify CLI discovery, config health, and flags read-only (no live execution, no files created):

```bash
python3 <skill_dir>/scripts/codex_run.py doctor
python3 <skill_dir>/scripts/codex_run.py start --cwd /tmp --dry-run
```

## Manual CLI Quick Reference

Your agent normally invokes these automatically, or you can inspect and manage runs yourself:

```bash
# Read-only health check (add --network for HTTPS preflight, --json for machine output)
python3 <skill_dir>/scripts/codex_run.py doctor

# Watch the latest active run live (0 tokens; Ctrl+C leaves the run alive)
python3 <skill_dir>/scripts/codex_run.py watch

# Check current status, active runs, or managed worktrees
python3 <skill_dir>/scripts/codex_run.py status
python3 <skill_dir>/scripts/codex_run.py runs --active
python3 <skill_dir>/scripts/codex_run.py worktrees --existing-only

# Steer or gracefully interrupt a running --backend app-server task
python3 <skill_dir>/scripts/codex_run.py steer --message "Keep the public API signature unchanged"
python3 <skill_dir>/scripts/codex_run.py interrupt

# Preview pruning run archives older than 14 days (keeping the newest 20)
python3 <skill_dir>/scripts/codex_run.py prune --days 14 --keep 20 --dry-run
```

See [GUIDE.md](./GUIDE.md) for the full usage guide (in Chinese), including detailed scenarios, defaults, troubleshooting, and exit codes.

## Bundle Structure

- [SKILL.md](./SKILL.md) — Core skill definition and workflow
- [INSTALL_FOR_AGENTS.md](./INSTALL_FOR_AGENTS.md) — Agent-driven installation and verification steps
- [GUIDE.md](./GUIDE.md) — Detailed practical usage guide (Chinese)
- [references/](./references/) — Protocol guides (`review.md`, `peer.md`, `worktree.md`, `operations.md`)
- [schemas/](./schemas/) — JSON Schemas for structured `review` and `task` receipts
- [scripts/codex_run.py](./scripts/codex_run.py) — Executable CLI entrypoint (`start`, `resume`, `fork`, `watch`, `status`, `steer`, `interrupt`, `runs`, `worktrees`, `prune`, `doctor`)
- `scripts/pair_core/` & `scripts/providers/codex/` — Self-contained Python stdlib runtime

Built from the [`jinmuheyang/cli-pair`](https://github.com/jinmuheyang/cli-pair) monorepo (where the full test suite and build tooling live).

## License

Licensed under the [Apache License, Version 2.0](./LICENSE). See [NOTICE](./NOTICE) for attribution details.
