"""Provider-agnostic live NDJSON event tailer (`watch`) and cross-platform Terminal launcher."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from .common import _pid_alive, _read_json_safe, find_latest_run_dir
from .log_format import (
    adapt_log_lines,
    format_log_line,
    redact_preview_text,
    sanitize_for_stream,
    strip_terminal_controls,
    supports_color,
    supports_unicode,
    write_line_safe,
)

EventFormatter = Callable[[dict[str, Any], str], tuple[Optional[str], Optional[str]]]

_SAFE_TITLE_RE = re.compile(r'["&|<>^%!`\r\n]+')

_LINUX_TERMINAL_CANDIDATES: tuple[tuple[str, Callable[[str, str, str], list[str]]], ...] = (
    ("x-terminal-emulator", lambda exe, _title, script: [exe, "-e", script]),
    ("gnome-terminal", lambda exe, title, script: [exe, "--title", title, "--", script]),
    ("konsole", lambda exe, title, script: [exe, "-p", f"tabtitle={title}", "-e", script]),
    ("xfce4-terminal", lambda exe, title, script: [exe, "--title", title, "-e", script]),
    ("kitty", lambda exe, title, script: [exe, "--title", title, script]),
    ("alacritty", lambda exe, title, script: [exe, "--title", title, "-e", script]),
    ("wezterm", lambda exe, _title, script: [exe, "start", "--", script]),
    ("xterm", lambda exe, title, script: [exe, "-T", title, "-e", script]),
)


def _sanitize_window_title(title: str) -> str:
    return _SAFE_TITLE_RE.sub(" ", title).strip() or "CLI Pair Watch"


def _quote_cmd_arg_windows(arg: str, *, for_batch: bool = False) -> str:
    escaped = arg.replace('"', '""')
    if for_batch:
        escaped = escaped.replace("%", "%%")
    return f'"{escaped}"'


def _quote_powershell_arg(arg: str) -> str:
    """Single-quote a PowerShell argument so `%VAR%`, `$var`, and spaces remain 100% literal."""
    return "'" + arg.replace("'", "''") + "'"


def format_watch_command(
    run_dir: Path,
    entrypoint: Path,
    prefix_args: tuple[str, ...] = (),
) -> str:
    """Build a copy-pasteable `watch` command string for the current OS (PowerShell-safe on Windows)."""
    py_exe = Path(sys.executable).name if Path(sys.executable).name.lower().startswith("python") else sys.executable
    parts = [py_exe, str(entrypoint.resolve()), *prefix_args, "watch", "--run-dir", str(run_dir)]
    if sys.platform == "win32":
        return "& " + " ".join(_quote_powershell_arg(p) for p in parts)
    return " ".join(shlex.quote(p) for p in parts)


def _write_posix_watch_script(
    script_path: Path,
    *,
    title: str,
    run_dir: Path,
    entrypoint: Path,
    prefix_args: tuple[str, ...],
) -> None:
    cmd_parts = [
        shlex.quote(sys.executable),
        shlex.quote(str(entrypoint.resolve())),
        *(shlex.quote(a) for a in prefix_args),
        "watch",
        "--run-dir",
        shlex.quote(str(run_dir)),
    ]
    lines = [
        "#!/bin/sh",
        f"printf '\\033]0;%s\\007' {shlex.quote(title)}",
        f"exec {' '.join(cmd_parts)}",
    ]
    with script_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(script_path, 0o755)


def _write_windows_watch_script(
    script_path: Path,
    *,
    title: str,
    run_dir: Path,
    entrypoint: Path,
    prefix_args: tuple[str, ...],
) -> None:
    safe_title = _sanitize_window_title(title)
    cmd_parts = [
        _quote_cmd_arg_windows(sys.executable, for_batch=True),
        _quote_cmd_arg_windows(str(entrypoint.resolve()), for_batch=True),
        *(_quote_cmd_arg_windows(a, for_batch=True) for a in prefix_args),
        "watch",
        "--run-dir",
        _quote_cmd_arg_windows(str(run_dir), for_batch=True),
    ]
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        f"title {safe_title}",
        " ".join(cmd_parts),
    ]
    with script_path.open("w", encoding="utf-8", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")


def launch_watch_terminal(
    run_dir: Path,
    cwd: Path,
    *,
    display_name: str,
    entrypoint: Path,
    prefix_args: tuple[str, ...] = (),
) -> Path | None:
    """Create a platform watch launcher script and open a terminal window to tail live progress.

    Supports:
    - macOS (`darwin`): `watch.command` via `open -a Terminal`
    - Windows (`win32`): `watch.cmd` via Windows Terminal (`wt.exe`) or fallback `cmd.exe /c start`
    - Linux / POSIX GUI (`DISPLAY` or `WAYLAND_DISPLAY` set): `watch.sh` via common terminal emulators
    Returns the created script path on launch success, or `None` when no GUI terminal is available.
    """
    short_id = run_dir.name.rsplit("-", 1)[-1]
    title = _sanitize_window_title(f"{display_name} Watch - {cwd.name or str(cwd)} [{short_id}]")

    if sys.platform == "darwin":
        watch_script = run_dir / "watch.command"
        _write_posix_watch_script(
            watch_script,
            title=title,
            run_dir=run_dir,
            entrypoint=entrypoint,
            prefix_args=prefix_args,
        )
        try:
            subprocess.Popen(
                ["open", "-a", "Terminal", str(watch_script)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return None
        return watch_script

    if sys.platform == "win32":
        watch_script = run_dir / "watch.cmd"
        _write_windows_watch_script(
            watch_script,
            title=title,
            run_dir=run_dir,
            entrypoint=entrypoint,
            prefix_args=prefix_args,
        )
        wt_bin = shutil.which("wt.exe") or shutil.which("wt")
        launch_cmds: list[list[str]] = []
        if wt_bin:
            launch_cmds.append([wt_bin, "-w", "new", "new-tab", "--title", title, "cmd.exe", "/k", str(watch_script)])
        cmd_exe = shutil.which("cmd.exe") or "cmd.exe"
        launch_cmds.append([cmd_exe, "/c", "start", title, cmd_exe, "/k", str(watch_script)])
        for cmd in launch_cmds:
            try:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return watch_script
            except OSError:
                continue
        return None

    # Linux / other POSIX: require an active GUI session before trying to spawn terminal windows
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None

    watch_script = run_dir / "watch.sh"
    _write_posix_watch_script(
        watch_script,
        title=title,
        run_dir=run_dir,
        entrypoint=entrypoint,
        prefix_args=prefix_args,
    )
    for term_name, builder in _LINUX_TERMINAL_CANDIDATES:
        exe = shutil.which(term_name)
        if not exe:
            continue
        try:
            subprocess.Popen(
                builder(exe, title, str(watch_script)),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return watch_script
        except OSError:
            continue
    return None


def _format_usage_line(usage: Any) -> str | None:
    if not isinstance(usage, dict):
        return None
    src = usage.get("total") if isinstance(usage.get("total"), dict) else usage
    parts: list[str] = []
    for label, keys in (
        ("in", ("input_tokens", "inputTokens", "input")),
        ("cached", ("cache_read_input_tokens", "cache_read_tokens", "cached_input_tokens", "cachedInputTokens", "cached")),
        ("out", ("output_tokens", "outputTokens", "output")),
        ("thinking", ("thinking_tokens", "thinking")),
    ):
        for k in keys:
            val = src.get(k)
            if isinstance(val, int) and not isinstance(val, bool):
                parts.append(f"{label}={val}")
                break
    return ", ".join(parts) if parts else None


def run_watch(
    args: argparse.Namespace,
    *,
    display_name: str,
    default_backend: str,
    format_event_line: EventFormatter,
    session_key: str = "session_id",
) -> int:
    """Monitor a provider run directory in real time with zero LLM token cost."""
    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root)
    )
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run directory does not exist: {run_dir}")

    events_path = run_dir / "events.jsonl"
    live_path = run_dir / "live.json"
    meta_path = run_dir / "meta.json"

    live = _read_json_safe(live_path) or {}
    meta = _read_json_safe(meta_path)

    action = (meta or {}).get("action") or live.get("action") or "unknown"
    backend = (meta or {}).get("backend") or live.get("backend") or default_backend
    mode = (meta or {}).get("mode") or live.get("mode") or "unknown"
    cwd = (meta or {}).get("cwd") or live.get("cwd") or "unknown"
    initial_state = "DONE" if meta is not None else "RUNNING"

    def emit_line(text: str) -> None:
        cleaned = strip_terminal_controls(redact_preview_text(text))
        write_line_safe(sys.stdout, sanitize_for_stream(cleaned, sys.stdout))

    emit_line(f"=== {display_name.upper()} WATCH ===")
    emit_line(f"run_dir: {run_dir}")
    emit_line(f"action: {action} | backend: {backend} | mode: {mode} | status: {initial_state}")
    emit_line(f"cwd: {cwd}")
    if (meta or {}).get("worktree_path") or live.get("worktree_path"):
        emit_line(
            f"worktree_path: {(meta or {}).get('worktree_path') or live.get('worktree_path')}"
        )
    emit_line("")

    offset = 0
    wall_start = float(live.get("started_at") or time.time())
    last_event_ts = time.monotonic()
    last_hb_ts = time.monotonic()
    current_step = "waiting"
    dead_grace_ticks = 0

    def drain_events(*, allow_partial: bool) -> bool:
        nonlocal offset, last_event_ts, last_hb_ts, current_step
        if not events_path.exists():
            return False
        emitted = False
        use_unicode = supports_unicode(sys.stdout)
        use_color = supports_color(sys.stdout)
        with events_path.open("rb") as f:
            f.seek(offset)
            while True:
                raw_line = f.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n") and not allow_partial:
                    break
                offset = f.tell()
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ts_label = dt.datetime.now().strftime("%H:%M:%S")
                formatted, step_hint = format_event_line(obj, ts_label)
                if step_hint:
                    current_step = strip_terminal_controls(redact_preview_text(step_hint))
                if formatted:
                    adapted = adapt_log_lines(
                        formatted,
                        unicode=use_unicode,
                        color=use_color,
                        redact=True,
                        stream=sys.stdout,
                    )
                    write_line_safe(sys.stdout, adapted)
                    emitted = True
                    last_event_ts = time.monotonic()
                    last_hb_ts = last_event_ts
        return emitted

    def print_summary(meta_obj: dict[str, Any]) -> None:
        emit_line("")
        emit_line("=== WATCH SUMMARY ===")
        emit_line(f"status: {meta_obj.get('status')} (exit_code={meta_obj.get('exit_code')})")
        emit_line(f"elapsed_seconds: {meta_obj.get('elapsed_seconds')}")
        sid = meta_obj.get(session_key) or meta_obj.get("session_id") or meta_obj.get("thread_id")
        if sid:
            emit_line(f"{session_key}: {sid}")
        usage_line = _format_usage_line(meta_obj.get("usage"))
        if usage_line:
            emit_line(f"usage: {usage_line}")
        if meta_obj.get("total_cost_usd") is not None:
            emit_line(f"total_cost_usd: ${float(meta_obj['total_cost_usd']):.6f}")
        denials = meta_obj.get("permission_denials")
        if isinstance(denials, list) and denials:
            emit_line(f"permission_denials: {len(denials)}")
        if meta_obj.get("worktree_path"):
            emit_line(f"worktree_path: {meta_obj.get('worktree_path')}")
        if meta_obj.get("receipt_path"):
            emit_line(f"receipt_path: {meta_obj.get('receipt_path')}")
        if meta_obj.get("report_path"):
            emit_line(f"report_path: {meta_obj.get('report_path')}")

    try:
        if args.no_follow:
            drain_events(allow_partial=True)
            meta = _read_json_safe(meta_path)
            if meta is not None:
                print_summary(meta)
            return 0

        while True:
            meta = _read_json_safe(meta_path)
            if meta is not None:
                drain_events(allow_partial=True)
                print_summary(meta)
                return 0

            emitted = drain_events(allow_partial=False)
            live = _read_json_safe(live_path) or live
            wrapper_pid = live.get("wrapper_pid")
            if wrapper_pid is not None and not _pid_alive(wrapper_pid) and not emitted:
                dead_grace_ticks += 1
                if dead_grace_ticks >= 2:
                    meta = _read_json_safe(meta_path)
                    drain_events(allow_partial=True)
                    if meta is not None:
                        print_summary(meta)
                    else:
                        emit_line("")
                        emit_line("Background process exited (meta.json not found).")
                    return 0
            else:
                dead_grace_ticks = 0

            now = time.monotonic()
            if (
                args.heartbeat > 0
                and (now - last_event_ts) >= args.heartbeat
                and (now - last_hb_ts) >= args.heartbeat
            ):
                ts_label = dt.datetime.now().strftime("%H:%M:%S")
                waited = int(max(0, time.time() - wall_start))
                idle = int(max(0, now - last_event_ts))
                safe_step = sanitize_for_stream(current_step, sys.stdout)
                write_line_safe(
                    sys.stdout,
                    format_log_line(
                        ts_label,
                        "wait",
                        f"{waited}s | idle {idle}s | {safe_step}",
                        unicode=supports_unicode(sys.stdout),
                        color=supports_color(sys.stdout),
                    ),
                )
                last_hb_ts = now

            time.sleep(0.4)
    except KeyboardInterrupt:
        emit_line("")
        emit_line(f"Stopped watching (background {display_name} task continues unaffected).")
        return 0
