# codex-pair

Host-agnostic skill for pairing any orchestrator agent (Antigravity, Claude Code, or other shell-capable hosts) with local OpenAI Codex CLI (`codex exec` / `resume` / `fork` and `app-server`) across both **Delegation** (heavy coding, test-guarded fix loops, code/diff audits, `--worktree` isolation, two-tier multi-wave workflows) and **Peer Collaboration** (unanchored joint design, doc/rule co-review, and cross-examined second opinions) with zero polling.

## Highlights

- **Dual-mode collaboration**:
  - **Delegation mode**: Host agent handles exploration, architecture, blueprints, verification, and Git merging while dispatching well-specified heavy coding/migrations, test-guarded fix loops, independent or adversarial `read-only` code/diff reviews, and parallel `--worktree` tracks to Codex CLI.
  - **Peer mode**: Treats Codex as an equal second model for joint design, doc/rule co-review, and open-ended trade-offs — using **unanchored framing** (no pre-locked blueprint or conclusion leakage), freeform Markdown output (no bug-audit schema), an automatic max-1-round `resume` cross-examination when substantive divergences appear, and transparent consensus/divergence synthesis.
- **Auto CLI discovery & flexible config**: Finds `codex` from `--codex-bin`, `CODEX_BIN`, `PATH`, `/Applications/ChatGPT.app`, `/Applications/Codex.app`, Homebrew, or Windows install paths; inherits `~/.codex/config.toml` defaults (with a pure-stdlib TOML parser fallback for Python 3.9/3.10) while supporting `--model`, `--effort`, `--profile`, repeatable `-c/--config` overrides (with profile/override-aware network preflight), opt-in `--trust`, and multimodal `--image` attachments.
- **Dual execution backends (`exec` & `app-server`) + wrapper-managed `--worktree` + `fork`**: Defaults to zero-polling `codex exec` (`start` / `resume` / `fork`; accepts both `--thread-id` and `--session-id` alias on `resume`/`fork`), and optionally runs over `codex app-server --stdio` with a local atomic control channel for live mid-turn `status`, `steer` (with optional `--image`), and `interrupt`. Wrapper-managed detached Git worktrees (`~/.cli-pair/worktrees/codex/`) work across **both** `exec` and `app-server` with zero concurrent path ambiguity, plus optional `--idle-timeout` silence hang protection.
- **Schema-validated JSON receipts, review grounding & automatic diff summaries**: Supports `--receipt review` (code/diff audits) / `--receipt task` (or custom `--output-schema`) with stdlib JSON Schema validation (`receipt_valid` + `receipt_errors`), runs a zero-token file/line grounding pre-check on review findings (`grounding_warnings`), and prints an automatic `=== GIT DIFF SUMMARY ===` on write/worktree runs.
- **Quiet, lock-safe & headless-isolated**: Disables configured desktop GUI / browser-control plugins and MCPs (`cua_repl`, `node_repl`, `browser`, `chrome`, `chrome-internal`, `chrome-dev`, `computer-use`, `unified-computer-use`, `record-and-replay`) per run by default (opt-in `--allow-desktop`) so background runs never hijack keyboard/mouse or foreground Chrome; keeps `watch` terminal popups opt-in (`--watch-terminal`), exposes `runs` (with normalized token usage), `worktrees` (lingering/dirty worktree audit), and `prune` for managing concurrent/archived runs, and detects desktop `active writer` lock collisions (`exit code 4`) during `resume` loops.
- **Two-tier worktree orchestration**: Supports lightweight Tier 1 uncommitted worktree patches and Tier 2 DAG-scheduled multi-wave execution on a dedicated local integration branch.
- **Clean user-facing reporting**: Focuses final replies on code changes, verified findings, dual-perspective synthesis, and decisions needed from the user while keeping low-level orchestration metadata out of the way.

## Requirements

- **Python 3.9+** (standard library only; no third-party pip packages required)
- **OpenAI Codex CLI** installed locally (standalone `codex` or bundled inside `ChatGPT.app` / `Codex.app`) and signed in
- **Git** (required only when using `--worktree` or Tier 2 branch orchestration)

## Installation

Clone this repository directly into your host's skills directory (or symlink from a shared clone):

```bash
# Antigravity
git clone https://github.com/jinmuheyang/codex-pair.git ~/.gemini/config/skills/codex-pair

# Claude Code
git clone https://github.com/jinmuheyang/codex-pair.git ~/.claude/skills/codex-pair
```

Run archives and managed worktrees default to `~/.cli-pair/runs/codex` and `~/.cli-pair/worktrees/codex` (shared seamlessly with the unified `cli-pair` bundle). Override via CLI flags (`--runs-root` / `--worktrees-root`), provider env vars (`CODEX_PAIR_RUNS_ROOT` / `CODEX_PAIR_WORKTREES_ROOT`), unified env vars (`CLI_PAIR_RUNS_ROOT` / `CLI_PAIR_WORKTREES_ROOT`), or `CLI_PAIR_HOME`. Pre-existing legacy `~/.gemini/codex-pair-*` directories are never moved or deleted automatically. Built-in hop-1 host self-detection (`CODEX_SHELL` / `CODEX_THREAD_ID`) and `PAIR_CALL_STACK` guard block accidental Codex-in-Codex nesting unless `--allow-nested` is passed explicitly.

Verify CLI discovery and flags with a dry run, and run the offline unit test suite:

```bash
<skill_dir>/scripts/codex_run.py start --cwd /tmp --dry-run
python3 -m unittest discover -s <skill_dir>/tests -v
```

## Repository Structure

- [SKILL.md](./SKILL.md) — Core skill definition, dual-mode dispatch gate, thread isolation, and zero-polling workflow
- [references/peer.md](./references/peer.md) — Progressive-disclosure reference for blind peer collaboration (persisted independent draft, optional 1-round cross-examination, consensus/divergence synthesis)
- [references/review.md](./references/review.md) — Progressive-disclosure reference for standard & adversarial `read-only` code/diff reviews and finding verification
- [references/worktree.md](./references/worktree.md) — Progressive-disclosure reference for `--worktree` guardrails and Tier 1 / Tier 2 multi-wave DAG orchestration
- [references/operations.md](./references/operations.md) — Progressive-disclosure reference for `app-server` live control (`status`/`steer`/`interrupt`), run/worktree maintenance (`runs`/`worktrees`/`prune`), and lock/timeout recovery
- [schemas/review-receipt.json](./schemas/review-receipt.json) — Strict JSON Schema for structured code review receipts (with `confidence` and `end_line`)
- [schemas/task-receipt.json](./schemas/task-receipt.json) — Strict JSON Schema for structured coding/fix task receipts
- [GUIDE.md](./GUIDE.md) — Practical usage guide (scenarios, defaults, pitfalls, and terminal quick reference in Chinese)
- [scripts/codex_run.py](./scripts/codex_run.py) — Thin executable CLI entrypoint (`start`, `resume`, `fork`, `watch`, `status`, `steer`, `interrupt`, `runs`, `worktrees`, `prune`)
- [scripts/pair_core/](./scripts/pair_core/) — Shared stdlib-only core library (`contract.py`, `common.py`, `git_ops.py`, `receipts.py`, `ops.py`, `watch.py`)
- [scripts/providers/codex/](./scripts/providers/codex/) — Codex provider adapter (`adapter.py`, `config.py`, `events.py`, `exec_backend.py`, `app_server.py`, `runner.py`)
