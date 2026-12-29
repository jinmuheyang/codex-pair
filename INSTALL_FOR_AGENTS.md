# Install `codex-pair` (Agent Instructions)

Follow these four steps in order to install and verify the standalone `codex-pair` skill for Codex CLI. Keep existing user skills and legacy runtime directories (`~/.gemini/codex-pair-*`, `~/.claude-pair/*`) untouched unless the user explicitly asks to remove a conflicting skill.

## 1. Detect local environment

Check what is already present before proposing any writes:

- Runtime: `python3` (`>= 3.9`), `git` (optional, for `--worktree`), and the `codex` CLI
- Recommended host skill directories: Antigravity (`~/.gemini/config/skills/codex-pair`), Claude Code (`~/.claude/skills/codex-pair`)
- Existing `codex-pair` or unified `cli-pair` skill directories in those host `skills/` folders

**Done when** every candidate host directory, existing skill conflict, and `codex` CLI availability is known.

## 2. Confirm target host(s) with the user

Present the target host skills path(s) to install `codex-pair` into. If unified `cli-pair` is already installed in that host, note that `cli-pair` already includes `codex` support so both should not stay enabled together. Wait for explicit user confirmation before writing files.

**Done when** the user confirms the exact target host skills path(s).

## 3. Install `codex-pair`

Install into each confirmed host skills directory (`<skill_dir>`):

```bash
git clone https://github.com/jinmuheyang/codex-pair.git <skill_dir>
```

Or use the generic skills CLI if preferred:

```bash
npx skills add jinmuheyang/codex-pair --skill codex-pair
```

**Done when** `<skill_dir>/SKILL.md` and `<skill_dir>/scripts/codex_run.py` exist in every confirmed host directory.

## 4. Verify and report

Run read-only diagnostics and a safe `--dry-run`:

```bash
python3 <skill_dir>/scripts/codex_run.py doctor --json
python3 <skill_dir>/scripts/codex_run.py start --cwd /tmp --dry-run
```

Report a concise summary covering:
1. Installed `<skill_dir>` path(s).
2. Codex CLI readiness, detected version, and `--dry-run` status.
3. Any config warnings, missing binary install hints, or sign-in steps required.

**Done when** `doctor --json` and `--dry-run` outputs have been observed and the concise readiness summary is reported to the user.
