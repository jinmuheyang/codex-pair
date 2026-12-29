"""Provider-agnostic live NDJSON event tailer (`watch`) and opt-in macOS Terminal launcher."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from .common import _pid_alive, _read_json_safe, find_latest_run_dir

EventFormatter = Callable[[dict[str, Any], str], tuple[Optional[str], Optional[str]]]


def launch_watch_terminal(
    run_dir: Path,
    cwd: Path,
    *,
    display_name: str,
    entrypoint: Path,
    prefix_args: tuple[str, ...] = (),
) -> Path | None:
    """Create `watch.command` and launch macOS Terminal.app to tail live progress."""
    if sys.platform != "darwin":
        return None
    watch_script = run_dir / "watch.command"
    short_id = run_dir.name.rsplit("-", 1)[-1]
    title = f"{display_name} Watch - {cwd.name or str(cwd)} [{short_id}]"
    prefix_str = " ".join(shlex.quote(a) for a in prefix_args)
    cmd_parts = [
        shlex.quote(sys.executable),
        shlex.quote(str(entrypoint.resolve())),
    ]
    if prefix_str:
        cmd_parts.append(prefix_str)
    cmd_parts.extend(["watch", "--run-dir", shlex.quote(str(run_dir))])
    lines = [
        "#!/bin/sh",
        f"printf '\\033]0;%s\\007' {shlex.quote(title)}",
        f"exec {' '.join(cmd_parts)}",
    ]
    watch_script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(watch_script, 0o755)
    try:
        subprocess.Popen(
            ["open", "-a", "Terminal", str(watch_script)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    return watch_script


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

    print(f"=== {display_name.upper()} WATCH ===", flush=True)
    print(f"run_dir: {run_dir}", flush=True)
    print(f"action: {action} | backend: {backend} | mode: {mode} | status: {initial_state}", flush=True)
    print(f"cwd: {cwd}", flush=True)
    if (meta or {}).get("worktree_path") or live.get("worktree_path"):
        print(
            f"worktree_path: {(meta or {}).get('worktree_path') or live.get('worktree_path')}",
            flush=True,
        )
    print("", flush=True)

    offset = 0
    wall_start = float(live.get("started_at") or time.time())
    last_event_ts = time.monotonic()
    last_hb_ts = time.monotonic()
    current_step = "等待响应"
    dead_grace_ticks = 0

    def drain_events(*, allow_partial: bool) -> bool:
        nonlocal offset, last_event_ts, last_hb_ts, current_step
        if not events_path.exists():
            return False
        emitted = False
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
                    current_step = step_hint
                if formatted:
                    print(formatted, flush=True)
                    emitted = True
                    last_event_ts = time.monotonic()
                    last_hb_ts = last_event_ts
        return emitted

    def print_summary(meta_obj: dict[str, Any]) -> None:
        print("", flush=True)
        print("=== WATCH SUMMARY ===", flush=True)
        print(f"status: {meta_obj.get('status')} (exit_code={meta_obj.get('exit_code')})", flush=True)
        print(f"elapsed_seconds: {meta_obj.get('elapsed_seconds')}", flush=True)
        sid = meta_obj.get(session_key) or meta_obj.get("session_id") or meta_obj.get("thread_id")
        if sid:
            print(f"{session_key}: {sid}", flush=True)
        if meta_obj.get("total_cost_usd") is not None:
            print(f"total_cost_usd: ${float(meta_obj['total_cost_usd']):.6f}", flush=True)
        denials = meta_obj.get("permission_denials")
        if isinstance(denials, list) and denials:
            print(f"permission_denials: {len(denials)}", flush=True)
        if meta_obj.get("worktree_path"):
            print(f"worktree_path: {meta_obj.get('worktree_path')}", flush=True)
        if meta_obj.get("receipt_path"):
            print(f"receipt_path: {meta_obj.get('receipt_path')}", flush=True)
        if meta_obj.get("report_path"):
            print(f"report_path: {meta_obj.get('report_path')}", flush=True)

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
                        print("", flush=True)
                        print("后台进程已结束（未检测到 meta.json）。", flush=True)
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
                print(
                    f"[{ts_label}] 💓 运行中... 已等待 {waited}s（距上次事件 {idle}s，当前: {current_step}）",
                    flush=True,
                )
                last_hb_ts = now

            time.sleep(0.4)
    except KeyboardInterrupt:
        print(f"\n已停止观察（后台 {display_name} 任务不受影响）。", flush=True)
        return 0
