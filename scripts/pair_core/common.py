"""Provider-neutral constants, state-root resolution, recursion guard, atomic I/O, and process helpers."""

from __future__ import annotations

import ctypes
import datetime as dt
import errno
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DEFAULT_MODE = "workspace-write"
DEFAULT_TIMEOUT_SECONDS = 21600  # 6 hours
DEFAULT_IDLE_TIMEOUT_SECONDS = 0.0  # 0 = disabled
DEFAULT_MAX_INLINE_BYTES = 45000
DEFAULT_CLI_PAIR_HOME_NAME = ".cli-pair"
SUPPORTED_PROVIDERS: tuple[str, ...] = ("codex", "claude", "agy")

HOST_MARKER_ENV_KEYS: tuple[str, ...] = (
    "ANTIGRAVITY_AGENT",
    "CLAUDECODE",
    "CODEX_THREAD_ID",
    "CODEX_SHELL",
)
RESERVED_GUARD_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PAIR_CALL_STACK",
        "PAIR_MAX_DEPTH",
        "PAIR_ORIGIN_HOST",
        *HOST_MARKER_ENV_KEYS,
    }
)

_RUN_DIR_RE = re.compile(r"^(\d{8}-\d{6})-[0-9a-f]{6,}$")
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_WIN_CREATE_NEW_PROCESS_GROUP = 0x00000200
_WIN_RETRY_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
_WIN_RETRY_WINERRORS = frozenset({5, 32})
_CMD_META_RE = re.compile(r'([()%!^"<>&| \t])')
_CMD_UNSAFE_QUOTED_CHARS = frozenset(' \t&|<>^%!()')


def _env_lookup(env: Mapping[str, str], key: str) -> str:
    if key in env:
        return str(env[key]).strip()
    if sys.platform == "win32":
        key_upper = key.upper()
        for k, v in env.items():
            if k.upper() == key_upper:
                return str(v).strip()
    return ""


def _resolve_abs_path(path: Path) -> Path:
    """Resolve `path` to an absolute path, avoiding CPython 3.9 Windows relative `.resolve()` quirks."""
    return Path(os.path.abspath(str(path.expanduser()))).resolve()


def _env_path_or_default(
    env_var: str,
    default: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    source = os.environ if env is None else env
    raw = _env_lookup(source, env_var)
    return _resolve_abs_path(Path(raw)) if raw else _resolve_abs_path(default)


def resolve_provider_root(
    provider: str,
    kind: str,
    *,
    explicit: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the unified runs or worktrees root for a provider using canonical 5-level precedence.

    Precedence (highest -> lowest):
    1. Explicit CLI flag (`--runs-root` / `--worktrees-root`)
    2. Provider-specific env var (`{PROVIDER}_PAIR_{RUNS|WORKTREES}_ROOT`)
    3. Unified env var (`CLI_PAIR_{RUNS|WORKTREES}_ROOT` -> `<root>/<provider>`)
    4. Unified home env var (`CLI_PAIR_HOME` -> `<home>/{runs|worktrees}/<provider>`)
    5. Default (`~/.cli-pair/{runs|worktrees}/<provider>`)
    """
    if kind not in ("runs", "worktrees"):
        raise ValueError(f"Unsupported root kind: {kind!r}")
    prov = provider.strip().lower()
    if not prov:
        raise ValueError("Provider name must be non-empty.")

    if explicit is not None and str(explicit).strip():
        return _resolve_abs_path(Path(str(explicit)))

    source = os.environ if env is None else env
    kind_upper = kind.upper()

    prov_var = f"{prov.upper()}_PAIR_{kind_upper}_ROOT"
    raw_prov = _env_lookup(source, prov_var)
    if raw_prov:
        return _resolve_abs_path(Path(raw_prov))

    unified_var = f"CLI_PAIR_{kind_upper}_ROOT"
    raw_unified = _env_lookup(source, unified_var)
    if raw_unified:
        return _resolve_abs_path(Path(raw_unified).expanduser() / prov)

    raw_home = _env_lookup(source, "CLI_PAIR_HOME")
    if raw_home:
        return _resolve_abs_path(Path(raw_home).expanduser() / kind / prov)

    return _resolve_abs_path(Path.home() / DEFAULT_CLI_PAIR_HOME_NAME / kind / prov)


def resolve_provider_runs_root(
    provider: str,
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    return resolve_provider_root(provider, "runs", explicit=explicit, env=env)


def resolve_provider_worktrees_root(
    provider: str,
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    return resolve_provider_root(provider, "worktrees", explicit=explicit, env=env)


def legacy_provider_root(provider: str, kind: str) -> Path | None:
    """Return the pre-monorepo legacy default root path for a provider, if one existed."""
    prov = provider.strip().lower()
    home = Path.home()
    if prov == "codex":
        if kind == "runs":
            return (home / ".gemini" / "codex-pair-runs").resolve()
        if kind == "worktrees":
            return (home / ".gemini" / "codex-pair-worktrees").resolve()
    elif prov == "claude":
        if kind == "runs":
            return (home / ".claude-pair" / "runs").resolve()
        if kind == "worktrees":
            return (home / ".claude-pair" / "worktrees").resolve()
    return None


def find_non_empty_legacy_root(
    provider: str,
    kind: str,
    *,
    active_root: Path | None = None,
) -> Path | None:
    """Return a non-empty legacy root path when it differs from `active_root` (read-only hint)."""
    try:
        legacy = legacy_provider_root(provider, kind)
        if legacy is None or not legacy.is_dir():
            return None
    except OSError:
        return None
    if active_root is not None:
        try:
            if os.path.normcase(str(legacy.resolve())) == os.path.normcase(str(active_root.resolve())):
                return None
        except OSError:
            pass
    try:
        if any(legacy.iterdir()):
            return legacy
    except OSError:
        return None
    return None


def resolve_schemas_dir() -> Path:
    """Locate the bundled `schemas/` directory in both monorepo and materialized `dist/` layouts."""
    here = Path(__file__).resolve().parent
    for candidate in (here.parent / "schemas", here.parent.parent / "schemas"):
        if candidate.is_dir():
            return candidate
    return here.parent.parent / "schemas"


def receipt_presets(schemas_dir: Path | None = None) -> dict[str, Path]:
    base = schemas_dir if schemas_dir is not None else resolve_schemas_dir()
    return {
        "review": base / "review-receipt.json",
        "task": base / "task-receipt.json",
    }


def detect_host_provider(env: Mapping[str, str] | None = None) -> str | None:
    """Detect the top-level host CLI provider from environment markers in fixed precedence order."""
    source = os.environ if env is None else env
    if _env_lookup(source, "ANTIGRAVITY_AGENT"):
        return "agy"
    if _env_lookup(source, "CLAUDECODE"):
        return "claude"
    if _env_lookup(source, "CODEX_THREAD_ID") or _env_lookup(source, "CODEX_SHELL"):
        return "codex"
    return None


def check_recursion_guard(
    target: str,
    *,
    allow_nested: bool = False,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Enforce hop-1 host self-detection and hop-2+ `PAIR_CALL_STACK` / `PAIR_MAX_DEPTH` guard.

    Returns the updated call stack list (joined with `:` in `build_child_env`).
    """
    source = os.environ if env is None else env
    clean_target = target.strip().lower()
    if not clean_target:
        raise ValueError("Target provider must be non-empty.")

    raw_stack = _env_lookup(source, "PAIR_CALL_STACK")
    stack = [entry.strip() for entry in raw_stack.split(":") if entry.strip()]
    origin_host = _env_lookup(source, "PAIR_ORIGIN_HOST").lower()

    if not stack:
        detected = detect_host_provider(source)
        if detected is not None:
            if not allow_nested and detected == clean_target:
                raise RuntimeError(
                    f"Recursion guard blocked self-invocation of '{clean_target}': "
                    f"detected top-level host '{detected}'. Pass --allow-nested to override."
                )
            return [detected, clean_target]
        return [clean_target]

    if not allow_nested:
        if clean_target in stack:
            raise RuntimeError(
                f"Recursion guard blocked invoking '{clean_target}': "
                f"already in PAIR_CALL_STACK ({':'.join(stack)}). "
                "Pass --allow-nested to override."
            )
        raw_max_depth = _env_lookup(source, "PAIR_MAX_DEPTH")
        max_depth = 1
        if raw_max_depth:
            try:
                max_depth = max(1, int(raw_max_depth))
            except ValueError:
                max_depth = 1
        delegated_depth = len(stack) - (1 if origin_host and stack[0] == origin_host else 0)
        if delegated_depth >= max_depth:
            raise RuntimeError(
                f"Recursion guard blocked invoking '{clean_target}': "
                f"PAIR_CALL_STACK depth {delegated_depth} reached PAIR_MAX_DEPTH ({max_depth}) "
                f"[{':'.join(stack)}]. Pass --allow-nested or raise PAIR_MAX_DEPTH to override."
            )

    return [*stack, clean_target]


def build_child_env(
    new_stack: list[str],
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build child CLI environment with all host markers scrubbed and `PAIR_CALL_STACK` updated."""
    source = os.environ if env is None else env
    child = dict(source)

    # Strip all foreign/parent host markers so downstream hop-1 checks cannot be misled.
    if sys.platform == "win32":
        strip_upper = {k.upper() for k in HOST_MARKER_ENV_KEYS}
        for key in [k for k in child if k.upper() in strip_upper]:
            child.pop(key, None)
    else:
        for key in HOST_MARKER_ENV_KEYS:
            child.pop(key, None)

    clean_entries = [entry for entry in new_stack if entry]
    child["PAIR_CALL_STACK"] = ":".join(clean_entries)

    # Record PAIR_ORIGIN_HOST ONLY from genuine prior delegation or fresh hop-1 host detection;
    # strip stale/crafted PAIR_ORIGIN_HOST when PAIR_CALL_STACK was empty so depth cannot be shaved.
    raw_prev_stack = _env_lookup(source, "PAIR_CALL_STACK")
    existing_origin = _env_lookup(source, "PAIR_ORIGIN_HOST").lower()
    if raw_prev_stack and existing_origin:
        child["PAIR_ORIGIN_HOST"] = existing_origin
    else:
        child.pop("PAIR_ORIGIN_HOST", None)
        if not raw_prev_stack and len(clean_entries) >= 2:
            detected = detect_host_provider(source)
            if detected and clean_entries[0] == detected:
                child["PAIR_ORIGIN_HOST"] = detected

    return child


def _windows_pathext() -> tuple[str, ...]:
    raw = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    exts = [ext.strip().lower() for ext in raw.split(";") if ext.strip()]
    return tuple(dict.fromkeys(exts)) if exts else (".com", ".exe", ".bat", ".cmd")


def _is_executable_file(path: str | Path) -> bool:
    p = Path(path).expanduser()
    if not p.is_file():
        return False
    if sys.platform == "win32":
        return p.suffix.lower() in _windows_pathext()
    return os.access(p, os.X_OK)


def _is_transient_replace_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in _WIN_RETRY_WINERRORS
    return isinstance(exc, PermissionError) or exc.errno in _WIN_RETRY_ERRNOS


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    max_attempts: int = 10,
    initial_delay: float = 0.01,
    max_delay: float = 0.1,
) -> None:
    """Atomically replace dst with src, retrying briefly on transient Windows lock errors."""
    delay = initial_delay
    for attempt in range(max_attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            should_retry = sys.platform == "win32" and _is_transient_replace_error(exc)
            if not should_retry or attempt + 1 >= max_attempts:
                raise
            time.sleep(delay)
            delay = min(max_delay, delay * 1.6)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    replaced = False
    try:
        tmp_path.write_text(data, encoding="utf-8")
        _replace_with_retry(tmp_path, path)
        replaced = True
    finally:
        if not replaced:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _one_line(text: str, limit: int = 160) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    if limit <= 3:
        return collapsed[: max(0, limit)]
    return collapsed[: limit - 3] + "..."


def _pid_alive_win32(
    pid_int: int,
    *,
    kernel32: Any | None = None,
    get_last_error: Any | None = None,
) -> bool:
    if pid_int <= 0 or pid_int > 0xFFFFFFFF:
        return False
    if kernel32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
    else:
        k32 = kernel32
    last_err_fn = get_last_error if get_last_error is not None else ctypes.get_last_error

    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid_int)
    if not handle:
        return int(last_err_fn()) == _ERROR_ACCESS_DENIED
    try:
        exit_code = ctypes.c_uint32(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return int(last_err_fn()) == _ERROR_ACCESS_DENIED
        return int(exit_code.value) == _STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _pid_alive(pid: Any) -> bool:
    try:
        if isinstance(pid, bool):
            return False
        pid_int = int(pid)
        if pid_int <= 0:
            return False
        if sys.platform == "win32":
            return _pid_alive_win32(pid_int)
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (ValueError, TypeError, OSError):
        return False


def _is_run_dir(path: Path) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    if _RUN_DIR_RE.match(path.name):
        return True
    return any(
        (path / marker).exists() for marker in ("meta.json", "live.json", "events.jsonl", "prompt.md")
    )


def _run_started_timestamp(path: Path) -> float:
    live = _read_json_safe(path / "live.json")
    if live and isinstance(live.get("started_at"), (int, float)):
        return float(live["started_at"])
    m = _RUN_DIR_RE.match(path.name)
    if m:
        try:
            return dt.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp()
        except ValueError:
            pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _run_sort_key(path: Path) -> tuple[float, str]:
    return (_run_started_timestamp(path), path.name)


def find_latest_run_dir(runs_root: Path, *, active_steerable_only: bool = False) -> Path:
    if not runs_root.is_dir():
        raise FileNotFoundError(f"Runs directory does not exist: {runs_root}")
    dirs = [p for p in runs_root.iterdir() if _is_run_dir(p)]
    if not dirs:
        raise FileNotFoundError(f"No run directories found under: {runs_root}")
    dirs.sort(key=_run_sort_key, reverse=True)
    if active_steerable_only:
        for d in dirs:
            if (d / "meta.json").exists():
                continue
            live = _read_json_safe(d / "live.json")
            if (
                live
                and (live.get("steerable") or live.get("interruptible"))
                and live.get("control_dir")
                and _pid_alive(live.get("wrapper_pid"))
            ):
                return d
    return dirs[0]


def _escape_cmd_meta_twice(match: re.Match[str]) -> str:
    ch = match.group(1)
    return "^^^^" if ch == "^" else f"^^^{ch}"


def _quote_windows_cmd_arg(arg: str) -> str:
    """Quote a single argument for invocation through `cmd.exe /d /s /c` into a .cmd/.bat shim."""
    if "\r" in arg or "\n" in arg or "\0" in arg:
        raise ValueError(
            "Refusing to pass newline or NUL characters through a Windows .cmd/.bat shim."
        )
    crt = subprocess.list2cmdline([arg])
    is_quoted = len(crt) >= 2 and crt[0] == '"' and crt[-1] == '"'
    if '"' not in arg and not any(ch in arg for ch in "%!^"):
        if is_quoted or not any(ch in arg for ch in "&|<>()"):
            return crt
    if '"' in arg and not any(ch in arg for ch in _CMD_UNSAFE_QUOTED_CHARS):
        return crt
    return _CMD_META_RE.sub(_escape_cmd_meta_twice, crt)


def _prepare_popen_command(cmd: list[str]) -> list[str] | str:
    """Prepare a command for subprocess.Popen, safely wrapping Windows .cmd/.bat shims."""
    if sys.platform != "win32" or not cmd or not cmd[0].lower().endswith((".cmd", ".bat")):
        return cmd
    exe = cmd[0]
    if any(ch in exe for ch in ('"', "\r", "\n", "\0")):
        raise ValueError(f"Unsafe characters in Windows batch executable path: {exe!r}")
    comspec = (os.environ.get("COMSPEC") or "cmd.exe").strip().strip('"')
    inner_parts = [f'"{exe}"', *(_quote_windows_cmd_arg(arg) for arg in cmd[1:])]
    return f'"{comspec}" /d /s /c "{" ".join(inner_parts)}"'


def _format_command_for_display(cmd: list[str]) -> str:
    if sys.platform == "win32":
        return subprocess.list2cmdline(cmd)
    return shlex.join(cmd)


def load_prompt(
    prompt: str | None,
    prompt_file: str | None,
    *,
    allow_empty_dry_run: bool = False,
) -> str:
    """Load prompt text from --prompt-file, --prompt, or stdin."""
    if prompt_file:
        return Path(prompt_file).expanduser().read_text(encoding="utf-8")
    if prompt is not None:
        if prompt == "-":
            return sys.stdin.read()
        return prompt
    if allow_empty_dry_run:
        return "<dry-run>"
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("Provide --prompt-file, --prompt, or pipe prompt via stdin.")


def resolve_images(images: list[str] | None) -> list[Path]:
    """Resolve and verify local image paths passed via --image."""
    resolved: list[Path] = []
    for raw in images or []:
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Image file does not exist: {p}")
        resolved.append(p)
    return resolved


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate text safely to at most max_bytes UTF-8 bytes without splitting code points."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def tail_text(path: Path, max_chars: int = 3000) -> str:
    if not path.exists():
        return ""
    data = path.read_text(encoding="utf-8", errors="replace")
    if len(data) <= max_chars:
        return data.strip()
    return "...(truncated)...\n" + data[-max_chars:].strip()


def configure_utf8_stdio() -> None:
    """Ensure stdout/stderr/stdin use UTF-8 with replacement on Windows consoles."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _popen_process_group_kwargs() -> dict[str, Any]:
    """Return subprocess.Popen kwargs that place the child in its own process group."""
    if sys.platform == "win32":
        return {
            "creationflags": getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", _WIN_CREATE_NEW_PROCESS_GROUP
            )
        }
    return {"start_new_session": True}


def _signal_process_group_interrupt(proc: subprocess.Popen[Any]) -> None:
    """Send a best-effort SIGINT (POSIX) or CTRL_BREAK_EVENT (Windows) to a child process group."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break is not None:
            try:
                os.kill(proc.pid, ctrl_break)
                return
            except (OSError, ValueError):
                pass
        # On headless Windows (no attached console), terminate the full tree so `.cmd` wrappers
        # do not leave descendant processes holding stdout/stderr pipes open.
        _force_kill_process_group(proc)
        return
    try:
        os.killpg(proc.pid, signal.SIGINT)
    except ProcessLookupError:
        pass


def _signal_process_group_graceful(proc: subprocess.Popen[Any]) -> None:
    """Send a best-effort graceful termination signal to a child process group."""
    if sys.platform == "win32":
        if proc.poll() is not None:
            return
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break is not None:
            try:
                os.kill(proc.pid, ctrl_break)
                return
            except (OSError, ValueError):
                pass
        try:
            proc.terminate()
        except OSError:
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def _force_kill_process_group(proc: subprocess.Popen[Any]) -> None:
    """Force-terminate a child process and its descendants."""
    if sys.platform == "win32":
        if proc.poll() is not None:
            return
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _terminate_process_group(proc: subprocess.Popen[Any], grace_seconds: float = 5.0) -> int:
    _signal_process_group_graceful(proc)
    try:
        return proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        _force_kill_process_group(proc)
        return proc.wait()


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
            except OSError:
                pass
    return total


def _format_bytes(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


def send_control_command(
    control_dir: Path,
    payload: dict[str, Any],
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send an atomic file-based control command (`status` / `steer` / `interrupt`) and wait for reply."""
    req_id = uuid.uuid4().hex
    req_path = control_dir / f"req-{req_id}.json"
    resp_path = control_dir / f"resp-{req_id}.json"
    _write_json_atomic(req_path, {"id": req_id, "expires_at": time.time() + timeout, **payload})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if resp_path.exists():
            data = _read_json_safe(resp_path)
            try:
                resp_path.unlink()
            except OSError:
                pass
            if data is None:
                raise RuntimeError(f"Malformed control response in {resp_path}")
            return data
        time.sleep(0.05)
    try:
        if req_path.exists():
            req_path.unlink()
    except OSError:
        pass
    raise TimeoutError(f"Timed out waiting for control response in {control_dir}")
