"""Codex CLI provider adapter package for `cli-pair`."""

from __future__ import annotations

from .adapter import CAPABILITIES, build_parser, get_ops_config, main, parse_args

__all__ = [
    "CAPABILITIES",
    "adapter",
    "app_server",
    "build_parser",
    "config",
    "events",
    "exec_backend",
    "get_ops_config",
    "main",
    "parse_args",
    "runner",
]
