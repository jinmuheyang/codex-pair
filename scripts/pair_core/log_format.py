"""Monochrome 1-cell terminal log formatting with ASCII fallback, control stripping, redaction, and TTY color.

All Unicode micro-glyphs in `TAG_SPECS` are verified `East_Asian_Width` `N`/`Na` (strictly 1-cell
across CJK and Western monospace terminals, with zero `U+FE0F` variation selectors) and automatically
degrade to pure ASCII when the output stream encoding cannot represent them (e.g. `cp936`, `cp1252`,
`ascii`, or missing stream encoding). ANSI color is enabled only on real interactive TTYs when
`NO_COLOR` is unset, `TERM != "dumb"`, and (on Windows) an explicit VT-capable host marker is present.
"""

from __future__ import annotations

import io
import os
import re
import sys
from collections.abc import Mapping
from typing import Any, TextIO

_ANSI_RESET = "\x1b[0m"
_ANSI_DIM = "\x1b[2m"

# Tag -> (unicode_glyph, ascii_glyph, ansi_style, dim_detail)
# Every Unicode glyph below is strictly East_Asian_Width == 'N' or 'Na' (1 terminal cell).
TAG_SPECS: dict[str, tuple[str, str, str, bool]] = {
    "start": ("\u25b8", ">", "\x1b[1;36m", False),  # ▸ U+25B8 (EAW=N)
    "watch": ("\u2219", ".", "\x1b[2m", True),      # ∙ U+2219 (EAW=N)
    "dir":   ("\u2219", ".", "\x1b[2m", True),      # ∙ U+2219 (EAW=N)
    "init":  ("\u2219", ".", "\x1b[2m", False),     # ∙ U+2219 (EAW=N)
    "cmd":   ("$",      "$", "\x1b[36m", False),    # $ U+0024 (EAW=Na)
    "read":  ("\u203a", ">", "\x1b[34m", False),    # › U+203A (EAW=N)
    "tool":  ("\u203a", ">", "\x1b[34m", False),    # › U+203A (EAW=N)
    "edit":  ("~",      "~", "\x1b[35m", False),    # ~ U+007E (EAW=Na)
    "think": ("\u2219", ".", "\x1b[2m", True),      # ∙ U+2219 (EAW=N)
    "wait":  ("\u2219", ".", "\x1b[2m", True),      # ∙ U+2219 (EAW=N)
    "limit": ("\u2219", ".", "\x1b[2m", True),      # ∙ U+2219 (EAW=N)
    "msg":   ("\u2219", ".", "\x1b[2m", False),     # ∙ U+2219 (EAW=N)
    "state": ("\u2219", ".", "\x1b[2m", False),     # ∙ U+2219 (EAW=N)
    "usage": ("\u2219", ".", "\x1b[2m", False),     # ∙ U+2219 (EAW=N)
    "ctrl":  ("\u2219", ".", "\x1b[2m", False),     # ∙ U+2219 (EAW=N)
    "steer": ("!",      "!", "\x1b[33m", False),    # ! U+0021 (EAW=Na)
    "warn":  ("!",      "!", "\x1b[33m", False),    # ! U+0021 (EAW=Na)
    "stop":  ("!",      "!", "\x1b[33m", False),    # ! U+0021 (EAW=Na)
    "ok":    ("\u2713", "+", "\x1b[32m", False),    # ✓ U+2713 (EAW=N)
    "done":  ("\u2713", "+", "\x1b[32m", False),    # ✓ U+2713 (EAW=N)
    "fail":  ("\u2717", "x", "\x1b[31m", False),    # ✗ U+2717 (EAW=N)
}

SUB_GLYPH_UNICODE = "\u203a"  # › U+203A (EAW=N)
SUB_GLYPH_ASCII = ">"

_UNICODE_GLYPH_SAMPLE = "".join(sorted({spec[0] for spec in TAG_SPECS.values()} | {SUB_GLYPH_UNICODE}))
_UNICODE_TO_ASCII: dict[str, str] = {
    spec[0]: spec[1] for spec in TAG_SPECS.values() if spec[0] != spec[1]
}
_UNICODE_TO_ASCII[SUB_GLYPH_UNICODE] = SUB_GLYPH_ASCII

_LOG_LINE_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2}|--:--:--)\] (\S) ([a-z]{2,5})(.*)$")
_SUB_LINE_RE = re.compile(r"^(\s+)" + re.escape(SUB_GLYPH_UNICODE) + r" (.*)$")

# Terminal escape & control-character stripping patterns (defense against ANSI/OSC injection)
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?")
_ANSI_DCS_RE = re.compile(r"\x1b[PX^_][^\x1b]*(?:\x1b\\|\x07)?")
_ANSI_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?")
_ANSI_ESC_TWO_RE = re.compile(r"\x1b[@-Z\\-_]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# Secret redaction patterns applied to previews, commands, errors, and structured tool inputs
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
_JSON_KV_RE = re.compile(
    r"""(["'])([A-Za-z0-9_.-]{2,64})\1(\s*:\s*)("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,}\]]+)"""
)

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_SENSITIVE_FULL_KEYS: frozenset[str] = frozenset(
    {
        "apikey",
        "secret",
        "password",
        "passwd",
        "pwd",
        "token",
        "authtoken",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "sessiontoken",
        "bearertoken",
        "oauthtoken",
        "authorization",
        "auth",
        "cookie",
        "cookies",
        "setcookie",
        "credential",
        "credentials",
        "privatekey",
        "clientsecret",
        "accesskey",
        "secretkey",
        "signingkey",
        "passphrase",
        "xapikey",
        "xauthtoken",
    }
)
_SENSITIVE_SEGMENTS: frozenset[str] = frozenset(
    {
        "secret",
        "secrets",
        "password",
        "passwd",
        "pwd",
        "authorization",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "passphrase",
        "bearer",
    }
)
_SENSITIVE_KEY_QUALIFIERS: frozenset[str] = frozenset(
    {
        "api",
        "secret",
        "private",
        "access",
        "auth",
        "signing",
        "client",
        "master",
        "encryption",
        "ssh",
        "gpg",
        "license",
        "bearer",
        "session",
        "service",
        "webhook",
        "app",
    }
)
_BENIGN_TOKEN_QUALIFIERS: frozenset[str] = frozenset(
    {"next", "page", "continuation", "cancel", "cancellation"}
)
_UTF_ENCODINGS: frozenset[str] = frozenset(
    {"utf-8", "utf8", "utf-8-sig", "utf-16", "utf16", "utf-16le", "utf-16be", "utf-32", "utf32"}
)

TAG_WIDTH = 5


def _is_sensitive_key(key: str) -> bool:
    """Return True when a JSON/object key name likely carries credentials, secrets, or auth tokens."""
    if not key:
        return False
    split_camel = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", str(key))
    segments = [seg.lower() for seg in re.split(r"[^A-Za-z0-9]+", split_camel) if seg]
    if not segments:
        return False
    joined = "".join(segments)
    if joined in _SENSITIVE_FULL_KEYS:
        return True
    if any(seg in _SENSITIVE_SEGMENTS for seg in segments):
        return True
    if segments[-1] == "token":
        return not any(seg in _BENIGN_TOKEN_QUALIFIERS for seg in segments[:-1])
    if segments[-1] == "key" and len(segments) >= 2:
        return any(seg in _SENSITIVE_KEY_QUALIFIERS for seg in segments[:-1])
    return False


def _sanitize_url_match(match: re.Match[str]) -> str:
    scheme = match.group(1)
    rest = match.group(2)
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


def _redact_json_kv_match(match: re.Match[str]) -> str:
    quote, key, sep, val = match.group(1), match.group(2), match.group(3), match.group(4)
    if not _is_sensitive_key(key):
        return match.group(0)
    if val and val[0] in ("'", '"') and len(val) >= 2 and val[-1] == val[0]:
        return f"{quote}{key}{quote}{sep}{val[0]}<redacted>{val[0]}"
    return f"{quote}{key}{quote}{sep}<redacted>"


def redact_preview_text(text: str) -> str:
    """Redact credentials, bearer/API tokens, sensitive flags, URL secrets, and JSON secret fields."""
    if not text:
        return ""
    out = _URL_WITH_CREDS_OR_QUERY_RE.sub(_sanitize_url_match, text)
    out = _JSON_KV_RE.sub(_redact_json_kv_match, out)
    out = _AUTH_HEADER_RE.sub(r"\1<redacted>", out)
    out = _SECRET_FLAG_VALUE_RE.sub(r"\1<redacted>", out)
    out = _SECRET_ENV_ASSIGN_RE.sub(r"\1=<redacted>", out)
    out = _BEARER_TOKEN_RE.sub(r"\1 <redacted>", out)
    out = _KNOWN_TOKEN_PREFIX_RE.sub("<redacted>", out)
    return out


def redact_structured_data(value: Any, *, _depth: int = 0) -> Any:
    """Recursively redact sensitive keys and secret-bearing string values before JSON serialization."""
    if _depth >= 12:
        return "<truncated>"
    if isinstance(value, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                sanitized[k] = "<redacted>"
            else:
                sanitized[k] = redact_structured_data(v, _depth=_depth + 1)
        return sanitized
    if isinstance(value, list):
        return [redact_structured_data(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return [redact_structured_data(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        return redact_preview_text(value)
    return value


def strip_terminal_controls(text: str) -> str:
    """Strip ANSI CSI/OSC/DCS escape sequences and C0/C1 control characters from untrusted text."""
    if not text:
        return ""
    out = _ANSI_OSC_RE.sub("", text)
    out = _ANSI_DCS_RE.sub("", out)
    out = _ANSI_CSI_RE.sub("", out)
    out = _ANSI_ESC_TWO_RE.sub("", out)
    out = out.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    out = _CONTROL_CHARS_RE.sub("", out)
    return out


def _resolve_stream_encoding(stream: TextIO | None = None) -> str | None:
    """Return the stream's explicit encoding, `'utf-8'` for plain `io.StringIO`, or `None` if unknown."""
    target = sys.stderr if stream is None else stream
    enc = getattr(target, "encoding", None)
    if isinstance(enc, str) and enc.strip():
        return enc.strip()
    if type(target) is io.StringIO:
        return "utf-8"
    return None


def supports_unicode(stream: TextIO | None = None) -> bool:
    """Return True only when `stream` explicitly supports encoding the full 1-cell Unicode glyph set.

    Streams with missing or unknown `.encoding` (other than in-memory `io.StringIO`) fail safe to ASCII.
    """
    enc = _resolve_stream_encoding(stream)
    if not enc:
        return False
    try:
        _UNICODE_GLYPH_SAMPLE.encode(enc)
        return True
    except (LookupError, UnicodeEncodeError):
        return False


def sanitize_for_stream(text: str, stream: TextIO | None = None) -> str:
    """Replace characters that cannot be encoded by `stream`'s encoding to prevent `UnicodeEncodeError`."""
    if not text:
        return ""
    enc = _resolve_stream_encoding(stream)
    if not enc:
        return text.encode("ascii", errors="replace").decode("ascii")
    if enc.lower().replace("_", "-") in _UTF_ENCODINGS:
        return text
    try:
        return text.encode(enc, errors="replace").decode(enc, errors="replace")
    except LookupError:
        return text.encode("ascii", errors="replace").decode("ascii")


def write_line_safe(stream: TextIO, text: str) -> tuple[bool, int]:
    """Write `text + '\\n'` to `stream`, retrying with ASCII replacement on `UnicodeEncodeError`.

    Returns `(ok, written_utf8_bytes_excluding_crlf_extra)`.
    """
    payload = text + "\n"
    try:
        stream.write(payload)
        stream.flush()
        return True, len(payload.encode("utf-8", errors="replace"))
    except UnicodeEncodeError:
        fallback = payload.encode("ascii", errors="replace").decode("ascii")
        try:
            stream.write(fallback)
            stream.flush()
            return True, len(fallback.encode("utf-8", errors="replace"))
        except (OSError, UnicodeEncodeError):
            return False, 0
    except OSError:
        return False, 0


def supports_color(
    stream: TextIO | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True only when `stream` is an interactive TTY and color is not disabled.

    Honors `NO_COLOR` (any non-empty value disables color per https://no-color.org/)
    and `TERM=dumb`. On Windows, requires an explicit VT-capable terminal host marker
    (`WT_SESSION`, `TERM_PROGRAM`, `ANSICON`, or `ConEmuANSI=ON`) rather than arbitrary `TERM`.
    """
    source = os.environ if env is None else env
    if str(source.get("NO_COLOR", "")) != "":
        return False
    term = str(source.get("TERM", "")).strip().lower()
    if term == "dumb":
        return False
    target = sys.stderr if stream is None else stream
    isatty_fn = getattr(target, "isatty", None)
    if not callable(isatty_fn):
        return False
    try:
        if not bool(isatty_fn()):
            return False
    except (OSError, ValueError):
        return False
    if sys.platform == "win32":
        return bool(
            source.get("WT_SESSION")
            or source.get("TERM_PROGRAM")
            or source.get("ANSICON")
            or str(source.get("ConEmuANSI", "")).upper() == "ON"
        )
    return True


def _tag_spec(tag: str) -> tuple[str, str, str, bool]:
    return TAG_SPECS.get(tag, ("\u2219", ".", "\x1b[2m", False))


def format_log_body(tag: str, detail: str = "", *, unicode: bool = True) -> str:
    """Format `<glyph> <tag:<5>  <detail>` without timestamp or ANSI escapes."""
    u_glyph, a_glyph, _ansi, _dim = _tag_spec(tag)
    glyph = u_glyph if unicode else a_glyph
    padded = f"{tag:<{TAG_WIDTH}}"
    clean = strip_terminal_controls(detail)
    if clean:
        return f"{glyph} {padded}  {clean}"
    return f"{glyph} {tag}"


def format_log_line(
    ts: str,
    tag: str,
    detail: str = "",
    *,
    unicode: bool = True,
    color: bool = False,
) -> str:
    """Format `[HH:MM:SS] <glyph> <tag:<5>  <detail>` with optional subtle TTY ANSI styling."""
    u_glyph, a_glyph, ansi, dim_detail = _tag_spec(tag)
    glyph = u_glyph if unicode else a_glyph
    padded = f"{tag:<{TAG_WIDTH}}"
    ts_part = f"[{ts}]"
    clean = strip_terminal_controls(detail)

    if not color:
        if clean:
            return f"{ts_part} {glyph} {padded}  {clean}"
        return f"{ts_part} {glyph} {tag}"

    ts_styled = f"{_ANSI_DIM}{ts_part}{_ANSI_RESET}"
    if clean:
        if dim_detail:
            return f"{ts_styled} {ansi}{glyph} {padded}  {clean}{_ANSI_RESET}"
        return f"{ts_styled} {ansi}{glyph} {padded}{_ANSI_RESET}  {clean}"
    return f"{ts_styled} {ansi}{glyph} {tag}{_ANSI_RESET}"


def format_sub_line(
    detail: str,
    *,
    indent: str = "  ",
    unicode: bool = True,
    color: bool = False,
) -> str:
    """Format an indented continuation sub-line (e.g. command output preview)."""
    glyph = SUB_GLYPH_UNICODE if unicode else SUB_GLYPH_ASCII
    clean = strip_terminal_controls(detail)
    if not color:
        return f"{indent}{glyph} {clean}"
    return f"{_ANSI_DIM}{indent}{glyph} {clean}{_ANSI_RESET}"


def parse_log_line(line: str) -> tuple[str, str, str] | None:
    """Parse a plain canonical log line into `(ts, tag, detail)` when recognized."""
    m = _LOG_LINE_RE.match(line)
    if not m:
        return None
    ts, glyph, tag, rest = m.group(1), m.group(2), m.group(3), m.group(4)
    spec = TAG_SPECS.get(tag)
    if spec is None or glyph not in (spec[0], spec[1]):
        return None
    if rest == "":
        return ts, tag, ""
    sep_len = (TAG_WIDTH - len(tag)) + 2
    if len(rest) < sep_len or rest[:sep_len] != (" " * sep_len):
        return None
    return ts, tag, rest[sep_len:]


def adapt_log_lines(
    text: str,
    *,
    unicode: bool = True,
    color: bool = False,
    redact: bool = False,
    stream: TextIO | None = None,
) -> str:
    """Adapt canonical plain log text with control stripping, optional redaction, encoding safety, and TTY color."""
    out_lines: list[str] = []
    for line in text.splitlines():
        parsed = parse_log_line(line)
        if parsed is not None:
            ts, tag, detail = parsed
            if redact:
                detail = redact_preview_text(detail)
            detail = strip_terminal_controls(detail)
            if stream is not None:
                detail = sanitize_for_stream(detail, stream)
            out_lines.append(format_log_line(ts, tag, detail, unicode=unicode, color=color))
            continue
        sm = _SUB_LINE_RE.match(line)
        if sm is not None:
            sub_detail = sm.group(2)
            if redact:
                sub_detail = redact_preview_text(sub_detail)
            sub_detail = strip_terminal_controls(sub_detail)
            if stream is not None:
                sub_detail = sanitize_for_stream(sub_detail, stream)
            out_lines.append(
                format_sub_line(sub_detail, indent=sm.group(1), unicode=unicode, color=color)
            )
            continue
        adapted = redact_preview_text(line) if redact else line
        adapted = strip_terminal_controls(adapted)
        if not unicode:
            for ug, ag in _UNICODE_TO_ASCII.items():
                adapted = adapted.replace(ug, ag)
        if stream is not None:
            adapted = sanitize_for_stream(adapted, stream)
        out_lines.append(adapted)
    return "\n".join(out_lines)
