"""Canonical cross-provider contracts: exit codes, capabilities, and normalized metadata."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    """Canonical exit codes shared across all standalone bundles and `cli-pair`."""

    OK = 0
    ERROR = 1
    USAGE_OR_GUARD = 2
    NETWORK_ERROR = 3
    LOCKED_BY_DESKTOP = 4
    INTERRUPTED = 5


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declarative capability contract for a CLI provider adapter."""

    name: str
    display_name: str
    session_noun: str
    wrapper_session_flag: str
    wrapper_session_aliases: tuple[str, ...]
    cli_resume_flag: str
    default_backend: str
    supported_backends: tuple[str, ...]
    supports_fork: bool
    supports_mid_turn_steer: bool
    supports_interrupt: bool
    supports_native_ephemeral: bool
    entrypoint_name: str
    steerable_backend: str | None = None


def status_to_exit_code(status: str) -> int:
    """Map a normalized wrapper run status string to its canonical exit code."""
    if status == "ok":
        return int(ExitCode.OK)
    if status == "network_error":
        return int(ExitCode.NETWORK_ERROR)
    if status == "locked_by_desktop":
        return int(ExitCode.LOCKED_BY_DESKTOP)
    if status == "interrupted":
        return int(ExitCode.INTERRUPTED)
    return int(ExitCode.ERROR)


def normalize_meta_fields(
    meta: dict[str, Any],
    *,
    provider: str,
) -> dict[str, Any]:
    """Ensure canonical cross-provider keys exist on a run `meta.json` payload.

    Preserves all provider-specific keys (e.g., `thread_id`, `total_cost_usd`) for
    backward compatibility while guaranteeing `provider`, `session_id`,
    `permission_denials`, `sandbox_degraded`, and `ephemeral_cleanup_ok`.
    """
    out = dict(meta)
    out.setdefault("provider", provider)
    if not out.get("session_id"):
        for fallback in ("thread_id", "conversation_id"):
            val = out.get(fallback)
            if isinstance(val, str) and val.strip():
                out["session_id"] = val.strip()
                break
    if not out.get("source_session_id"):
        for fallback in ("source_thread_id", "source_conversation_id"):
            val = out.get(fallback)
            if isinstance(val, str) and val.strip():
                out["source_session_id"] = val.strip()
                break
    denials = out.get("permission_denials")
    if not isinstance(denials, list):
        out["permission_denials"] = []
    out.setdefault("sandbox_degraded", False)
    out.setdefault("ephemeral_cleanup_ok", None)
    out.setdefault("net_delta", None)
    return out
