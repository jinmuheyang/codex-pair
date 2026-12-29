"""Provider-neutral lifecycle & maintenance commands (`status`, `steer`, `interrupt`, `runs`, `worktrees`, `prune`)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .common import (
    SUPPORTED_PROVIDERS,
    _dir_size_bytes,
    _format_bytes,
    _is_run_dir,
    _pid_alive,
    _read_json_safe,
    _run_sort_key,
    _run_started_timestamp,
    find_latest_run_dir,
    find_non_empty_legacy_root,
    load_prompt,
    resolve_images,
    resolve_provider_runs_root,
    resolve_provider_worktrees_root,
    send_control_command,
)
from .contract import ExitCode
from .git_ops import git_repo_root, inspect_tracked_worktrees, list_git_worktrees


@dataclass(frozen=True)
class ProviderOpsConfig:
    """Provider-specific hooks & naming passed into shared lifecycle operations."""

    provider: str
    display_name: str
    entrypoint_name: str
    default_backend: str
    steerable_backend: str | None
    supports_mid_turn_steer: bool
    supports_interrupt: bool
    session_key: str
    source_session_key: str
    extract_session_id: Callable[[Any], str | None]
    format_event_line: Callable[[dict[str, Any], str], tuple[str | None, str | None]]
    normalize_usage_totals: Callable[..., dict[str, Any] | None]


def _pick_session_id(*sources: dict[str, Any] | None) -> Any:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in ("session_id", "thread_id", "conversation_id"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _pick_source_session_id(*sources: dict[str, Any] | None) -> Any:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in ("source_session_id", "source_thread_id", "source_conversation_id"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _pick_cost_usd(*sources: dict[str, Any] | None) -> float | None:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in ("total_cost_usd", "cost_usd"):
            val = src.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    return None


def _format_cost_usd(cost: Any) -> str | None:
    if not isinstance(cost, (int, float)) or isinstance(cost, bool):
        return None
    val = float(cost)
    if val < 0:
        return None
    return f"${val:.4f}"


def _resolve_control_dir(
    run_dir: Path,
    config: ProviderOpsConfig,
    *,
    require_steerable: bool = True,
) -> Path:
    meta = _read_json_safe(run_dir / "meta.json")
    if meta is not None:
        raise RuntimeError(
            f"Run already finished (status={meta.get('status')}, run_dir={run_dir}). "
            "Use `resume` for follow-up turns."
        )
    live = _read_json_safe(run_dir / "live.json")
    if not live:
        raise RuntimeError(f"No live.json found in {run_dir}.")
    if require_steerable:
        if not live.get("steerable") or not live.get("control_dir"):
            hint = (
                f" Launch with `--backend {config.steerable_backend}` to enable mid-turn steer/interrupt."
                if config.steerable_backend
                else ""
            )
            raise RuntimeError(
                f"Run {run_dir} is not steerable (backend={live.get('backend', config.default_backend)}).{hint}"
            )
    else:
        if not (live.get("steerable") or live.get("interruptible")) or not live.get("control_dir"):
            hint = (
                f" Launch with `--backend {config.steerable_backend}` to enable live interrupt."
                if config.steerable_backend
                else ""
            )
            raise RuntimeError(
                f"Run {run_dir} does not expose a live control channel "
                f"(backend={live.get('backend', config.default_backend)}).{hint}"
            )
    if not _pid_alive(live.get("wrapper_pid")):
        raise RuntimeError(f"Wrapper process is no longer alive for {run_dir}.")
    control_dir = Path(str(live["control_dir"]))
    if not control_dir.is_dir():
        raise RuntimeError(f"Control directory not found: {control_dir}")
    return control_dir


def _emit_legacy_hint_if_present(
    provider: str,
    kind: str,
    active_root: Path,
    *,
    to_stderr: bool = False,
) -> None:
    legacy = find_non_empty_legacy_root(provider, kind, active_root=active_root)
    if legacy is None:
        return
    env_var = f"{provider.upper()}_PAIR_{kind.upper()}_ROOT"
    print(
        f"note: non-empty legacy {provider} {kind} directory still exists at {legacy} "
        f"(untouched; pass {env_var}={legacy} to inspect or prune it).",
        file=sys.stderr if to_stderr else sys.stdout,
    )


def run_status(args: argparse.Namespace, config: ProviderOpsConfig) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root)
    )
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run directory does not exist: {run_dir}")

    banner_name = config.display_name.upper()
    meta = _read_json_safe(run_dir / "meta.json")
    if meta is not None:
        raw_cost = _pick_cost_usd(meta)
        usage_totals = config.normalize_usage_totals(meta.get("usage"), raw_cost)
        if raw_cost is None:
            raw_cost = _pick_cost_usd(usage_totals)
        sid = _pick_session_id(meta)
        src_sid = _pick_source_session_id(meta)
        denials = meta.get("permission_denials")
        denials_count = len(denials) if isinstance(denials, list) else 0
        net_delta = meta.get("net_delta")
        net_delta_patch = (
            net_delta.get("patch_path")
            if isinstance(net_delta, dict) and isinstance(net_delta.get("patch_path"), str)
            else None
        )
        summary: dict[str, Any] = {
            "provider": meta.get("provider") or config.provider,
            "running": False,
            "run_dir": str(run_dir),
            "backend": meta.get("backend", config.default_backend),
            "steerable": False,
            "status": meta.get("status"),
            "exit_code": meta.get("exit_code"),
            "cwd": meta.get("cwd"),
            "worktree_path": meta.get("worktree_path"),
            "mode": meta.get("mode"),
            "effective_model": meta.get("effective_model") or meta.get("model"),
            "source_session_id": src_sid,
            "session_id": sid,
            "turn_id": meta.get("turn_id"),
            "num_turns": meta.get("num_turns"),
            "steers_sent": meta.get("steers_sent", 0),
            "elapsed_seconds": meta.get("elapsed_seconds"),
            "events_count": meta.get("events_count"),
            "total_cost_usd": raw_cost,
            "cost_usd": raw_cost,
            "usage_totals": usage_totals,
            "permission_denials": denials if isinstance(denials, list) else [],
            "sandbox_degraded": bool(meta.get("sandbox_degraded", False)),
            "ephemeral_cleanup_ok": meta.get("ephemeral_cleanup_ok"),
            "receipt_valid": meta.get("receipt_valid"),
            "receipt_path": meta.get("receipt_path"),
            "net_delta_patch": net_delta_patch,
            "report_path": meta.get("report_path"),
        }
        if config.session_key != "session_id":
            summary[config.session_key] = sid
        if config.source_session_key != "source_session_id":
            summary[config.source_session_key] = src_sid

        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(f"=== {banner_name} STATUS (DONE) ===")
            keys = [
                "provider",
                "run_dir",
                "backend",
                "status",
                "exit_code",
                "mode",
                "cwd",
                "worktree_path",
                "effective_model",
                config.source_session_key,
                config.session_key,
                "turn_id",
                "num_turns",
                "steers_sent",
                "elapsed_seconds",
                "events_count",
                "total_cost_usd",
                "receipt_valid",
                "receipt_path",
                "net_delta_patch",
                "report_path",
            ]
            for k in keys:
                val = summary.get(k)
                if val is not None:
                    if k == "total_cost_usd":
                        cost_fmt = _format_cost_usd(val)
                        print(f"{k}: {cost_fmt if cost_fmt is not None else val}")
                    else:
                        print(f"{k}: {val}")
            if denials_count:
                print(f"permission_denials: {denials_count}")
            if summary["sandbox_degraded"]:
                print("sandbox_degraded: True")
        return 0

    live = _read_json_safe(run_dir / "live.json") or {}
    if (
        (live.get("steerable") or live.get("interruptible"))
        and live.get("control_dir")
        and _pid_alive(live.get("wrapper_pid"))
    ):
        control_dir = Path(str(live["control_dir"]))
        if control_dir.is_dir():
            resp = send_control_command(control_dir, {"cmd": "status"})
            if isinstance(resp, dict):
                resp = dict(resp)
                resp.setdefault("provider", live.get("provider") or config.provider)
                sid = _pick_session_id(resp, live)
                if sid:
                    resp.setdefault("session_id", sid)
                    resp.setdefault(config.session_key, sid)
                cost = _pick_cost_usd(resp, live)
                if cost is not None:
                    resp.setdefault("total_cost_usd", cost)
                    resp.setdefault("cost_usd", cost)
            if args.json:
                print(json.dumps(resp, ensure_ascii=False, indent=2))
            else:
                mode_tag = "RUNNING · STEERABLE" if live.get("steerable") else "RUNNING · INTERRUPTIBLE"
                print(f"=== {banner_name} STATUS ({mode_tag}) ===")
                for k in (
                    "provider",
                    "run_dir",
                    "backend",
                    "mode",
                    "cwd",
                    "worktree_path",
                    "effective_model",
                    config.session_key,
                    "turn_id",
                    "current_step",
                    "elapsed_seconds",
                    "events_count",
                    "steers_sent",
                    "total_cost_usd",
                ):
                    val = resp.get(k)
                    if val is not None:
                        if k == "total_cost_usd":
                            cost_fmt = _format_cost_usd(val)
                            print(f"{k}: {cost_fmt if cost_fmt is not None else val}")
                        else:
                            print(f"{k}: {val}")
                if resp.get("changed_files"):
                    print(f"changed_files: {', '.join(resp['changed_files'])}")
                if resp.get("recent_items"):
                    print("recent_items:")
                    for item in resp["recent_items"][-8:]:
                        print(f"  - {item}")
            return 0 if resp.get("ok") else 1

    # Fallback read-only status for non-steerable runs
    events_path = run_dir / "events.jsonl"
    events_count = 0
    current_step = "waiting"
    sid = _pick_session_id(live)
    seen_cost = _pick_cost_usd(live)
    if events_path.exists():
        with events_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    events_count += 1
                    extracted_sid = config.extract_session_id(obj)
                    if extracted_sid:
                        sid = extracted_sid
                    ev_cost = _pick_cost_usd(obj)
                    if ev_cost is not None:
                        seen_cost = ev_cost
                    _, hint = config.format_event_line(obj, "--:--:--")
                    if hint:
                        current_step = hint

    alive = _pid_alive(live.get("wrapper_pid"))
    elapsed = round(max(0.0, time.time() - float(live.get("started_at") or time.time())), 2)
    summary = {
        "provider": live.get("provider") or config.provider,
        "running": alive,
        "run_dir": str(run_dir),
        "backend": live.get("backend", config.default_backend),
        "steerable": False,
        "mode": live.get("mode"),
        "cwd": live.get("cwd"),
        "worktree_path": live.get("worktree_path"),
        "session_id": sid,
        "current_step": current_step,
        "elapsed_seconds": elapsed,
        "events_count": events_count,
        "total_cost_usd": seen_cost,
        "cost_usd": seen_cost,
    }
    if config.session_key != "session_id":
        summary[config.session_key] = sid

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        label = "RUNNING" if alive else "EXITED (no meta.json)"
        print(f"=== {banner_name} STATUS ({label}) ===")
        seen_keys: set[str] = set()
        for k, v in summary.items():
            if v is None or k == "cost_usd":
                continue
            if config.session_key != "session_id" and k == "session_id":
                continue
            if k in seen_keys:
                continue
            seen_keys.add(k)
            if k == "total_cost_usd":
                cost_fmt = _format_cost_usd(v)
                print(f"{k}: {cost_fmt if cost_fmt is not None else v}")
            else:
                print(f"{k}: {v}")
    return 0


def run_steer(args: argparse.Namespace, config: ProviderOpsConfig) -> int:
    if not config.supports_mid_turn_steer:
        print(
            f"{config.entrypoint_name} steer error: provider '{config.provider}' does not support "
            "mid-turn steer. Wait for the turn to complete (or `interrupt`) and use `resume`.",
            file=sys.stderr,
        )
        return int(ExitCode.USAGE_OR_GUARD)

    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root, active_steerable_only=True)
    )
    msg = load_prompt(args.message, args.message_file).strip()
    if not msg:
        raise ValueError("Steer message is empty.")
    steer_images = resolve_images(getattr(args, "image", None))
    control_dir = _resolve_control_dir(run_dir, config, require_steerable=True)
    payload: dict[str, Any] = {"cmd": "steer", "message": msg}
    if steer_images:
        payload["images"] = [str(p) for p in steer_images]
    resp = send_control_command(control_dir, payload)
    if not resp.get("ok"):
        print(f"{config.entrypoint_name} steer failed: {resp.get('error')}", file=sys.stderr)
        return 1
    sid = _pick_session_id(resp)
    print(f"=== {config.display_name.upper()} STEERED ===")
    print(f"run_dir: {run_dir}")
    print(f"{config.session_key}: {sid}")
    if resp.get("turn_id") is not None:
        print(f"turn_id: {resp.get('turn_id')}")
    print(f"steers_sent: {resp.get('steers_sent')}")
    if resp.get("num_turns") is not None:
        print(f"num_turns: {resp.get('num_turns')}")
    return 0


def run_interrupt(args: argparse.Namespace, config: ProviderOpsConfig) -> int:
    if not config.supports_interrupt:
        print(
            f"{config.entrypoint_name} interrupt error: provider '{config.provider}' does not support live interrupt.",
            file=sys.stderr,
        )
        return int(ExitCode.USAGE_OR_GUARD)

    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root, active_steerable_only=True)
    )
    control_dir = _resolve_control_dir(run_dir, config, require_steerable=False)
    resp = send_control_command(control_dir, {"cmd": "interrupt"})
    if not resp.get("ok"):
        print(f"{config.entrypoint_name} interrupt failed: {resp.get('error')}", file=sys.stderr)
        return 1
    sid = _pick_session_id(resp)
    print(f"=== {config.display_name.upper()} INTERRUPT REQUESTED ===")
    print(f"run_dir: {run_dir}")
    print(f"{config.session_key}: {sid}")
    if resp.get("turn_id") is not None:
        print(f"turn_id: {resp.get('turn_id')}")
    return 0


def collect_run_summary(run_dir: Path, config: ProviderOpsConfig) -> dict[str, Any]:
    meta = _read_json_safe(run_dir / "meta.json")
    live = _read_json_safe(run_dir / "live.json") or {}
    started_ts = _run_started_timestamp(run_dir)
    started_iso = live.get("started_at_iso") or (
        dt.datetime.fromtimestamp(started_ts).isoformat(timespec="seconds") if started_ts > 0 else None
    )

    if meta is not None:
        raw_cost = _pick_cost_usd(meta, live)
        usage_totals = config.normalize_usage_totals(meta.get("usage"), raw_cost)
        if raw_cost is None:
            raw_cost = _pick_cost_usd(usage_totals)
        sid = _pick_session_id(meta, live)
        summary: dict[str, Any] = {
            "provider": meta.get("provider") or live.get("provider") or config.provider,
            "name": run_dir.name,
            "run_dir": str(run_dir),
            "running": False,
            "status": meta.get("status") or "unknown",
            "exit_code": meta.get("exit_code"),
            "action": meta.get("action") or live.get("action") or "unknown",
            "backend": meta.get("backend") or live.get("backend") or config.default_backend,
            "steerable": False,
            "mode": meta.get("mode") or live.get("mode"),
            "cwd": meta.get("cwd") or live.get("cwd"),
            "worktree_path": meta.get("worktree_path"),
            "session_id": sid,
            "effective_model": meta.get("effective_model") or meta.get("model") or live.get("model"),
            "elapsed_seconds": meta.get("elapsed_seconds"),
            "total_cost_usd": raw_cost,
            "cost_usd": raw_cost,
            "usage_totals": usage_totals,
            "started_at": started_ts,
            "started_at_iso": started_iso,
        }
        if config.session_key != "session_id":
            summary[config.session_key] = sid
        return summary

    alive = _pid_alive(live.get("wrapper_pid"))
    elapsed = round(max(0.0, time.time() - started_ts), 2) if started_ts > 0 else None
    raw_cost = _pick_cost_usd(live)
    sid = _pick_session_id(live)
    summary = {
        "provider": live.get("provider") or config.provider,
        "name": run_dir.name,
        "run_dir": str(run_dir),
        "running": alive,
        "status": "running" if alive else "orphaned",
        "exit_code": None,
        "action": live.get("action") or "unknown",
        "backend": live.get("backend") or config.default_backend,
        "steerable": bool(alive and live.get("steerable") and live.get("control_dir")),
        "mode": live.get("mode"),
        "cwd": live.get("cwd"),
        "worktree_path": live.get("worktree_path"),
        "session_id": sid,
        "effective_model": live.get("effective_model") or live.get("model"),
        "elapsed_seconds": elapsed,
        "total_cost_usd": raw_cost,
        "cost_usd": raw_cost,
        "usage_totals": None,
        "started_at": started_ts,
        "started_at_iso": started_iso,
    }
    if config.session_key != "session_id":
        summary[config.session_key] = sid
    return summary


def _format_run_line(s: dict[str, Any], *, id_prefix: str = "sid", show_provider: bool = False) -> str:
    flags = []
    if s["steerable"]:
        flags.append("steerable")
    if s.get("worktree_path"):
        flags.append("worktree")
    flag_str = f" [{', '.join(flags)}]" if flags else ""
    elapsed_str = f"{s['elapsed_seconds']}s" if s.get("elapsed_seconds") is not None else "-"
    sid_short = (s.get("session_id") or s.get("thread_id") or "-")[:12]
    cwd_label = Path(s["cwd"]).name if s.get("cwd") else "-"
    usage_str = ""
    ut = s.get("usage_totals")
    parts: list[str] = []
    if isinstance(ut, dict) and ut:
        if "input" in ut:
            parts.append(f"in={ut['input']}")
        if "cached" in ut:
            parts.append(f"cached={ut['cached']}")
        if "cache_write" in ut:
            parts.append(f"cw={ut['cache_write']}")
        if "output" in ut:
            parts.append(f"out={ut['output']}")
    cost_val = s.get("total_cost_usd")
    if cost_val is None and isinstance(ut, dict):
        cost_val = ut.get("cost_usd")
    cost_fmt = _format_cost_usd(cost_val)
    if cost_fmt is not None:
        parts.append(f"cost={cost_fmt}")
    if parts:
        usage_str = f" | {'/'.join(parts)}"
    prov_prefix = f"{s.get('provider', '?'):<6} | " if show_provider else ""
    return (
        f"{prov_prefix}{s['name']} | {s['status']:<12} | {s['action']:<6} | {s['backend']:<10} "
        f"| {elapsed_str:<7} | {id_prefix}={sid_short:<12} | {cwd_label}{usage_str}{flag_str}"
    )


def run_runs(args: argparse.Namespace, config: ProviderOpsConfig) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    if not runs_root.is_dir():
        if args.json:
            print("[]")
            _emit_legacy_hint_if_present(config.provider, "runs", runs_root, to_stderr=True)
        else:
            print(f"No runs directory found at {runs_root}.")
            _emit_legacy_hint_if_present(config.provider, "runs", runs_root)
        return 0

    dirs = [p for p in runs_root.iterdir() if _is_run_dir(p)]
    dirs.sort(key=_run_sort_key, reverse=True)
    summaries = [collect_run_summary(d, config) for d in dirs]
    if args.active:
        summaries = [s for s in summaries if s["running"]]
    if args.limit and args.limit > 0:
        summaries = summaries[: args.limit]

    if args.json:
        print(json.dumps(summaries, ensure_ascii=False, indent=2))
        _emit_legacy_hint_if_present(config.provider, "runs", runs_root, to_stderr=True)
        return 0

    if not summaries:
        label = "active " if args.active else ""
        print(f"No {label}runs found under {runs_root}.")
        _emit_legacy_hint_if_present(config.provider, "runs", runs_root)
        return 0

    id_prefix = "tid" if config.session_key == "thread_id" else ("cid" if config.session_key == "conversation_id" else "sid")
    print(f"=== {config.display_name.upper()} RUNS ({len(summaries)} shown) ===")
    for s in summaries:
        print(_format_run_line(s, id_prefix=id_prefix))
        if s.get("worktree_path"):
            print(f"  ↳ worktree: {s['worktree_path']}")
    _emit_legacy_hint_if_present(config.provider, "runs", runs_root)
    return 0


def run_worktrees(args: argparse.Namespace, config: ProviderOpsConfig) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    entries = inspect_tracked_worktrees(runs_root)
    if args.existing_only:
        entries = [e for e in entries if e["exists"] or e["registered"]]
    if args.dirty_only:
        entries = [e for e in entries if e["dirty"] or e["head_changed"]]

    if args.json:
        print(json.dumps(entries, ensure_ascii=False, indent=2))
        _emit_legacy_hint_if_present(config.provider, "worktrees", runs_root, to_stderr=True)
        return 0

    if not entries:
        print(f"No tracked worktrees found under {runs_root}.")
        _emit_legacy_hint_if_present(config.provider, "worktrees", runs_root)
        return 0

    print(f"=== {config.display_name.upper()} WORKTREES ({len(entries)} shown) ===")
    for e in entries:
        if e["running"]:
            state_lbl = "ACTIVE"
        elif not e["exists"]:
            state_lbl = "PRUNABLE" if e["registered"] else "REMOVED"
        elif e["dirty"] or e["head_changed"]:
            state_lbl = "DIRTY"
        else:
            state_lbl = "CLEAN"
        kind = "managed" if e["managed"] else "external"
        detail = f"tracked={e['tracked_count']}, untracked={e['untracked_count']}"
        if e["head_changed"]:
            detail += ", head_changed"
        print(f"{e['run_name']} | {state_lbl:<8} | {kind:<8} | {detail}")
        print(f"  ↳ path: {e['worktree_path']}")
        if e.get("repo_root"):
            print(f"  ↳ repo: {e['repo_root']}")
    _emit_legacy_hint_if_present(config.provider, "worktrees", runs_root)
    return 0


def _has_active_managed_worktree(
    run_dir: Path,
    repo_wt_cache: dict[str, dict[str, dict[str, str]]],
) -> bool:
    """Return True if a run owns a managed worktree that still exists on disk or in Git registry."""
    meta = _read_json_safe(run_dir / "meta.json")
    live = _read_json_safe(run_dir / "live.json") or {}
    managed = bool((meta or {}).get("worktree_managed", live.get("worktree_managed", False)))
    if not managed:
        return False
    wt_path_str = (meta or {}).get("worktree_path") or live.get("worktree_path")
    if not isinstance(wt_path_str, str) or not wt_path_str.strip():
        return False
    wt_path = Path(wt_path_str)
    if wt_path.is_dir():
        return True
    repo_root_str = (meta or {}).get("worktree_repo_root") or live.get("worktree_repo_root")
    if not repo_root_str:
        orig_cwd = (meta or {}).get("cwd") or live.get("cwd")
        if isinstance(orig_cwd, str) and Path(orig_cwd).is_dir():
            rr = git_repo_root(Path(orig_cwd))
            if rr is not None:
                repo_root_str = str(rr)
    if isinstance(repo_root_str, str) and Path(repo_root_str).is_dir():
        repo_key = str(Path(repo_root_str).resolve())
        if repo_key not in repo_wt_cache:
            repo_wt_cache[repo_key] = list_git_worktrees(Path(repo_root_str))
        wt_norm = str(wt_path.resolve()) if wt_path.exists() else wt_path_str
        for info in repo_wt_cache[repo_key].values():
            if info.get("path") == wt_norm or info.get("path") == wt_path_str:
                return True
    return False


def _prune_single_root(
    runs_root: Path,
    config: ProviderOpsConfig,
    *,
    days: float,
    keep: int,
    dry_run: bool,
) -> dict[str, Any]:
    if not runs_root.is_dir():
        return {
            "provider": config.provider,
            "runs_root": str(runs_root),
            "exists": False,
            "removed": [],
            "total_bytes": 0,
            "kept_recent": 0,
            "skipped_active": 0,
            "skipped_worktree": 0,
        }

    dirs = [p for p in runs_root.iterdir() if _is_run_dir(p)]
    dirs.sort(key=_run_sort_key, reverse=True)

    cutoff = time.time() - (days * 86400.0)
    removed: list[tuple[Path, int]] = []
    skipped_active = 0
    skipped_worktree = 0
    kept_recent = 0
    repo_wt_cache: dict[str, dict[str, dict[str, str]]] = {}

    for idx, d in enumerate(dirs):
        summary = collect_run_summary(d, config)
        if summary["running"]:
            skipped_active += 1
            continue
        if _has_active_managed_worktree(d, repo_wt_cache):
            skipped_worktree += 1
            continue
        if idx < keep:
            kept_recent += 1
            continue
        if summary["started_at"] > cutoff:
            continue
        size = _dir_size_bytes(d)
        if not dry_run:
            shutil.rmtree(d)
        removed.append((d, size))

    return {
        "provider": config.provider,
        "runs_root": str(runs_root),
        "exists": True,
        "removed": removed,
        "total_bytes": sum(sz for _, sz in removed),
        "kept_recent": kept_recent,
        "skipped_active": skipped_active,
        "skipped_worktree": skipped_worktree,
    }


def run_prune(args: argparse.Namespace, config: ProviderOpsConfig) -> int:
    if args.days < 0:
        raise ValueError("--days must be >= 0.")
    if args.keep < 0:
        raise ValueError("--keep must be >= 0.")

    runs_root = Path(args.runs_root).expanduser().resolve()
    res = _prune_single_root(
        runs_root,
        config,
        days=args.days,
        keep=args.keep,
        dry_run=args.dry_run,
    )
    if not res["exists"]:
        print(f"No runs directory found at {runs_root} (nothing to prune).")
        return 0

    header = (
        f"=== {config.display_name.upper()} PRUNE (DRY RUN) ==="
        if args.dry_run
        else f"=== {config.display_name.upper()} PRUNE ==="
    )
    print(header)
    print(f"runs_root: {runs_root}")
    print(f"policy: older than {args.days:g} day(s), keep newest {args.keep}")
    print(
        f"{'would_remove' if args.dry_run else 'removed'}: {len(res['removed'])} run(s) "
        f"({_format_bytes(res['total_bytes'])})"
    )
    print(
        f"kept_recent: {res['kept_recent']} | skipped_active: {res['skipped_active']} "
        f"| skipped_worktree: {res['skipped_worktree']}"
    )
    if res["skipped_worktree"]:
        print(
            "hint: Runs with existing/registered managed worktrees were preserved; "
            f"audit with `{config.entrypoint_name} worktrees --existing-only` and remove via `git worktree remove` first."
        )
    for path, size in res["removed"]:
        print(f"  - {path.name} ({_format_bytes(size)})")
    return 0


def run_runs_all(
    args: argparse.Namespace,
    provider_configs: Mapping[str, ProviderOpsConfig],
) -> int:
    """List runs across all registered providers, resolving each provider's root independently."""
    explicit_root = getattr(args, "runs_root", None)
    resolved_roots: dict[str, Path] = {}
    all_summaries: list[dict[str, Any]] = []

    for prov in SUPPORTED_PROVIDERS:
        cfg = provider_configs.get(prov)
        if cfg is None:
            continue
        root = (
            (Path(str(explicit_root)).expanduser() / prov).resolve()
            if explicit_root
            else resolve_provider_runs_root(prov)
        )
        resolved_roots[prov] = root
        if not root.is_dir():
            continue
        dirs = [p for p in root.iterdir() if _is_run_dir(p)]
        for d in dirs:
            s = collect_run_summary(d, cfg)
            s["runs_root"] = str(root)
            all_summaries.append(s)

    all_summaries.sort(key=lambda s: (float(s.get("started_at") or 0.0), str(s.get("name") or "")), reverse=True)
    if args.active:
        all_summaries = [s for s in all_summaries if s["running"]]
    if args.limit and args.limit > 0:
        all_summaries = all_summaries[: args.limit]

    if args.json:
        legacy_roots = {
            prov: str(leg)
            for prov, root in resolved_roots.items()
            if (leg := find_non_empty_legacy_root(prov, "runs", active_root=root)) is not None
        }
        print(
            json.dumps(
                {
                    "resolved_roots": {k: str(v) for k, v in resolved_roots.items()},
                    "legacy_roots": legacy_roots,
                    "runs": all_summaries,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print("=== CLI-PAIR RUNS (--all) ===")
    for prov, root in resolved_roots.items():
        print(f"root[{prov}]: {root}")
    if not all_summaries:
        label = "active " if args.active else ""
        print(f"No {label}runs found across resolved roots.")
    else:
        for s in all_summaries:
            print(_format_run_line(s, id_prefix="id", show_provider=True))
            if s.get("worktree_path"):
                print(f"  ↳ worktree: {s['worktree_path']}")
    for prov, root in resolved_roots.items():
        _emit_legacy_hint_if_present(prov, "runs", root)
    return 0


def run_worktrees_all(
    args: argparse.Namespace,
    provider_configs: Mapping[str, ProviderOpsConfig],
) -> int:
    """Audit tracked worktrees across all providers, printing resolved runs and worktrees roots."""
    explicit_root = getattr(args, "runs_root", None)
    resolved_runs_roots: dict[str, Path] = {}
    resolved_wt_roots: dict[str, Path] = {}
    all_entries: list[dict[str, Any]] = []

    for prov in SUPPORTED_PROVIDERS:
        if prov not in provider_configs:
            continue
        root = (
            (Path(str(explicit_root)).expanduser() / prov).resolve()
            if explicit_root
            else resolve_provider_runs_root(prov)
        )
        wt_root = resolve_provider_worktrees_root(prov)
        resolved_runs_roots[prov] = root
        resolved_wt_roots[prov] = wt_root
        for entry in inspect_tracked_worktrees(root):
            entry = dict(entry)
            entry["provider"] = prov
            all_entries.append(entry)

    if args.existing_only:
        all_entries = [e for e in all_entries if e["exists"] or e["registered"]]
    if args.dirty_only:
        all_entries = [e for e in all_entries if e["dirty"] or e["head_changed"]]

    if args.json:
        legacy_roots = {
            prov: str(leg)
            for prov, wt_r in resolved_wt_roots.items()
            if (leg := find_non_empty_legacy_root(prov, "worktrees", active_root=wt_r)) is not None
        }
        print(
            json.dumps(
                {
                    "resolved_roots": {k: str(v) for k, v in resolved_runs_roots.items()},
                    "resolved_runs_roots": {k: str(v) for k, v in resolved_runs_roots.items()},
                    "resolved_worktrees_roots": {k: str(v) for k, v in resolved_wt_roots.items()},
                    "legacy_roots": legacy_roots,
                    "worktrees": all_entries,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print("=== CLI-PAIR WORKTREES (--all) ===")
    for prov, root in resolved_runs_roots.items():
        print(f"runs_root[{prov}]: {root} | worktrees_root[{prov}]: {resolved_wt_roots[prov]}")
    if not all_entries:
        print("No tracked worktrees found across resolved roots.")
    else:
        for e in all_entries:
            if e["running"]:
                state_lbl = "ACTIVE"
            elif not e["exists"]:
                state_lbl = "PRUNABLE" if e["registered"] else "REMOVED"
            elif e["dirty"] or e["head_changed"]:
                state_lbl = "DIRTY"
            else:
                state_lbl = "CLEAN"
            kind = "managed" if e["managed"] else "external"
            detail = f"tracked={e['tracked_count']}, untracked={e['untracked_count']}"
            if e["head_changed"]:
                detail += ", head_changed"
            print(f"{e['provider']:<6} | {e['run_name']} | {state_lbl:<8} | {kind:<8} | {detail}")
            print(f"  ↳ path: {e['worktree_path']}")
            if e.get("repo_root"):
                print(f"  ↳ repo: {e['repo_root']}")
    for prov, wt_r in resolved_wt_roots.items():
        _emit_legacy_hint_if_present(prov, "worktrees", wt_r)
    return 0


def run_prune_all(
    args: argparse.Namespace,
    provider_configs: Mapping[str, ProviderOpsConfig],
) -> int:
    """Prune stale run logs across all providers, printing each provider's resolved root clearly."""
    if args.days < 0:
        raise ValueError("--days must be >= 0.")
    if args.keep < 0:
        raise ValueError("--keep must be >= 0.")

    explicit_root = getattr(args, "runs_root", None)
    header = "=== CLI-PAIR PRUNE --all (DRY RUN) ===" if args.dry_run else "=== CLI-PAIR PRUNE --all ==="
    print(header)
    print(f"policy: older than {args.days:g} day(s), keep newest {args.keep}")

    total_removed = 0
    total_bytes = 0
    for prov in SUPPORTED_PROVIDERS:
        cfg = provider_configs.get(prov)
        if cfg is None:
            continue
        root = (
            (Path(str(explicit_root)).expanduser() / prov).resolve()
            if explicit_root
            else resolve_provider_runs_root(prov)
        )
        res = _prune_single_root(root, cfg, days=args.days, keep=args.keep, dry_run=args.dry_run)
        total_removed += len(res["removed"])
        total_bytes += res["total_bytes"]
        verb = "would_remove" if args.dry_run else "removed"
        status_note = (
            f"{verb}={len(res['removed'])} ({_format_bytes(res['total_bytes'])}), "
            f"kept_recent={res['kept_recent']}, skipped_active={res['skipped_active']}, "
            f"skipped_worktree={res['skipped_worktree']}"
            if res["exists"]
            else "directory not present"
        )
        print(f"root[{prov}]: {root} -> {status_note}")
        for path, size in res["removed"]:
            print(f"  - [{prov}] {path.name} ({_format_bytes(size)})")

    print(
        f"total {'would_remove' if args.dry_run else 'removed'}: {total_removed} run(s) "
        f"({_format_bytes(total_bytes)})"
    )
    return 0
