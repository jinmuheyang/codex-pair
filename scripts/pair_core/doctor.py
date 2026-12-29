"""Provider-neutral, 100% read-only environment & configuration doctor (`doctor` subcommand)."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .common import (
    SUPPORTED_PROVIDERS,
    _one_line,
    _prepare_popen_command,
    detect_host_provider,
    find_non_empty_legacy_root,
    resolve_provider_runs_root,
    resolve_provider_worktrees_root,
)
from .contract import ExitCode


@dataclass(frozen=True)
class ProviderDoctorConfig:
    """Provider-injected hooks for read-only diagnostics (never imports `providers.*` here)."""

    provider: str
    display_name: str
    cli_name: str
    bin_flag: str
    find_bin: Callable[[str | None], str]
    preflight_network: Callable[[], tuple[bool, str]]
    inspect_config: Callable[[], dict[str, Any]]
    install_hint: str


def _is_path_writable_readonly(path: Path) -> bool:
    """Check writability without creating or modifying any directory on disk."""
    try:
        if path.exists():
            return path.is_dir() and os.access(path, os.W_OK)
        ancestor = path.parent
        while not ancestor.exists():
            parent = ancestor.parent
            if parent == ancestor:
                break
            ancestor = parent
        return ancestor.exists() and ancestor.is_dir() and os.access(ancestor, os.W_OK)
    except OSError:
        return False


def _probe_cli_version(bin_path: str, timeout: float = 5.0) -> tuple[str | None, str | None]:
    """Run `[bin_path, '--version']` read-only and return `(version_line, probe_error)`."""
    bin_label = Path(bin_path).name or bin_path
    try:
        cmd = _prepare_popen_command([bin_path, "--version"])
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"Version probe `{bin_label} --version` timed out after {timeout:.0f}s."
    except (OSError, ValueError) as exc:
        return None, f"Version probe `{bin_label} --version` failed to start: {exc}"
    if proc.returncode != 0:
        detail = ""
        for stream in (proc.stderr, proc.stdout):
            for line in (stream or "").splitlines():
                stripped = line.strip()
                if stripped:
                    detail = _one_line(stripped, limit=120)
                    break
            if detail:
                break
        suffix = f": {detail}" if detail else ""
        return None, f"Version probe `{bin_label} --version` exited {proc.returncode}{suffix}"
    for stream in (proc.stdout, proc.stderr):
        for line in (stream or "").splitlines():
            stripped = line.strip()
            if stripped:
                return _one_line(stripped, limit=120), None
    return None, None


def _normalize_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if item is not None and str(item).strip()]


def _inspect_single_provider(
    cfg: ProviderDoctorConfig,
    *,
    explicit_bin: str | None,
    check_network: bool,
) -> tuple[dict[str, Any], bool]:
    """Inspect a single provider read-only and return `(report_dict, network_only_failure)`."""
    bin_path: str | None = None
    bin_error: str | None = None
    try:
        bin_path = cfg.find_bin(explicit_bin)
    except Exception as exc:
        bin_error = str(exc)

    version: str | None = None
    version_error: str | None = None
    if bin_path:
        version, version_error = _probe_cli_version(bin_path)

    runs_root = resolve_provider_runs_root(cfg.provider)
    worktrees_root = resolve_provider_worktrees_root(cfg.provider)
    runs_writable = _is_path_writable_readonly(runs_root)
    worktrees_writable = _is_path_writable_readonly(worktrees_root)

    warnings: list[str] = []
    non_network_errors: list[str] = []
    notes: list[str] = []
    legacy_roots: list[str] = []

    if version_error is not None:
        non_network_errors.append(version_error)

    for kind, active_root in (("runs", runs_root), ("worktrees", worktrees_root)):
        legacy = find_non_empty_legacy_root(cfg.provider, kind, active_root=active_root)
        if legacy is not None:
            legacy_str = str(legacy)
            legacy_roots.append(legacy_str)
            notes.append(
                f"Non-empty legacy {cfg.provider} {kind} directory exists at {legacy_str} (untouched)."
            )

    if not runs_writable:
        non_network_errors.append(f"Runs root is not writable: {runs_root}")
    if not worktrees_writable:
        non_network_errors.append(f"Worktrees root is not writable: {worktrees_root}")

    config_path: str | None = None
    config_exists = False
    try:
        cfg_info = cfg.inspect_config()
        if isinstance(cfg_info, dict):
            raw_path = cfg_info.get("config_path")
            config_path = str(raw_path) if raw_path else None
            config_exists = bool(cfg_info.get("config_exists", False))
            warnings.extend(_normalize_str_list(cfg_info.get("warnings")))
            non_network_errors.extend(_normalize_str_list(cfg_info.get("errors")))
            notes.extend(_normalize_str_list(cfg_info.get("notes")))
    except Exception as exc:
        non_network_errors.append(f"Failed to inspect {cfg.provider} config: {exc}")

    network_checked = False
    network_ok: bool | None = None
    network_detail: str | None = None
    network_failed = False
    if check_network and bin_path is not None:
        network_checked = True
        try:
            ok, detail = cfg.preflight_network()
            network_ok = bool(ok)
            network_detail = str(detail)
        except Exception as exc:
            network_ok = False
            network_detail = str(exc)
        if not network_ok:
            network_failed = True

    errors = list(non_network_errors)
    if network_failed:
        errors.append(f"Network preflight failed: {network_detail}")

    if bin_path is None:
        status = "missing"
    elif errors:
        status = "error"
    elif warnings:
        status = "warn"
    else:
        status = "ready"

    network_only_failure = bool(bin_path is not None and network_failed and not non_network_errors)

    report: dict[str, Any] = {
        "provider": cfg.provider,
        "display_name": cfg.display_name,
        "cli_name": cfg.cli_name,
        "status": status,
        "binary_found": bin_path is not None,
        "binary_path": bin_path,
        "binary_error": bin_error,
        "version": version,
        "version_probe_ok": (version_error is None) if bin_path is not None else None,
        "version_error": version_error,
        "install_hint": cfg.install_hint if bin_path is None else None,
        "runs_root": str(runs_root),
        "runs_root_writable": runs_writable,
        "worktrees_root": str(worktrees_root),
        "worktrees_root_writable": worktrees_writable,
        "legacy_roots": legacy_roots,
        "config_path": config_path,
        "config_exists": config_exists,
        "network_checked": network_checked,
        "network_ok": network_ok,
        "network_detail": network_detail,
        "warnings": warnings,
        "errors": errors,
        "notes": notes,
    }
    return report, network_only_failure


def _ordered_provider_names(
    configs: Mapping[str, ProviderDoctorConfig],
    selected: str | None,
) -> list[str]:
    if selected is not None:
        if selected not in configs:
            raise ValueError(
                f"Unknown provider {selected!r}. Expected one of: {', '.join(configs.keys())}."
            )
        return [selected]
    ordered = [p for p in SUPPORTED_PROVIDERS if p in configs]
    for extra in configs:
        if extra not in ordered:
            ordered.append(extra)
    return ordered


def _render_human_report(payload: dict[str, Any], *, multi_provider: bool) -> str:
    lines: list[str] = []
    providers_map: dict[str, dict[str, Any]] = payload["providers"]
    if multi_provider:
        header = "=== CLI-PAIR DOCTOR ==="
    else:
        only_prov = next(iter(providers_map.values()))
        header = f"=== {only_prov['display_name'].upper()} DOCTOR ==="
    lines.append(header)

    rt = payload["runtime"]
    py_tag = "ok" if rt["python_ok"] else "unsupported (<3.9)"
    git_tag = rt["git_bin"] if rt["git_ok"] else "missing (--worktree unavailable)"
    lines.append(
        f"Runtime: Python {rt['python_version']} ({py_tag}) | {rt['platform']} ({rt['machine']}) | git: {git_tag}"
    )

    host = payload["host"]
    host_parts: list[str] = [f"detected_host={host['detected_host'] or 'none'}"]
    if host.get("entrypoint"):
        host_parts.append(f"entrypoint={host['entrypoint']}")
    if host.get("sibling_conflicts"):
        host_parts.append(f"sibling_conflicts={', '.join(host['sibling_conflicts'])}")
    lines.append("Host: " + " | ".join(host_parts))

    for prov in providers_map.values():
        badge = prov["status"].upper()
        lines.append("")
        lines.append(f"[{badge}] {prov['display_name']} ({prov['provider']})")
        if prov["binary_found"]:
            ver_suffix = f" ({prov['version']})" if prov.get("version") else ""
            lines.append(f"  binary: {prov['binary_path']}{ver_suffix}")
        else:
            lines.append(f"  binary: not found ({prov['cli_name']})")
            if prov.get("install_hint"):
                lines.append(f"  install: {prov['install_hint']}")
        if prov.get("config_path"):
            cfg_state = "present" if prov["config_exists"] else "absent (using defaults)"
            lines.append(f"  config: {prov['config_path']} [{cfg_state}]")
        runs_tag = "writable" if prov["runs_root_writable"] else "NOT WRITABLE"
        wt_tag = "writable" if prov["worktrees_root_writable"] else "NOT WRITABLE"
        lines.append(f"  state: runs={prov['runs_root']} ({runs_tag}); worktrees={prov['worktrees_root']} ({wt_tag})")
        if prov["network_checked"]:
            net_tag = "OK" if prov["network_ok"] else "FAILED"
            lines.append(f"  network: {net_tag} — {prov['network_detail']}")
        for err in prov["errors"]:
            lines.append(f"  ERROR: {err}")
        for warn in prov["warnings"]:
            lines.append(f"  WARN: {warn}")
        for note in prov["notes"]:
            lines.append(f"  note: {note}")

    top_warnings = payload.get("warnings") or []
    top_errors = payload.get("errors") or []
    if top_errors or top_warnings:
        lines.append("")
        for err in top_errors:
            lines.append(f"ERROR: {err}")
        for warn in top_warnings:
            lines.append(f"WARN: {warn}")

    summary_state = "OK" if payload["exit_code"] == 0 else f"FAILED (exit {payload['exit_code']})"
    if multi_provider:
        lines.append("")
        lines.append(f"Summary: {summary_state} | peer_ready={payload['peer_ready']}")
    else:
        lines.append("")
        lines.append(f"Summary: {summary_state}")

    return "\n".join(lines)


def run_doctor(
    args: argparse.Namespace,
    configs: Mapping[str, ProviderDoctorConfig],
    *,
    entrypoint: Path | None = None,
    multi_provider: bool = False,
    sibling_conflicts: list[str] | None = None,
) -> int:
    """Execute 100% read-only diagnostics across one or all configured providers."""
    selected_provider = getattr(args, "provider", None)
    check_network = bool(getattr(args, "network", False))
    as_json = bool(getattr(args, "json", False))

    target_names = _ordered_provider_names(configs, selected_provider)
    effective_multi = bool(multi_provider and selected_provider is None)

    python_ok = sys.version_info >= (3, 9)
    git_bin = shutil.which("git")
    git_ok = bool(git_bin)
    detected_host = detect_host_provider()
    conflicts = list(sibling_conflicts) if sibling_conflicts else []

    top_warnings: list[str] = []
    top_errors: list[str] = []

    if not python_ok:
        top_errors.append(f"Python 3.9+ is required (found {platform.python_version()}).")
    if not git_ok:
        top_warnings.append("git was not found on PATH; --worktree workflows will be unavailable.")
    if conflicts:
        top_warnings.append(
            f"Standalone sibling skill(s) detected alongside cli-pair ({', '.join(conflicts)}). "
            "Disable or remove standalone siblings to avoid duplicate routing triggers."
        )

    provider_reports: dict[str, dict[str, Any]] = {}
    network_only_flags: dict[str, bool] = {}

    for name in target_names:
        cfg = configs[name]
        bin_attr = cfg.bin_flag.lstrip("-").replace("-", "_")
        explicit_bin = getattr(args, bin_attr, None)
        report, net_only = _inspect_single_provider(
            cfg,
            explicit_bin=explicit_bin,
            check_network=check_network,
        )
        provider_reports[name] = report
        network_only_flags[name] = net_only

    usable = [p for p in provider_reports.values() if p["status"] in ("ready", "warn")]

    if effective_multi:
        if detected_host:
            peer_ready = any(p["provider"] != detected_host for p in usable)
        else:
            peer_ready = len(usable) > 0

        if detected_host and usable and not peer_ready:
            top_warnings.append(
                f"Only the detected host CLI '{detected_host}' is usable (peer_ready=false). "
                f"Install or fix another peer CLI to delegate without --allow-nested."
            )

        if not python_ok:
            exit_code = int(ExitCode.ERROR)
        elif usable:
            exit_code = int(ExitCode.OK)
        elif any(network_only_flags.values()):
            exit_code = int(ExitCode.NETWORK_ERROR)
        else:
            exit_code = int(ExitCode.ERROR)
    else:
        only_name = target_names[0]
        only_report = provider_reports[only_name]
        peer_ready = only_report["status"] in ("ready", "warn") and (
            detected_host is None or detected_host != only_name
        )
        if not python_ok:
            exit_code = int(ExitCode.ERROR)
        elif only_report["status"] in ("ready", "warn"):
            exit_code = int(ExitCode.OK)
        elif network_only_flags[only_name]:
            exit_code = int(ExitCode.NETWORK_ERROR)
        else:
            exit_code = int(ExitCode.ERROR)

    payload: dict[str, Any] = {
        "ok": exit_code == int(ExitCode.OK),
        "exit_code": exit_code,
        "peer_ready": peer_ready,
        "runtime": {
            "python_version": platform.python_version(),
            "python_ok": python_ok,
            "platform": sys.platform,
            "machine": platform.machine(),
            "git_bin": git_bin,
            "git_ok": git_ok,
        },
        "host": {
            "detected_host": detected_host,
            "entrypoint": str(entrypoint) if entrypoint is not None else None,
            "sibling_conflicts": conflicts,
        },
        "warnings": top_warnings,
        "errors": top_errors,
        "providers": provider_reports,
    }

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_render_human_report(payload, multi_provider=effective_multi))

    return exit_code
