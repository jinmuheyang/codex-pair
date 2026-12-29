"""Codex CLI discovery, TOML config/profile parsing, desktop lock & isolation, and HTTPS preflight."""

from __future__ import annotations

import json
import os
import platform
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from pair_core.common import _env_path_or_default, _is_executable_file

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None

PROVIDER = "codex"
DEFAULT_BACKEND = "exec"
ACTIVE_WRITER_LOCK_MARKER = "already has an active writer"

CANDIDATE_CODEX_BINS: tuple[str, ...] = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    "/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/Codex.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    "/opt/homebrew/bin/codex",
    "/usr/local/bin/codex",
)

HEADLESS_BLOCKED_MCP_SERVERS: frozenset[str] = frozenset({"cua_repl", "node_repl"})
HEADLESS_BLOCKED_PLUGIN_NAMES: frozenset[str] = frozenset(
    {
        "browser",
        "chrome",
        "chrome-internal",
        "chrome-dev",
        "computer-use",
        "unified-computer-use",
        "record-and-replay",
    }
)


def is_active_writer_locked(text: str) -> bool:
    """Return True if stderr/error text reports a ChatGPT/Codex desktop active-writer lock."""
    return ACTIVE_WRITER_LOCK_MARKER in text.lower()


def _windows_candidate_codex_bins() -> list[str]:
    candidates: list[str] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    app_data = os.environ.get("APPDATA")
    user_profile = os.environ.get("USERPROFILE")
    program_files = os.environ.get("ProgramFiles") or os.environ.get("PROGRAMFILES")
    scoop_root = os.environ.get("SCOOP")
    if local_app_data:
        lad = Path(local_app_data)
        candidates.extend(
            [
                str(lad / "Programs" / "OpenAI" / "Codex" / "codex.exe"),
                str(lad / "Programs" / "Codex" / "codex.exe"),
                str(lad / "OpenAI" / "Codex" / "bin" / "codex.exe"),
            ]
        )
        # Windows Codex Desktop (MSIX/Store app) extracts versioned CLIs under
        # %LOCALAPPDATA%\OpenAI\Codex\bin\<hash>\codex.exe; prefer the newest build.
        codex_bin_root = lad / "OpenAI" / "Codex" / "bin"
        if codex_bin_root.is_dir():
            versioned: list[tuple[float, Path]] = []
            try:
                for child in codex_bin_root.iterdir():
                    exe = child / "codex.exe"
                    if child.is_dir() and exe.is_file():
                        try:
                            mtime = exe.stat().st_mtime
                        except OSError:
                            mtime = 0.0
                        versioned.append((mtime, exe))
            except OSError:
                pass
            versioned.sort(key=lambda item: item[0], reverse=True)
            candidates.extend(str(exe) for _, exe in versioned)
        candidates.append(str(lad / "Microsoft" / "WinGet" / "Links" / "codex.exe"))
    if scoop_root:
        candidates.append(str(Path(scoop_root) / "shims" / "codex.exe"))
    if user_profile:
        up = Path(user_profile)
        candidates.extend(
            [
                str(up / ".local" / "bin" / "codex.exe"),
                str(up / "scoop" / "shims" / "codex.exe"),
            ]
        )
    if program_files:
        candidates.append(str(Path(program_files) / "OpenAI" / "Codex" / "codex.exe"))
    if app_data:
        npm_dir = Path(app_data) / "npm"
        candidates.extend([str(npm_dir / "codex.exe"), str(npm_dir / "codex.cmd")])
    return candidates


def _unwrap_windows_codex_exe(shim_path: Path) -> str:
    """Resolve a Windows .cmd/.bat shim to its native codex.exe when available."""
    if shim_path.suffix.lower() not in (".cmd", ".bat"):
        return str(shim_path)
    sibling_exe = shim_path.with_suffix(".exe")
    if sibling_exe.is_file():
        return str(sibling_exe)
    if shim_path.name.lower() not in ("codex.cmd", "codex.bat"):
        return str(shim_path)

    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        targets = (
            ("codex-win32-arm64", "aarch64-pc-windows-msvc"),
            ("codex-win32-x64", "x86_64-pc-windows-msvc"),
        )
    else:
        targets = (
            ("codex-win32-x64", "x86_64-pc-windows-msvc"),
            ("codex-win32-arm64", "aarch64-pc-windows-msvc"),
        )

    parent = shim_path.parent
    for pkg, triple in targets:
        for exe in (
            parent
            / "node_modules"
            / "@openai"
            / "codex"
            / "node_modules"
            / "@openai"
            / pkg
            / "vendor"
            / triple
            / "codex"
            / "codex.exe",
            parent
            / "node_modules"
            / "@openai"
            / pkg
            / "vendor"
            / triple
            / "codex"
            / "codex.exe",
        ):
            if exe.is_file():
                return str(exe)
    return str(shim_path)


def find_codex_bin(explicit_bin: str | None = None) -> str:
    """Resolve the local Codex CLI executable path."""
    if explicit_bin:
        expanded = str(Path(explicit_bin).expanduser())
        if _is_executable_file(expanded):
            return expanded
        raise FileNotFoundError(f"Specified --codex-bin is not an executable file: {expanded}")

    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        expanded = str(Path(env_bin).expanduser())
        if _is_executable_file(expanded):
            return expanded
        raise FileNotFoundError(f"CODEX_BIN is not an executable file: {expanded}")

    if sys.platform == "win32":
        found_exe = shutil.which("codex.exe")
        if found_exe:
            return found_exe
        found = shutil.which("codex")
        if found and _is_executable_file(found):
            return _unwrap_windows_codex_exe(Path(found))
        for candidate in _windows_candidate_codex_bins():
            if _is_executable_file(candidate):
                return _unwrap_windows_codex_exe(Path(candidate))
    else:
        found = shutil.which("codex")
        if found:
            return found
        for candidate in CANDIDATE_CODEX_BINS:
            if _is_executable_file(candidate):
                return candidate

    raise FileNotFoundError(
        "Could not find `codex` CLI in PATH or standard macOS/Windows install locations "
        "(ChatGPT.app/Codex.app, Homebrew, WinGet, Scoop, or npm)."
    )


def validate_config_overrides(overrides: list[str] | None) -> list[str]:
    """Validate repeatable -c/--config key=value overrides."""
    cleaned: list[str] = []
    for raw in overrides or []:
        item = str(raw).strip()
        if not item or "=" not in item:
            raise ValueError(f"Invalid --config override (expected key=value): {raw!r}")
        key, _ = item.split("=", 1)
        if not key.strip():
            raise ValueError(f"Invalid --config override (empty key): {raw!r}")
        cleaned.append(item)
    return cleaned


def _strip_toml_comment(line: str) -> str:
    """Strip an unquoted `#` comment from a single TOML line."""
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:idx]
    return line


def _split_toml_path(raw: str) -> list[str]:
    """Split a dotted TOML key or table path, honoring quoted segments."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in raw.strip():
        if quote == '"':
            if escaped:
                buf.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quote = None
            else:
                buf.append(ch)
        elif quote == "'":
            if ch == "'":
                quote = None
            else:
                buf.append(ch)
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == ".":
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
            else:
                buf.append(ch)
    seg = "".join(buf).strip()
    if seg:
        parts.append(seg)
    return parts


def _split_key_value(line: str) -> tuple[str, str] | None:
    """Split a TOML `key = value` line at the first unquoted `=`."""
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "=":
                return line[:idx].strip(), line[idx + 1 :].strip()
    return None


def _parse_toml_scalar_fallback(raw_val: str) -> Any:
    """Parse common TOML scalar literals without external libraries."""
    val = raw_val.strip()
    if not val:
        return ""
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val[1:-1]
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1]
    lower = val.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    cleaned_num = val.replace("_", "")
    try:
        return int(cleaned_num, 0)
    except ValueError:
        pass
    try:
        return float(cleaned_num)
    except ValueError:
        pass
    if len(val) >= 2 and val[0] == "[" and val[-1] == "]":
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        buf: list[str] = []
        quote: str | None = None
        escaped = False
        for ch in inner:
            if quote == '"':
                buf.append(ch)
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    quote = None
            elif quote == "'":
                buf.append(ch)
                if ch == "'":
                    quote = None
            else:
                if ch in ('"', "'"):
                    quote = ch
                    buf.append(ch)
                elif ch == ",":
                    part = "".join(buf).strip()
                    if part:
                        items.append(_parse_toml_scalar_fallback(part))
                    buf = []
                else:
                    buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_toml_scalar_fallback(tail))
        return items
    return val


def _parse_toml_scalar(raw_val: str) -> Any:
    val = raw_val.strip()
    if tomllib is not None:
        try:
            parsed = tomllib.loads(f"v = {val}")
            if "v" in parsed:
                return parsed["v"]
        except Exception:
            pass
    return _parse_toml_scalar_fallback(val)


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal stdlib TOML subset parser for Python < 3.11 (tables, dotted keys, scalars)."""
    root: dict[str, Any] = {}
    current_table: dict[str, Any] = root

    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[[") and line.endswith("]]"):
            # Array of tables: keep current_table detached so keys don't corrupt parent tables
            current_table = {}
            continue
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip()
            parts = _split_toml_path(header)
            if not parts:
                continue
            target = root
            for seg in parts:
                nxt = target.get(seg)
                if not isinstance(nxt, dict):
                    nxt = {}
                    target[seg] = nxt
                target = nxt
            current_table = target
            continue

        kv = _split_key_value(line)
        if kv is None:
            continue
        raw_key, raw_val = kv
        key_parts = _split_toml_path(raw_key)
        if not key_parts:
            continue
        target = current_table
        for seg in key_parts[:-1]:
            nxt = target.get(seg)
            if not isinstance(nxt, dict):
                nxt = {}
                target[seg] = nxt
            target = nxt
        target[key_parts[-1]] = _parse_toml_scalar_fallback(raw_val)

    return root


def parse_toml_text(text: str) -> dict[str, Any]:
    """Parse TOML text using stdlib tomllib (3.11+) or the built-in Python 3.9/3.10 fallback."""
    if tomllib is not None:
        parsed = tomllib.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    return _parse_toml_fallback(text)


def _merge_nested_tables(dst: dict[str, dict[str, Any]], src: Any) -> None:
    if not isinstance(src, dict):
        return
    for key, val in src.items():
        if isinstance(key, str) and isinstance(val, dict):
            merged = dict(dst.get(key, {}))
            merged.update(val)
            dst[key] = merged


def _load_effective_codex_config(profile: str | None = None) -> dict[str, Any]:
    """Load merged effective fields from $CODEX_HOME/config.toml and optional profile."""
    codex_home = _env_path_or_default("CODEX_HOME", Path.home() / ".codex")
    config_path = codex_home / "config.toml"

    effective: dict[str, Any] = {
        "model_provider": None,
        "model_providers": {},
        "plugins": {},
        "mcp_servers": {},
    }

    def _merge_cfg(cfg: Any) -> None:
        if not isinstance(cfg, dict):
            return
        pname = cfg.get("model_provider")
        if isinstance(pname, str) and pname.strip():
            effective["model_provider"] = pname.strip()
        _merge_nested_tables(effective["model_providers"], cfg.get("model_providers"))
        _merge_nested_tables(effective["plugins"], cfg.get("plugins"))
        _merge_nested_tables(effective["mcp_servers"], cfg.get("mcp_servers"))

    base_cfg: Any = None
    if config_path.is_file():
        try:
            base_cfg = parse_toml_text(config_path.read_text(encoding="utf-8"))
        except Exception:
            base_cfg = None
        _merge_cfg(base_cfg)

    if profile:
        # Classic [profiles.<name>] table in config.toml
        if isinstance(base_cfg, dict):
            profiles_tbl = base_cfg.get("profiles")
            if isinstance(profiles_tbl, dict):
                _merge_cfg(profiles_tbl.get(profile))
        # V2 layered $CODEX_HOME/<name>.config.toml
        profile_path = codex_home / f"{profile}.config.toml"
        if profile_path.is_file():
            try:
                _merge_cfg(parse_toml_text(profile_path.read_text(encoding="utf-8")))
            except Exception:
                pass

    return effective


def resolve_headless_desktop_overrides(
    profile: str | None = None,
    config_overrides: list[str] | None = None,
) -> list[str]:
    """Return targeted `-c` overrides disabling configured desktop GUI / browser-control MCPs and plugins.

    Only emits overrides for servers/plugins actually present and enabled in active Codex config so older
    CLI builds or minimal configs never fail on unknown tables or incomplete `mcp_servers.<name>` definitions.
    Explicit caller `-c` overrides on the same key always take precedence.
    """
    effective = _load_effective_codex_config(profile=profile)

    explicit_keys: set[tuple[str, ...]] = set()
    for item in config_overrides or []:
        if "=" not in item:
            continue
        raw_k, _ = item.split("=", 1)
        parts = tuple(_split_toml_path(raw_k))
        if parts:
            explicit_keys.add(parts)

    overrides: list[str] = []

    mcp_servers: dict[str, dict[str, Any]] = effective["mcp_servers"]
    for server_name in sorted(mcp_servers.keys()):
        if server_name not in HEADLESS_BLOCKED_MCP_SERVERS:
            continue
        entry = mcp_servers[server_name]
        if entry.get("enabled") is False:
            continue
        if ("mcp_servers", server_name, "enabled") in explicit_keys:
            continue
        overrides.append(f"mcp_servers.{server_name}.enabled=false")

    plugins: dict[str, dict[str, Any]] = effective["plugins"]
    for plugin_id in sorted(plugins.keys()):
        base_name = plugin_id.split("@", 1)[0]
        if base_name not in HEADLESS_BLOCKED_PLUGIN_NAMES:
            continue
        if "." in plugin_id:
            continue
        entry = plugins[plugin_id]
        if entry.get("enabled") is False:
            continue
        if ("plugins", plugin_id, "enabled") in explicit_keys:
            continue
        # Codex CLI `-c` parses dotted paths literally without TOML quote-unwrapping on plugin IDs.
        overrides.append(f"plugins.{plugin_id}.enabled=false")

    return overrides


def resolve_preflight_targets(
    profile: str | None = None,
    config_overrides: list[str] | None = None,
) -> tuple[str, ...]:
    """Resolve HTTPS preflight URLs from active ~/.codex config, profile, -c overrides, or defaults."""
    default_targets = (
        "https://chatgpt.com/backend-api/ps/mcp",
        "https://api.openai.com/v1/models",
    )

    effective = _load_effective_codex_config(profile=profile)
    provider_name: str | None = effective["model_provider"]
    providers: dict[str, dict[str, Any]] = effective["model_providers"]

    for item in config_overrides or []:
        if "=" not in item:
            continue
        k, raw_v = item.split("=", 1)
        key = k.strip()
        parsed_v = _parse_toml_scalar(raw_v)
        if key == "model_provider" and isinstance(parsed_v, str) and parsed_v.strip():
            provider_name = parsed_v.strip()
        elif key.startswith("model_providers.") and key.endswith(".base_url"):
            parts = _split_toml_path(key)
            if len(parts) == 3 and isinstance(parsed_v, str) and parsed_v.strip():
                pname = parts[1].strip("\"'")
                if pname:
                    p_entry = dict(providers.get(pname, {}))
                    p_entry["base_url"] = parsed_v.strip()
                    providers[pname] = p_entry

    base_url: str | None = None
    if provider_name and provider_name in providers:
        candidate = providers[provider_name].get("base_url")
        if isinstance(candidate, str):
            candidate = candidate.strip()
            if candidate.startswith(("http://", "https://")):
                base_url = candidate

    if not base_url:
        env_base = (os.environ.get("OPENAI_BASE_URL") or "").strip()
        if env_base.startswith(("http://", "https://")):
            base_url = env_base

    if not base_url:
        return default_targets

    trimmed = base_url.rstrip("/")
    parsed = urllib.parse.urlparse(trimmed)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else trimmed
    candidates: list[str] = []
    for url in (f"{trimmed}/models", trimmed, origin):
        if url and url not in candidates:
            candidates.append(url)
    return tuple(candidates)


def preflight_network_check(
    timeout: float = 5.0,
    profile: str | None = None,
    config_overrides: list[str] | None = None,
) -> tuple[bool, str]:
    """Verify real HTTP(S) reachability to the configured Codex endpoint before spawning Codex."""
    targets = resolve_preflight_targets(profile=profile, config_overrides=config_overrides)
    errors: list[str] = []
    for url in targets:
        host = urllib.parse.urlparse(url).hostname or url
        req = urllib.request.Request(url, headers={"User-Agent": "codex-pair-preflight/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return True, f"{host} reachable (HTTP {resp.status})"
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read(256).decode("utf-8", errors="replace").strip()
            except OSError:
                body = ""
            has_upstream_headers = bool(exc.headers and (exc.headers.get("cf-ray") or exc.headers.get("server")))
            is_blocked = (
                "not allowed by policy" in body.lower()
                or exc.code == 407
                or (exc.code in (502, 503, 504) and not has_upstream_headers)
            )
            if is_blocked:
                errors.append(f"{host}: HTTP {exc.code} ({body or 'blocked'})")
                continue
            return True, f"{host} reachable (HTTP {exc.code})"
        except (urllib.error.URLError, OSError) as exc:
            errors.append(f"{host}: {exc}")
    return False, "; ".join(errors)


def inspect_config() -> dict[str, Any]:
    """Read-only inspection of `$CODEX_HOME/config.toml`, headless overrides, and non-blocking auth hints."""
    codex_home = _env_path_or_default("CODEX_HOME", Path.home() / ".codex")
    config_path = codex_home / "config.toml"
    config_exists = config_path.is_file()

    warnings: list[str] = []
    errors: list[str] = []
    notes: list[str] = []

    if config_exists:
        try:
            text = config_path.read_text(encoding="utf-8")
            parse_toml_text(text)
        except Exception as exc:
            errors.append(f"Invalid TOML in {config_path}: {exc}")

    try:
        overrides = resolve_headless_desktop_overrides()
        if overrides:
            notes.append(
                f"Headless isolation will disable {len(overrides)} desktop/browser plugin or MCP entry(ies) by default."
            )
    except Exception as exc:
        warnings.append(f"Could not evaluate headless desktop overrides: {exc}")

    try:
        targets = resolve_preflight_targets()
        if targets:
            host = urllib.parse.urlparse(targets[0]).hostname
            if host and host not in ("chatgpt.com", "api.openai.com"):
                notes.append(f"Configured custom API host: {host}")
    except Exception:
        pass

    has_auth_file = (codex_home / "auth.json").is_file()
    has_api_key = bool(os.environ.get("OPENAI_API_KEY", "").strip())
    if not (has_auth_file or has_api_key):
        notes.append(
            "No $CODEX_HOME/auth.json or OPENAI_API_KEY detected; confirm sign-in via "
            "`codex login` or `codex doctor` (macOS Keychain auth may not use auth.json)."
        )

    return {
        "config_path": str(config_path),
        "config_exists": config_exists,
        "warnings": warnings,
        "errors": errors,
        "notes": notes,
    }
