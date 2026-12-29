"""Codex CLI provider adapter: capabilities, CLI parser, ops hook, and main dispatcher."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from pair_core.common import (
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_MAX_INLINE_BYTES,
    DEFAULT_MODE,
    DEFAULT_TIMEOUT_SECONDS,
    _read_json_safe,
    build_child_env,
    check_recursion_guard,
    configure_utf8_stdio,
    find_latest_run_dir,
    load_prompt,
    receipt_presets,
    resolve_images,
    resolve_provider_runs_root,
    resolve_provider_worktrees_root,
    resolve_schemas_dir,
    truncate_utf8_bytes,
)
from pair_core.contract import ExitCode, ProviderCapabilities
from pair_core.doctor import ProviderDoctorConfig, run_doctor
from pair_core.git_ops import (
    GitNetDeltaTracker,
    create_managed_worktree,
    format_git_diff_summary,
    format_net_delta_summary,
    inspect_tracked_worktrees,
    remove_managed_worktree,
    summarize_git_diff,
)
from pair_core.ops import (
    ProviderOpsConfig,
    collect_run_summary,
    run_interrupt,
    run_prune,
    run_runs,
    run_status,
    run_steer,
    run_worktrees,
)
from pair_core.receipts import (
    ground_review_findings,
    parse_json_payload,
    resolve_output_schema,
    validate_json_schema,
)

from .config import (
    CANDIDATE_CODEX_BINS,
    DEFAULT_BACKEND,
    HEADLESS_BLOCKED_MCP_SERVERS,
    HEADLESS_BLOCKED_PLUGIN_NAMES,
    PROVIDER,
    find_codex_bin,
    inspect_config,
    is_active_writer_locked,
    parse_toml_text,
    preflight_network_check,
    resolve_headless_desktop_overrides,
    resolve_preflight_targets,
    validate_config_overrides,
)
from .events import (
    extract_last_message_from_events,
    extract_thread_id,
    format_event_line,
    normalize_usage_totals,
    run_watch,
)
from .exec_backend import build_command
from .runner import run_codex, run_execution

CAPABILITIES = ProviderCapabilities(
    name=PROVIDER,
    display_name="Codex",
    session_noun="thread",
    wrapper_session_flag="--thread-id",
    wrapper_session_aliases=("--session-id",),
    cli_resume_flag="exec resume",
    default_backend=DEFAULT_BACKEND,
    supported_backends=("exec", "app-server"),
    supports_fork=True,
    supports_mid_turn_steer=True,
    supports_interrupt=True,
    supports_native_ephemeral=True,
    entrypoint_name="codex_run.py",
    steerable_backend="app-server",
)

__all__ = [
    "CANDIDATE_CODEX_BINS",
    "CAPABILITIES",
    "DEFAULT_BACKEND",
    "DEFAULT_IDLE_TIMEOUT_SECONDS",
    "DEFAULT_MAX_INLINE_BYTES",
    "DEFAULT_MODE",
    "DEFAULT_TIMEOUT_SECONDS",
    "GitNetDeltaTracker",
    "HEADLESS_BLOCKED_MCP_SERVERS",
    "HEADLESS_BLOCKED_PLUGIN_NAMES",
    "PROVIDER",
    "_read_json_safe",
    "build_child_env",
    "build_command",
    "build_parser",
    "check_recursion_guard",
    "collect_run_summary",
    "create_managed_worktree",
    "extract_last_message_from_events",
    "extract_thread_id",
    "find_codex_bin",
    "find_latest_run_dir",
    "format_event_line",
    "format_git_diff_summary",
    "format_net_delta_summary",
    "get_doctor_config",
    "get_ops_config",
    "ground_review_findings",
    "inspect_config",
    "inspect_tracked_worktrees",
    "is_active_writer_locked",
    "load_prompt",
    "main",
    "normalize_usage_totals",
    "parse_args",
    "parse_json_payload",
    "parse_toml_text",
    "preflight_network_check",
    "receipt_presets",
    "remove_managed_worktree",
    "resolve_headless_desktop_overrides",
    "resolve_images",
    "resolve_output_schema",
    "resolve_preflight_targets",
    "resolve_provider_runs_root",
    "resolve_provider_worktrees_root",
    "resolve_schemas_dir",
    "run_codex",
    "run_execution",
    "run_interrupt",
    "run_prune",
    "run_runs",
    "run_status",
    "run_steer",
    "run_watch",
    "run_worktrees",
    "summarize_git_diff",
    "truncate_utf8_bytes",
    "validate_config_overrides",
    "validate_json_schema",
]


def get_ops_config() -> ProviderOpsConfig:
    """Return shared `pair_core.ops` configuration for Codex."""
    return ProviderOpsConfig(
        provider=PROVIDER,
        display_name=CAPABILITIES.display_name,
        entrypoint_name=CAPABILITIES.entrypoint_name,
        default_backend=CAPABILITIES.default_backend,
        steerable_backend=CAPABILITIES.steerable_backend,
        supports_mid_turn_steer=CAPABILITIES.supports_mid_turn_steer,
        supports_interrupt=CAPABILITIES.supports_interrupt,
        session_key="thread_id",
        source_session_key="source_thread_id",
        extract_session_id=extract_thread_id,
        format_event_line=format_event_line,
        normalize_usage_totals=normalize_usage_totals,
    )


def get_doctor_config() -> ProviderDoctorConfig:
    """Return shared `pair_core.doctor` configuration for Codex."""
    return ProviderDoctorConfig(
        provider=PROVIDER,
        display_name=CAPABILITIES.display_name,
        cli_name="codex",
        bin_flag="--codex-bin",
        find_bin=find_codex_bin,
        preflight_network=preflight_network_check,
        inspect_config=inspect_config,
        install_hint=(
            "Install OpenAI Codex CLI (e.g. `npm i -g @openai/codex` or ChatGPT/Codex desktop app), "
            "or pass --codex-bin / set CODEX_BIN."
        ),
    )


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Run local Codex CLI non-interactively with zero polling.",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)
    receipt_choices = tuple(sorted(receipt_presets().keys()))

    def add_common(sub: argparse.ArgumentParser, *, allow_worktree: bool) -> None:
        sub.add_argument("--cwd", default=os.getcwd(), help="Project root working directory for Codex.")
        sub.add_argument("--prompt", default=None, help="Prompt string (or '-' for stdin).")
        sub.add_argument("--prompt-file", default=None, help="Path to UTF-8 markdown/text file containing prompt.")
        sub.add_argument(
            "--backend",
            choices=("exec", "app-server"),
            default=DEFAULT_BACKEND,
            help=(
                "'exec' (default) uses `codex exec`; "
                "'app-server' uses `codex app-server --stdio` for live mid-turn status/steer/interrupt."
            ),
        )
        sub.add_argument(
            "--mode",
            choices=("workspace-write", "read-only", "full-access"),
            default=DEFAULT_MODE,
            help=(
                "'workspace-write' (default) restricts writes to workspace; "
                "'read-only' enforces read-only sandbox; "
                "'full-access' bypasses approvals and sandbox (use only when explicitly needed)."
            ),
        )
        sub.add_argument(
            "--model",
            default=None,
            help="Codex model slug (defaults to ~/.codex/config.toml).",
        )
        sub.add_argument(
            "--effort",
            default=None,
            help="Reasoning effort (defaults to ~/.codex/config.toml).",
        )
        sub.add_argument(
            "--profile",
            default=None,
            help="Codex config profile name (-p <profile>, loads $CODEX_HOME/<name>.config.toml or [profiles.<name>]).",
        )
        sub.add_argument(
            "-c",
            "--config",
            action="append",
            default=[],
            help="Override a Codex config key=value (repeatable, passed through as -c key=value).",
        )
        sub.add_argument(
            "-i",
            "--image",
            action="append",
            default=[],
            help="Attach local image file(s) to the prompt (repeatable; supported by exec & app-server).",
        )
        sub.add_argument(
            "--codex-bin",
            default=None,
            help="Explicit path to codex CLI binary (defaults to PATH / ChatGPT.app bundle discovery).",
        )
        if allow_worktree:
            sub.add_argument(
                "--worktree",
                action="store_true",
                help="Run Codex in a new wrapper-managed detached Git worktree (supported by both exec & app-server).",
            )
            sub.add_argument(
                "--worktrees-root",
                default=None,
                help=(
                    "Root directory for wrapper-managed worktrees "
                    "(defaults to CODEX_PAIR_WORKTREES_ROOT / CLI_PAIR_WORKTREES_ROOT / "
                    "CLI_PAIR_HOME / ~/.cli-pair/worktrees/codex)."
                ),
            )
        else:
            sub.add_argument("--worktree", action="store_true", help=argparse.SUPPRESS)
            sub.add_argument("--worktrees-root", default=None, help=argparse.SUPPRESS)
        sub.add_argument(
            "--skip-git-repo-check",
            action="store_true",
            help="Allow running Codex outside a Git repository.",
        )
        sub.add_argument(
            "--trust",
            action="store_true",
            help="Opt-in: pass --trust to `codex exec` to persist project trust for project-local .codex config/MCP.",
        )
        sub.add_argument(
            "--allow-desktop",
            action="store_true",
            help=(
                "Opt-in: allow Codex to inherit desktop GUI / browser-control plugins and MCP servers "
                "(disabled by default for headless isolation)."
            ),
        )
        sub.add_argument(
            "--allow-nested",
            action="store_true",
            help="Opt-in: bypass PAIR_CALL_STACK / PAIR_MAX_DEPTH recursion guard.",
        )
        sub.add_argument(
            "--ephemeral",
            action="store_true",
            help="Run without persisting Codex session files to disk.",
        )
        sub.add_argument(
            "--receipt",
            choices=receipt_choices,
            default=None,
            help="Use a bundled structured JSON receipt schema ('review' or 'task') and save validated receipt.json.",
        )
        sub.add_argument(
            "--output-schema",
            default=None,
            help="Path to a custom JSON Schema file for structured final output (validated and saved as receipt.json).",
        )
        sub.add_argument(
            "--dry-run",
            action="store_true",
            help="Print resolved binary and command without executing or creating run directories/worktrees.",
        )
        sub.add_argument(
            "--no-preflight",
            action="store_true",
            help="Skip preflight HTTPS network check before launching codex.",
        )
        sub.add_argument(
            "--watch-terminal",
            action="store_true",
            help="Auto-open a local terminal window (macOS Terminal / Windows Terminal / Linux terminal) to watch live progress (disabled by default).",
        )
        sub.add_argument(
            "--progress",
            choices=["compact", "full", "off"],
            default=None,
            help="Live progress stream on stderr for host terminal panels ('compact' default, 'full', or 'off'; env: CLI_PAIR_PROGRESS).",
        )
        sub.add_argument(
            "--timeout",
            type=int,
            default=DEFAULT_TIMEOUT_SECONDS,
            help=f"Wall-clock timeout in seconds (0 = unlimited; default: {DEFAULT_TIMEOUT_SECONDS}).",
        )
        sub.add_argument(
            "--idle-timeout",
            type=float,
            default=DEFAULT_IDLE_TIMEOUT_SECONDS,
            help="Abort if no events or stderr output arrive for N seconds (0 = disabled; default: 0).",
        )
        sub.add_argument("--run-dir", default=None, help="Directory to store run logs and report.")
        sub.add_argument(
            "--runs-root",
            default=None,
            help=(
                "Root directory for Codex run archives "
                "(defaults to CODEX_PAIR_RUNS_ROOT / CLI_PAIR_RUNS_ROOT / "
                "CLI_PAIR_HOME / ~/.cli-pair/runs/codex)."
            ),
        )
        sub.add_argument(
            "--max-inline-bytes",
            type=int,
            default=DEFAULT_MAX_INLINE_BYTES,
            help=f"Safety cap for stdout report bytes (0 = no cap; default: {DEFAULT_MAX_INLINE_BYTES}).",
        )

    p_start = subparsers.add_parser("start", help="Start a new Codex session.")
    add_common(p_start, allow_worktree=True)
    p_start.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional writable directory alongside primary workspace (repeatable; start only).",
    )

    p_resume = subparsers.add_parser("resume", help="Resume an existing Codex session by thread_id.")
    add_common(p_resume, allow_worktree=False)
    p_resume.add_argument(
        "--thread-id",
        "--session-id",
        dest="thread_id",
        required=True,
        help="Codex thread/session UUID to resume (alias: --session-id).",
    )

    p_fork = subparsers.add_parser("fork", help="Fork an existing Codex session into a new thread.")
    add_common(p_fork, allow_worktree=True)
    p_fork.add_argument(
        "--thread-id",
        "--session-id",
        dest="thread_id",
        required=True,
        help="Source Codex thread/session UUID to fork from (alias: --session-id).",
    )

    runs_root_help = (
        "Root directory of Codex runs "
        "(defaults to CODEX_PAIR_RUNS_ROOT / CLI_PAIR_RUNS_ROOT / CLI_PAIR_HOME / ~/.cli-pair/runs/codex)."
    )

    p_watch = subparsers.add_parser("watch", help="Watch real-time Codex run progress in terminal (0 token cost).")
    p_watch.add_argument(
        "--run-dir",
        default=None,
        help="Specific run directory to watch (defaults to latest under --runs-root).",
    )
    p_watch.add_argument("--runs-root", default=None, help=runs_root_help)
    p_watch.add_argument(
        "--no-follow",
        action="store_true",
        help="Replay existing events and exit immediately without tailing.",
    )
    p_watch.add_argument(
        "--heartbeat",
        type=int,
        default=15,
        help="Seconds between idle heartbeat lines while running (0 disables; default: 15).",
    )

    p_status = subparsers.add_parser("status", help="Inspect compact status of a running or completed run.")
    p_status.add_argument("--run-dir", default=None, help="Specific run directory (defaults to latest).")
    p_status.add_argument("--runs-root", default=None, help=runs_root_help)
    p_status.add_argument("--json", action="store_true", help="Output status as JSON.")

    p_steer = subparsers.add_parser(
        "steer",
        help="Inject mid-turn steering instructions into a running --backend app-server session.",
    )
    p_steer.add_argument("--run-dir", default=None, help="Target run directory (defaults to latest steerable run).")
    p_steer.add_argument("--runs-root", default=None, help=runs_root_help)
    p_steer.add_argument("--message", default=None, help="Steering instruction text (or '-' for stdin).")
    p_steer.add_argument("--message-file", default=None, help="Path to UTF-8 file containing steering instruction.")
    p_steer.add_argument(
        "-i",
        "--image",
        action="append",
        default=[],
        help="Attach local image file(s) to the steering message (repeatable).",
    )

    p_interrupt = subparsers.add_parser(
        "interrupt",
        help="Gracefully interrupt a running --backend app-server turn while preserving thread and logs.",
    )
    p_interrupt.add_argument(
        "--run-dir",
        default=None,
        help="Target run directory (defaults to latest steerable run).",
    )
    p_interrupt.add_argument("--runs-root", default=None, help=runs_root_help)

    p_runs = subparsers.add_parser("runs", help="List active and recent Codex runs.")
    p_runs.add_argument("--runs-root", default=None, help=runs_root_help)
    p_runs.add_argument("--limit", type=int, default=20, help="Maximum runs to display (0 = all; default: 20).")
    p_runs.add_argument("--active", action="store_true", help="Show only currently running sessions.")
    p_runs.add_argument("--json", action="store_true", help="Output run list as JSON.")

    p_worktrees = subparsers.add_parser("worktrees", help="Audit tracked Git worktrees across runs.")
    p_worktrees.add_argument("--runs-root", default=None, help=runs_root_help)
    p_worktrees.add_argument(
        "--existing-only",
        action="store_true",
        help="Show only worktrees that still exist on disk or remain registered in Git.",
    )
    p_worktrees.add_argument(
        "--dirty-only",
        action="store_true",
        help="Show only worktrees with uncommitted changes or HEAD movement.",
    )
    p_worktrees.add_argument("--json", action="store_true", help="Output worktree audit as JSON.")

    p_prune = subparsers.add_parser("prune", help="Delete old finished/orphaned run archive directories.")
    p_prune.add_argument("--runs-root", default=None, help=runs_root_help)
    p_prune.add_argument("--days", type=float, default=14.0, help="Remove finished runs older than N days (default: 14).")
    p_prune.add_argument("--keep", type=int, default=20, help="Always keep at least the N newest runs (default: 20).")
    p_prune.add_argument("--dry-run", action="store_true", help="Preview runs to prune without deleting.")

    p_doctor = subparsers.add_parser(
        "doctor",
        help="Read-only check of Codex CLI binary, config, state roots, and optional network reachability.",
    )
    p_doctor.add_argument(
        "--codex-bin",
        default=None,
        help="Explicit path to codex CLI binary (defaults to CODEX_BIN / PATH / standard locations).",
    )
    p_doctor.add_argument("--network", action="store_true", help="Also run read-only HTTPS preflight check.")
    p_doctor.add_argument("--json", action="store_true", help="Output diagnostics as JSON.")

    return parser


def parse_args(argv: list[str], *, prog: str | None = None) -> argparse.Namespace:
    return build_parser(prog=prog).parse_args(argv)


def main(
    argv: list[str] | None = None,
    *,
    entrypoint: Path | None = None,
    prefix_args: tuple[str, ...] = (),
) -> int:
    configure_utf8_stdio()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    prog = " ".join([entrypoint.name, *prefix_args]) if entrypoint else CAPABILITIES.entrypoint_name
    try:
        args = parse_args(raw_argv, prog=prog)
        if hasattr(args, "runs_root"):
            args.runs_root = str(resolve_provider_runs_root(PROVIDER, explicit=args.runs_root))
        if hasattr(args, "worktrees_root"):
            args.worktrees_root = str(resolve_provider_worktrees_root(PROVIDER, explicit=args.worktrees_root))
        ops_cfg = get_ops_config()
        if args.action == "watch":
            return run_watch(args)
        if args.action == "status":
            return run_status(args, ops_cfg)
        if args.action == "steer":
            return run_steer(args, ops_cfg)
        if args.action == "interrupt":
            return run_interrupt(args, ops_cfg)
        if args.action == "runs":
            return run_runs(args, ops_cfg)
        if args.action == "worktrees":
            return run_worktrees(args, ops_cfg)
        if args.action == "prune":
            return run_prune(args, ops_cfg)
        if args.action == "doctor":
            return run_doctor(
                args,
                {PROVIDER: get_doctor_config()},
                entrypoint=entrypoint,
                multi_provider=False,
            )
        return run_execution(args, entrypoint=entrypoint, prefix_args=prefix_args)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else int(ExitCode.USAGE_OR_GUARD)
    except Exception as exc:
        print(f"{prog} error: {exc}", file=sys.stderr)
        return int(ExitCode.USAGE_OR_GUARD)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], entrypoint=Path(__file__).resolve()))
