"""Bounded, low-redundancy live progress emitter for terminal panels (`--progress compact|full|off`).

Tails `events.jsonl` from a lightweight daemon thread and writes flushed single-line milestones
to `stderr`, keeping `stdout` strictly reserved for the final structured run summary and report.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Optional, TextIO

from .common import _one_line
from .watch import format_watch_command

PROGRESS_MODES: tuple[str, ...] = ("compact", "full", "off")
DEFAULT_PROGRESS_MODE = "compact"

DEFAULT_MAX_BODY_LINES = 25
DEFAULT_MAX_BYTES = 3600
DEFAULT_ACTIVITY_INTERVAL_SECONDS = 5.0
DEFAULT_REASONING_INTERVAL_SECONDS = 12.0
DEFAULT_HEARTBEAT_SECONDS = 30.0
DEFAULT_THROTTLED_HEARTBEAT_SECONDS = 60.0
DEFAULT_MAX_POST_CAP_HEARTBEATS = 5
DEFAULT_LINE_MAX_CHARS = 115
DEFAULT_POLL_INTERVAL_SECONDS = 0.25

_SHELL_WRAPPER_RE = re.compile(
    r"^(?:/(?:usr/)?bin/)?(?:zsh|bash|sh)\s+(?:-[a-zA-Z]*c)\s+(.+)$",
    re.DOTALL,
)
_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:set\s+-[a-zA-Z]+(?:\s+\S+)?|printf\s+['\"]%s\\n['\"]\s+['\"]---[^'\"]*---['\"]|echo\s+['\"]---[^'\"]*---['\"])\s*;?$"
)
_BOILERPLATE_PREFIX_RE = re.compile(
    r"^(?:(?:set\s+-[a-zA-Z]+(?:\s+\S+)?|printf\s+['\"]%s\\n['\"]\s+['\"]---[^'\"]*---['\"]|echo\s+['\"]---[^'\"]*---['\"])\s*;\s*)+"
)

# Secret redaction patterns applied to every command / error preview before writing to stderr
_URL_WITH_CREDS_OR_QUERY_RE = re.compile(r"(https?://)([^\s'\"`]+)")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization\s*:\s*)(?:(?:bearer|basic|token)\s+)?([^\s'\"`]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(bearer|basic)\s+([A-Za-z0-9._~+/=-]{6,})")
_SECRET_ENV_ASSIGN_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH|COOKIE|CREDENTIAL)[A-Za-z0-9_]*)=('[^']*'|\"[^\"]*\"|\S+)",
    re.IGNORECASE,
)
_SECRET_FLAG_VALUE_RE = re.compile(
    r"(?i)((?:--?(?:token|api[-_]?key|secret|password|passwd|auth|cookie|header|user)|(?<!\w)-[Hu])(?:\s+|=))('[^']*'|\"[^\"]*\"|\S+)"
)
_KNOWN_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|AIza[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{10,})"
)

EventFormatter = Callable[[dict[str, Any], str], tuple[Optional[str], Optional[str]]]


def resolve_progress_mode(
    explicit: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve effective progress mode: CLI flag > `CLI_PAIR_PROGRESS` env > `'compact'`."""
    if explicit is not None and str(explicit).strip():
        val = str(explicit).strip().lower()
        if val in PROGRESS_MODES:
            return val
        raise ValueError(
            f"Invalid --progress mode {explicit!r}. Expected one of: {', '.join(PROGRESS_MODES)}."
        )

    source = os.environ if env is None else env
    raw_env = str(source.get("CLI_PAIR_PROGRESS", "")).strip().lower()
    if not raw_env:
        return DEFAULT_PROGRESS_MODE
    if raw_env in PROGRESS_MODES:
        return raw_env
    if raw_env in ("0", "false", "no", "none", "quiet"):
        return "off"
    if raw_env in ("1", "true", "yes"):
        return "compact"
    raise ValueError(
        f"Invalid CLI_PAIR_PROGRESS={raw_env!r}. Expected one of: {', '.join(PROGRESS_MODES)}."
    )


def _format_count_short(value: Any) -> str:
    if not isinstance(value, int) or isinstance(value, bool):
        return "?"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def _sanitize_url_match(match: re.Match[str]) -> str:
    scheme = match.group(1)
    rest = match.group(2)
    # Strip trailing punctuation not part of the URL
    trailing = ""
    while rest and rest[-1] in "),;":
        trailing = rest[-1] + trailing
        rest = rest[:-1]
    authority_and_path = rest.split("?", 1)[0].split("#", 1)[0]
    had_query_or_frag = ("?" in rest) or ("#" in rest)
    if "/" in authority_and_path:
        authority, path = authority_and_path.split("/", 1)
        path_part = "/" + path
    else:
        authority, path_part = authority_and_path, ""
    if "@" in authority:
        host_part = authority.rsplit("@", 1)[1]
        authority = f"<redacted>@{host_part}"
    suffix = "?<redacted>" if had_query_or_frag else ""
    return f"{scheme}{authority}{path_part}{suffix}{trailing}"


def redact_preview_text(text: str) -> str:
    """Redact credentials, bearer/API tokens, sensitive flag values, and URL secrets from previews."""
    if not text:
        return ""
    out = _URL_WITH_CREDS_OR_QUERY_RE.sub(_sanitize_url_match, text)
    out = _AUTH_HEADER_RE.sub(r"\1<redacted>", out)
    out = _SECRET_FLAG_VALUE_RE.sub(r"\1<redacted>", out)
    out = _SECRET_ENV_ASSIGN_RE.sub(r"\1=<redacted>", out)
    out = _BEARER_TOKEN_RE.sub(r"\1 <redacted>", out)
    out = _KNOWN_TOKEN_PREFIX_RE.sub("<redacted>", out)
    return out


def _strip_shell_wrapper(cmd: str) -> str:
    """Unwrap `/bin/zsh -lc '...'` wrappers and skip leading shell boilerplate lines."""
    text = cmd.strip()
    unwrapped = text
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = []
    if (
        len(tokens) >= 3
        and Path(tokens[0]).name in ("sh", "bash", "zsh")
        and re.match(r"^-[a-zA-Z]*c$", tokens[1])
    ):
        unwrapped = tokens[2].strip() or text
    else:
        m = _SHELL_WRAPPER_RE.match(text)
        if m:
            inner = m.group(1).strip()
            if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ("'", '"'):
                inner = inner[1:-1]
            elif inner and inner[0] in ("'", '"'):
                inner = inner[1:]
            unwrapped = inner.strip() or text

    # For multiline shell snippets, pick the first meaningful non-boilerplate line
    lines = [ln.strip() for ln in unwrapped.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    for ln in lines:
        cleaned = _BOILERPLATE_PREFIX_RE.sub("", ln).strip()
        if cleaned and not _BOILERPLATE_LINE_RE.match(cleaned):
            return cleaned
    return lines[0] if lines else unwrapped


def _short_path(raw: str, *, cwd: Path | None = None) -> str:
    text = raw.strip()
    if not text:
        return ""
    if cwd is not None:
        try:
            rel = Path(text).resolve().relative_to(cwd.resolve())
            return rel.as_posix()
        except (OSError, ValueError):
            pass
    parts = [p for p in text.replace("\\", "/").split("/") if p]
    if len(parts) <= 3:
        return "/".join(parts)
    return ".../" + "/".join(parts[-2:])


def _extract_agy_tool_target(params: Any, *, cwd: Path | None = None) -> str:
    if not isinstance(params, dict):
        return ""
    for key in (
        "CommandLine",
        "command",
        "cmd",
        "AbsolutePath",
        "TargetFile",
        "Path",
        "path",
        "file_path",
        "DirectoryPath",
        "SearchPath",
        "Query",
        "Pattern",
        "pattern",
    ):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            if key in ("CommandLine", "command", "cmd"):
                return redact_preview_text(_strip_shell_wrapper(val))
            if "Path" in key or "File" in key or key in ("path", "file_path"):
                return _short_path(val, cwd=cwd)
            return redact_preview_text(val.strip())
    return ""


def _summarize_usage_fragment(usage: Any, cost_usd: Any = None) -> str:
    parts: list[str] = []
    if isinstance(usage, dict):
        src = usage.get("total") if isinstance(usage.get("total"), dict) else usage
        in_t = src.get("input_tokens") if "input_tokens" in src else src.get("inputTokens")
        cached_t = (
            src.get("cache_read_input_tokens")
            if "cache_read_input_tokens" in src
            else (
                src.get("cache_read_tokens")
                if "cache_read_tokens" in src
                else (
                    src.get("cached_input_tokens")
                    if "cached_input_tokens" in src
                    else src.get("cachedInputTokens")
                )
            )
        )
        out_t = src.get("output_tokens") if "output_tokens" in src else src.get("outputTokens")
        if isinstance(in_t, int) and not isinstance(in_t, bool):
            parts.append(f"in={_format_count_short(in_t)}")
        if isinstance(cached_t, int) and not isinstance(cached_t, bool) and cached_t > 0:
            parts.append(f"cached={_format_count_short(cached_t)}")
        if isinstance(out_t, int) and not isinstance(out_t, bool):
            parts.append(f"out={_format_count_short(out_t)}")
    if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool) and cost_usd >= 0:
        parts.append(f"cost=${float(cost_usd):.4f}")
    return " ".join(parts)


def classify_compact_event(
    provider: str,
    obj: dict[str, Any],
    *,
    cwd: Path | None = None,
) -> tuple[str, str | None, str | None]:
    """Classify a raw JSONL event for `compact` progress mode.

    Returns `(kind, text_without_ts, step_hint)` where `kind` is one of:
    - `"skip"`: suppressed as redundant/noisy (may still carry `step_hint`)
    - `"milestone"`: always-show high-signal event (session init, file edits, errors, controls)
    - `"activity"`: throttled work progress (commands, file reads/searches)
    - `"reasoning"`: slower-throttled thinking status
    - `"result"`: terminal turn completion (handled by reserved closing summary)
    """
    etype = obj.get("type")

    # Shared synthetic wrapper events
    if etype == "worker.steered":
        msg = _one_line(redact_preview_text(str(obj.get("message") or "")), 80)
        return "milestone", f"🧭 steer: {msg}", "已注入纠偏"
    if etype == "worker.interrupt_requested":
        return "milestone", "🛑 已请求中断 (interrupt)", "正在中断"
    if etype == "worker.idle_timeout":
        secs = obj.get("idle_timeout_seconds", "?")
        return "milestone", f"⏱️ 静默超时 ({secs}s 无新事件)", "静默超时"

    if provider == "codex":
        return _classify_codex_event(obj, cwd=cwd)
    if provider == "claude":
        return _classify_claude_event(obj, cwd=cwd)
    if provider == "agy":
        return _classify_agy_event(obj, cwd=cwd)
    return "skip", None, None


def _classify_codex_item(
    item: dict[str, Any],
    *,
    completed: bool,
    cwd: Path | None = None,
) -> tuple[str, str | None, str | None]:
    itype = str(item.get("type") or "")
    if not completed:
        if itype in ("command_execution", "commandExecution"):
            cmd = redact_preview_text(_strip_shell_wrapper(str(item.get("command") or "")))
            return "activity", f"⚙️ 命令: {_one_line(cmd, 88)}", f"执行命令: {_one_line(cmd, 45)}"
        if itype in ("file_change", "fileChange", "patch"):
            return "skip", None, "编辑文件"
        if itype in ("agent_message", "agentMessage", "reasoning"):
            return "skip", None, "思考中"
        if itype:
            return "activity", f"🔧 {itype}", itype
        return "skip", None, None

    # Completed item
    if itype in ("command_execution", "commandExecution"):
        exit_code = item.get("exit_code") if "exit_code" in item else item.get("exitCode")
        if exit_code is not None and exit_code != 0:
            cmd = redact_preview_text(_strip_shell_wrapper(str(item.get("command") or "")))
            return "milestone", f"❌ 命令失败 (exit={exit_code}): {_one_line(cmd, 74)}", "分析失败"
        return "skip", None, "思考/规划"
    if itype in ("file_change", "fileChange", "patch"):
        changes = item.get("changes")
        paths = (
            [_short_path(str(c.get("path")), cwd=cwd) for c in changes if isinstance(c, dict) and c.get("path")]
            if isinstance(changes, list)
            else []
        )
        if paths:
            preview = ", ".join(paths[:3]) + (f" 等{len(paths)}个" if len(paths) > 3 else "")
        else:
            preview = _one_line(str(item.get("path") or "workspace"), 76)
        return "milestone", f"📝 编辑: {preview}", "思考/规划"
    if itype == "error":
        msg = _one_line(redact_preview_text(str(item.get("message") or item.get("text") or "")), 88)
        return "milestone", f"⚠️ 错误: {msg}", "处理错误"
    if itype == "reasoning":
        raw_text = item.get("text")
        if not raw_text:
            summary = item.get("summary")
            if isinstance(summary, list):
                raw_text = " ".join(str(x) for x in summary)
            elif summary:
                raw_text = str(summary)
        txt = _one_line(redact_preview_text(str(raw_text or "")), 84)
        return ("reasoning", f"🧠 {txt}", "思考中") if txt else ("skip", None, "思考中")
    if itype in ("agent_message", "agentMessage"):
        return "skip", None, "整理结论"
    return "skip", None, None


def _classify_codex_event(obj: dict[str, Any], *, cwd: Path | None = None) -> tuple[str, str | None, str | None]:
    etype = obj.get("type")
    if etype == "thread.started":
        tid = str(obj.get("thread_id") or "unknown")
        return "milestone", f"🧵 thread={tid}", "思考/规划"
    if etype == "turn.started":
        return "skip", None, "思考/规划"
    if etype == "item.started":
        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
        return _classify_codex_item(item, completed=False, cwd=cwd)
    if etype == "item.completed":
        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
        return _classify_codex_item(item, completed=True, cwd=cwd)
    if etype in ("error", "turn.failed"):
        msg = _one_line(redact_preview_text(str(obj.get("message") or obj.get("error") or "")), 88)
        return "milestone", f"⚠️ 错误: {msg}", "发生错误"
    if etype == "turn.completed":
        frag = _summarize_usage_fragment(obj.get("usage"))
        return "result", frag or None, "已完成"

    # app-server JSON-RPC notifications
    method = obj.get("method")
    params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
    if method == "thread/started":
        thread = params.get("thread") if isinstance(params.get("thread"), dict) else {}
        tid = str(params.get("threadId") or thread.get("id") or "unknown")
        return "milestone", f"🧵 thread={tid}", "思考/规划"
    if method == "turn/started":
        return "skip", None, "思考/规划"
    if method == "item/started":
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        return _classify_codex_item(item, completed=False, cwd=cwd)
    if method == "item/completed":
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        return _classify_codex_item(item, completed=True, cwd=cwd)
    if method == "error":
        err = params.get("error") if isinstance(params.get("error"), dict) else {}
        msg = _one_line(redact_preview_text(str(err.get("message") or params)), 84)
        suffix = " (retry)" if params.get("willRetry") else ""
        return "milestone", f"⚠️ 错误{suffix}: {msg}", "处理错误"
    if method == "turn/completed":
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        tstatus = str(turn.get("status") or "completed")
        return "result", f"status={tstatus}" if tstatus != "completed" else None, tstatus
    if method == "thread/tokenUsage/updated":
        return "skip", None, None
    return "skip", None, None


def _classify_claude_event(obj: dict[str, Any], *, cwd: Path | None = None) -> tuple[str, str | None, str | None]:
    etype = obj.get("type")
    if etype == "system":
        subtype = str(obj.get("subtype") or "")
        if subtype == "init":
            sid = str(obj.get("session_id") or "unknown")
            model = str(obj.get("model") or "")
            detail = f" (model={model})" if model else ""
            return "milestone", f"🧵 session={sid}{detail}", "思考/规划"
        if subtype == "thinking_tokens":
            return "skip", None, "思考中"
        if subtype in ("hook_started", "hook_response") and (obj.get("outcome") == "error" or obj.get("is_error")):
            msg = _one_line(redact_preview_text(str(obj.get("stderr") or obj.get("error") or "")), 84)
            return "milestone", f"⚠️ Hook 异常: {msg}", None
        return "skip", None, None

    if etype == "assistant":
        msg = obj.get("message")
        if not isinstance(msg, dict):
            return "skip", None, None
        content = msg.get("content")
        if not isinstance(content, list):
            return "skip", None, "整理结论"

        edits: list[str] = []
        commands: list[str] = []
        reads: list[str] = []
        other_tools: list[str] = []
        thinking_text = ""

        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                name = str(block.get("name") or "tool")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                if name in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
                    target = _short_path(
                        str(inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or ""),
                        cwd=cwd,
                    )
                    edits.append(target or name)
                elif name == "Bash":
                    cmd = redact_preview_text(_strip_shell_wrapper(str(inp.get("command") or "")))
                    if cmd:
                        commands.append(_one_line(cmd, 80))
                elif name in ("Read", "Glob", "Grep"):
                    raw_t = str(inp.get("file_path") or inp.get("pattern") or inp.get("path") or "")
                    target = _short_path(raw_t, cwd=cwd) if name == "Read" else _one_line(redact_preview_text(raw_t), 50)
                    reads.append(f"{name}({target})" if target else name)
                elif name == "StructuredOutput":
                    other_tools.append("StructuredOutput")
                else:
                    other_tools.append(name)
            elif btype == "thinking" and not thinking_text:
                thinking_text = _one_line(redact_preview_text(str(block.get("thinking") or block.get("text") or "")), 84)

        if edits:
            preview = ", ".join(edits[:3]) + (f" 等{len(edits)}个" if len(edits) > 3 else "")
            return "milestone", f"📝 编辑: {preview}", f"编辑 {edits[0]}"
        if commands:
            suffix = f" (+{len(commands) - 1} 条)" if len(commands) > 1 else ""
            return "activity", f"⚙️ 命令: {commands[0]}{suffix}", f"执行命令: {_one_line(commands[0], 40)}"
        if reads:
            preview = ", ".join(reads[:2]) + (f" (+{len(reads) - 2})" if len(reads) > 2 else "")
            return "activity", f"🔍 {preview}", "阅读/检索代码"
        if other_tools:
            if other_tools == ["StructuredOutput"]:
                return "activity", "📋 生成结构化回执", "生成结构化输出"
            preview = ", ".join(other_tools[:3]) + (f" (+{len(other_tools) - 3})" if len(other_tools) > 3 else "")
            return "activity", f"🔧 调用工具: {preview}", f"调用 {other_tools[0]}"
        if thinking_text:
            return "reasoning", f"🧠 {thinking_text}", "思考中"
        return "skip", None, "整理结论"

    if etype == "user":
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                    err_txt = _one_line(redact_preview_text(str(block.get("content") or "tool error")), 84)
                    return "milestone", f"❌ 工具错误: {err_txt}", "处理错误"
        return "skip", None, "思考/规划"

    if etype == "error":
        err = _one_line(redact_preview_text(str(obj.get("error") or obj.get("message") or "")), 88)
        return "milestone", f"⚠️ 错误: {err}", "发生错误"

    if etype == "result":
        frag = _summarize_usage_fragment(obj.get("usage"), obj.get("total_cost_usd"))
        is_err = bool(obj.get("is_error"))
        subtype = str(obj.get("subtype") or "")
        if is_err and subtype:
            frag = f"{subtype} {frag}".strip()
        return "result", frag or None, "已完成" if not is_err else (subtype or "error")

    return "skip", None, None


def _classify_agy_event(obj: dict[str, Any], *, cwd: Path | None = None) -> tuple[str, str | None, str | None]:
    ev = obj.get("event")
    if ev == "init":
        init_obj = obj.get("init") if isinstance(obj.get("init"), dict) else {}
        cid = str(obj.get("conversation_id") or init_obj.get("conversation_id") or "unknown")
        model = str(init_obj.get("model") or "")
        detail = f" (model={model})" if model else ""
        return "milestone", f"🧵 conversation={cid}{detail}", "思考/规划"

    if ev == "step_update":
        su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
        step_type = su.get("step_type")
        state = su.get("state")
        if step_type == "tool":
            tool_name = str(su.get("tool_name") or "tool")
            ti = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            if state == "ACTIVE":
                target = _extract_agy_tool_target(ti.get("parameters"), cwd=cwd)
                low_name = tool_name.lower()
                if any(tok in low_name for tok in ("write", "edit", "replace", "patch")):
                    label = target or tool_name
                    return "milestone", f"📝 编辑: {_one_line(label, 84)}", f"编辑 {_one_line(label, 40)}"
                if "command" in low_name or low_name in ("bash", "shell"):
                    label = target or tool_name
                    return "activity", f"⚙️ 命令: {_one_line(label, 84)}", f"执行命令: {_one_line(label, 40)}"
                if any(tok in low_name for tok in ("read", "view", "grep", "find", "list", "search")):
                    label = f"{tool_name}({target})" if target else tool_name
                    return "activity", f"🔍 {_one_line(label, 88)}", "阅读/检索代码"
                label = f"{tool_name}: {target}" if target else tool_name
                return "activity", f"🔧 {_one_line(label, 88)}", f"调用 {tool_name}"
            if state == "ERROR":
                err_obj = ti.get("error") if isinstance(ti.get("error"), dict) else {}
                msg = _one_line(redact_preview_text(str(err_obj.get("message") or "tool error")), 80)
                return "milestone", f"❌ {tool_name} 失败: {msg}", f"{tool_name} 失败"
        if step_type == "agent_response" and state == "DONE":
            return "skip", None, "整理结论"
        return "skip", None, None

    if ev == "result":
        res = obj.get("result") if isinstance(obj.get("result"), dict) else {}
        frag = _summarize_usage_fragment(res.get("usage"))
        status = str(res.get("status") or "")
        if status and status != "SUCCESS":
            frag = f"status={status} {frag}".strip()
        return "result", frag or None, status or "已完成"

    return "skip", None, None


def _clip_line_to_utf8_bytes(line: str, max_bytes: int) -> str | None:
    """Fit `line + '\\n'` strictly inside `max_bytes` UTF-8 bytes, returning None if impossible."""
    if max_bytes <= 1:
        return None
    raw = (line + "\n").encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return line
    target = max_bytes - 1  # reserve newline
    ellipsis = "…"
    ell_bytes = len(ellipsis.encode("utf-8"))
    if target <= ell_bytes:
        return None
    cut = raw[: target - ell_bytes].decode("utf-8", errors="ignore").rstrip()
    if not cut:
        return None
    return cut + ellipsis


class LiveProgressEmitter:
    """Thread-safe daemon progress tailer emitting strictly byte-bounded live updates to `stderr`."""

    def __init__(
        self,
        *,
        provider: str,
        action: str,
        mode: str,
        backend: str,
        cwd: Path,
        run_dir: Path,
        events_path: Path,
        format_event_line: EventFormatter,
        entrypoint: Path | None = None,
        prefix_args: tuple[str, ...] = (),
        worktree_path: str | None = None,
        progress_mode: str = DEFAULT_PROGRESS_MODE,
        stream: TextIO | None = None,
        max_body_lines: int = DEFAULT_MAX_BODY_LINES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        activity_interval: float = DEFAULT_ACTIVITY_INTERVAL_SECONDS,
        reasoning_interval: float = DEFAULT_REASONING_INTERVAL_SECONDS,
        heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
        throttled_heartbeat_seconds: float = DEFAULT_THROTTLED_HEARTBEAT_SECONDS,
        max_post_cap_heartbeats: int = DEFAULT_MAX_POST_CAP_HEARTBEATS,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    ) -> None:
        self.provider = provider
        self.action = action
        self.mode = mode
        self.backend = backend
        self.cwd = cwd
        self.run_dir = run_dir
        self.events_path = events_path
        self.format_event_line = format_event_line
        self.entrypoint = entrypoint
        self.prefix_args = prefix_args
        self.worktree_path = worktree_path
        self.progress_mode = progress_mode
        self._explicit_stream = stream

        self.max_body_lines = max(0, int(max_body_lines))
        self.max_bytes = max(0, int(max_bytes))
        self.activity_interval = activity_interval
        self.reasoning_interval = reasoning_interval
        self.heartbeat_seconds = heartbeat_seconds
        self.throttled_heartbeat_seconds = throttled_heartbeat_seconds
        self.max_post_cap_heartbeats = max_post_cap_heartbeats
        self.poll_interval = poll_interval

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._closed = False
        self._thread: threading.Thread | None = None
        self._offset = 0
        self._events_seen = 0
        self._started_mono = 0.0
        self._last_emit_mono = 0.0
        self._last_activity_mono = -1e9
        self._last_reasoning_mono = -1e9
        self._last_body_text: str | None = None
        self._last_command_preview: str | None = None
        self._current_step = "启动中"
        self._body_lines_emitted = 0
        self._bytes_emitted = 0
        self._capped = False
        self._post_cap_heartbeats = 0
        self._result_fragment: str | None = None
        self._result_emitted = False
        self._final_status: str | None = None
        self._final_exit_code: int | None = None

    @property
    def enabled(self) -> bool:
        return self.progress_mode != "off"

    def _stream(self) -> TextIO:
        return self._explicit_stream if self._explicit_stream is not None else sys.stderr

    def _ts(self) -> str:
        return dt.datetime.now().strftime("%H:%M:%S")

    def _footer_reserve_bytes(self) -> int:
        if self.progress_mode != "compact":
            return 0
        # Reserve enough room for the closing line while scaling gracefully for small test budgets
        return min(140, max(0, self.max_bytes // 3))

    def _remaining_bytes(self, *, reserve_footer: bool) -> int:
        if self.progress_mode != "compact":
            return 10**9
        limit = self.max_bytes - (self._footer_reserve_bytes() if reserve_footer else 0)
        return max(0, limit - self._bytes_emitted)

    def _write_line_locked(
        self,
        line: str,
        *,
        enforce_budget: bool = True,
        reserve_footer: bool = True,
        allow_clip: bool = False,
    ) -> bool:
        """Write a single line to stderr while holding `self._lock`, strictly honoring `max_bytes`."""
        text_to_write = line
        if self.progress_mode == "compact" and enforce_budget:
            rem = self._remaining_bytes(reserve_footer=reserve_footer)
            encoded_len = len((text_to_write + "\n").encode("utf-8", errors="replace"))
            if encoded_len > rem:
                if not allow_clip:
                    return False
                clipped = _clip_line_to_utf8_bytes(text_to_write, rem)
                if clipped is None:
                    return False
                text_to_write = clipped

        encoded = (text_to_write + "\n").encode("utf-8", errors="replace")
        try:
            out = self._stream()
            out.write(text_to_write + "\n")
            out.flush()
        except OSError:
            return False
        self._bytes_emitted += len(encoded)
        self._last_emit_mono = time.monotonic()
        return True

    def _emit_header_locked(self) -> None:
        ts = self._ts()
        cwd_short = _short_path(str(self.cwd))
        wt_part = f" | worktree={_short_path(self.worktree_path)}" if self.worktree_path else ""
        header1 = f"[{ts}] ▶ {self.provider} {self.action} | mode={self.mode} | backend={self.backend} | cwd={cwd_short}{wt_part}"
        if self.progress_mode == "compact":
            header1 = _one_line(header1, DEFAULT_LINE_MAX_CHARS)
        self._write_line_locked(header1, enforce_budget=True, reserve_footer=True, allow_clip=True)

        if self.entrypoint is not None:
            watch_cmd = format_watch_command(self.run_dir, self.entrypoint, self.prefix_args)
            header2 = f"[{ts}]   watch: {watch_cmd}"
        else:
            header2 = f"[{ts}]   run_dir: {self.run_dir}"
        # Only emit line 2 verbatim when it fits within budget (never print a truncated command)
        if not self._write_line_locked(header2, enforce_budget=True, reserve_footer=True, allow_clip=False):
            fallback = f"[{ts}]   run_dir: {_short_path(str(self.run_dir))}"
            self._write_line_locked(fallback, enforce_budget=True, reserve_footer=True, allow_clip=True)

    def _trigger_cap_notice_locked(self) -> None:
        if self._capped:
            return
        self._capped = True
        notice = (
            f"[{self._ts()}] … 精简进度已达上限 ({self._body_lines_emitted} 行)，"
            "后续仅显示低频心跳；完整流请运行上方 watch 命令"
        )
        self._write_line_locked(notice, enforce_budget=True, reserve_footer=True, allow_clip=True)

    def _emit_compact_body_locked(self, text: str) -> None:
        if self._capped:
            return
        # Deduplicate consecutive identical lines
        if text == self._last_body_text:
            return
        # If a failed command immediately follows the exact command start line, omit repeating the command text
        if (
            text.startswith("❌ 命令失败 (exit=")
            and ": " in text
            and self._last_command_preview is not None
        ):
            prefix, cmd_part = text.split(": ", 1)
            if cmd_part == self._last_command_preview or self._last_command_preview.startswith(cmd_part.rstrip("…")):
                text = prefix

        ts = self._ts()
        clipped = _one_line(text, DEFAULT_LINE_MAX_CHARS - 11)
        full_line = f"[{ts}] {clipped}"
        if self._body_lines_emitted >= self.max_body_lines:
            self._trigger_cap_notice_locked()
            return
        if not self._write_line_locked(full_line, enforce_budget=True, reserve_footer=True, allow_clip=False):
            self._trigger_cap_notice_locked()
            return
        self._body_lines_emitted += 1
        self._last_body_text = text
        if text.startswith("⚙️ 命令: "):
            self._last_command_preview = text[len("⚙️ 命令: ") :]
        else:
            self._last_command_preview = None

    def _process_event_locked(self, obj: dict[str, Any]) -> None:
        self._events_seen += 1
        now = time.monotonic()

        if self.progress_mode == "full":
            ts = self._ts()
            formatted, hint = self.format_event_line(obj, ts)
            if hint:
                self._current_step = hint
            if formatted:
                self._write_line_locked(formatted, enforce_budget=False, reserve_footer=False)
            return

        # Compact mode
        kind, text, hint = classify_compact_event(self.provider, obj, cwd=self.cwd)
        if hint:
            self._current_step = hint
        if kind == "skip":
            return
        if kind == "result":
            if text:
                self._result_fragment = text
            return
        if not text:
            return
        if kind == "milestone":
            self._emit_compact_body_locked(text)
            return
        if kind == "activity":
            if (now - self._last_activity_mono) >= self.activity_interval:
                self._emit_compact_body_locked(text)
                self._last_activity_mono = now
            return
        if kind == "reasoning":
            if (
                (now - self._last_reasoning_mono) >= self.reasoning_interval
                and (now - self._last_emit_mono) >= self.reasoning_interval
            ):
                self._emit_compact_body_locked(text)
                self._last_reasoning_mono = now

    def _drain_events_locked(self, *, allow_partial: bool) -> bool:
        emitted_any = False
        try:
            if not self.events_path.exists():
                return False
            with self.events_path.open("rb") as f:
                f.seek(self._offset)
                while True:
                    if not allow_partial and self._stop_event.is_set():
                        break
                    raw_line = f.readline()
                    if not raw_line:
                        break
                    if not raw_line.endswith(b"\n") and not allow_partial:
                        break
                    self._offset = f.tell()
                    text = raw_line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict):
                        self._process_event_locked(obj)
                        emitted_any = True
        except OSError:
            return emitted_any
        return emitted_any

    def _maybe_emit_heartbeat_locked(self) -> None:
        now = time.monotonic()
        elapsed = int(max(0.0, now - self._started_mono))
        if self.progress_mode == "full":
            if self.heartbeat_seconds > 0 and (now - self._last_emit_mono) >= self.heartbeat_seconds:
                self._write_line_locked(
                    f"[{self._ts()}] 💓 运行中 {elapsed}s | {self._events_seen} events | 当前: {self._current_step}",
                    enforce_budget=False,
                    reserve_footer=False,
                )
            return

        if self._capped:
            if (
                self._post_cap_heartbeats < self.max_post_cap_heartbeats
                and self.throttled_heartbeat_seconds > 0
                and (now - self._last_emit_mono) >= self.throttled_heartbeat_seconds
            ):
                hb = _one_line(
                    f"[{self._ts()}] 💓 运行中 {elapsed}s | {self._events_seen} events | 当前: {self._current_step}",
                    DEFAULT_LINE_MAX_CHARS,
                )
                if self._write_line_locked(hb, enforce_budget=True, reserve_footer=True, allow_clip=False):
                    self._post_cap_heartbeats += 1
            return

        if self.heartbeat_seconds > 0 and (now - self._last_emit_mono) >= self.heartbeat_seconds:
            hb_text = f"💓 运行中 {elapsed}s | {self._events_seen} events | 当前: {self._current_step}"
            self._emit_compact_body_locked(hb_text)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                if self._closed:
                    return
                self._drain_events_locked(allow_partial=False)
                if not self._stop_event.is_set():
                    self._maybe_emit_heartbeat_locked()
            self._stop_event.wait(self.poll_interval)

    def set_outcome(self, *, status: str | None = None, exit_code: int | None = None) -> None:
        """Record final run status before closing so the compact footer accurately reflects exit state."""
        with self._lock:
            self._final_status = status
            self._final_exit_code = exit_code

    def _emit_closing_line_locked(self) -> None:
        if self._result_emitted or self.progress_mode != "compact":
            return
        self._result_emitted = True
        elapsed = round(max(0.0, time.monotonic() - self._started_mono), 1)
        status = self._final_status or "done"
        if status == "ok" or (status == "done" and self._final_exit_code in (None, 0)):
            icon, label = "🏁", "完成"
        elif status == "interrupted":
            icon, label = "🛑", "已中断"
        else:
            code_part = f" exit={self._final_exit_code}" if self._final_exit_code is not None else ""
            icon, label = "❌", f"结束 ({status}{code_part})"

        parts = [f"{elapsed:g}s", f"{self._events_seen} events"]
        if self._result_fragment:
            parts.append(self._result_fragment)
        footer = _one_line(f"[{self._ts()}] {icon} {label} | {' | '.join(parts)}", DEFAULT_LINE_MAX_CHARS)
        self._write_line_locked(footer, enforce_budget=True, reserve_footer=False, allow_clip=True)

    def start(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._started_mono = time.monotonic()
            self._last_emit_mono = self._started_mono
            self._emit_header_locked()
        self._thread = threading.Thread(
            target=self._loop,
            name=f"cli-pair-progress-{self.provider}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, status: str | None = None, exit_code: int | None = None) -> None:
        if not self.enabled:
            if status is not None or exit_code is not None:
                self._final_status = status
                self._final_exit_code = exit_code
            return
        self._stop_event.set()
        worker = self._thread
        if worker is not None:
            worker.join(timeout=2.0)
            if worker.is_alive():
                # Worker is wedged in a blocked I/O/formatter call; do not race it on stderr.
                if self._lock.acquire(timeout=0.2):
                    try:
                        self._closed = True
                    finally:
                        self._lock.release()
                return
            self._thread = None

        with self._lock:
            if self._closed:
                return
            if status is not None or exit_code is not None:
                self._final_status = status
                self._final_exit_code = exit_code
            self._drain_events_locked(allow_partial=True)
            self._emit_closing_line_locked()
            self._closed = True

    def __enter__(self) -> LiveProgressEmitter:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc is not None and self._final_status is None:
            self.set_outcome(status="error", exit_code=1)
        self.stop()
