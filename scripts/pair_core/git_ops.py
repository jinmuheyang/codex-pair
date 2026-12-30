"""Git repository inspection, diff summarization, and wrapper-managed detached worktree lifecycle."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from .common import (
    _force_kill_process_group,
    _is_run_dir,
    _pid_alive,
    _popen_process_group_kwargs,
    _read_json_safe,
    _run_sort_key,
)

NET_DELTA_PATCH_FILENAME = "net-delta.patch"
DEFAULT_NET_DELTA_MAX_PATCH_BYTES = 16 * 1024 * 1024
DEFAULT_NET_DELTA_MAX_INPUT_BYTES = 128 * 1024 * 1024
DEFAULT_NET_DELTA_MAX_INPUT_PATHS = 50_000
DEFAULT_NET_DELTA_MAX_STATUS_BYTES = 16 * 1024 * 1024
DEFAULT_NET_DELTA_TIMEOUT_SECONDS = 15.0
DEFAULT_NET_DELTA_MAX_CHANGED_PATHS = 100


def _run_git(
    cwd: Path,
    args: list[str],
    timeout: float = 15.0,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    run_env: dict[str, str] | None = None
    if env is not None:
        run_env = os.environ.copy()
        run_env.update(env)
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=run_env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _run_git_checked(
    cwd: Path,
    args: list[str],
    timeout: float = DEFAULT_NET_DELTA_TIMEOUT_SECONDS,
    *,
    env: dict[str, str] | None = None,
    max_bytes: int = DEFAULT_NET_DELTA_MAX_STATUS_BYTES,
) -> tuple[str, int, str, str]:
    """Run git in an isolated process group and distinguish `'ok'`, `'timeout'`, `'too_large'`, `'error'`."""
    outcome, rc, out_bytes, err_bytes, _ = _run_git_bounded_bytes(
        cwd,
        args,
        max_bytes=max_bytes,
        timeout=timeout,
        env=env,
    )
    return (
        outcome,
        rc,
        out_bytes.decode("utf-8", errors="replace"),
        err_bytes.decode("utf-8", errors="replace"),
    )


def _run_git_bounded_bytes(
    cwd: Path,
    args: list[str],
    *,
    max_bytes: int,
    timeout: float = DEFAULT_NET_DELTA_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
    output_file: Path | None = None,
) -> tuple[str, int, bytes, bytes, int]:
    """Run git in its own process group, streaming stdout with hard byte cap and timeout.

    Returns `(outcome, returncode, stdout_bytes, stderr_bytes, total_bytes)` where
    `outcome` is one of `"ok"`, `"too_large"`, `"timeout"`, `"error"`.
    When `output_file` is provided, stdout is streamed to `output_file` and `stdout_bytes`
    is empty; on `"too_large"`, `"timeout"`, or `"error"`, `output_file` is unlinked.
    """
    run_env = os.environ.copy()
    if env is not None:
        run_env.update(env)

    try:
        proc = subprocess.Popen(
            ["git", "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=run_env,
            **_popen_process_group_kwargs(),
        )
    except OSError as exc:
        return ("error", -1, b"", str(exc).encode("utf-8", errors="replace"), 0)

    state_lock = threading.Lock()
    io_finished = False
    timed_out = False

    def _kill_group_safe() -> None:
        try:
            _force_kill_process_group(proc)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass

    def _on_timeout() -> None:
        nonlocal timed_out
        with state_lock:
            if io_finished:
                return
            timed_out = True
        _kill_group_safe()

    timer = threading.Timer(max(0.05, float(timeout)), _on_timeout)
    timer.daemon = True
    timer.start()

    stderr_chunks: list[bytes] = []
    stderr_cap = 65536

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        collected = 0
        try:
            while True:
                chunk = proc.stderr.read(8192)
                if not chunk:
                    break
                if collected < stderr_cap:
                    take = chunk[: stderr_cap - collected]
                    stderr_chunks.append(take)
                    collected += len(take)
        except OSError:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    exceeded = False
    io_error: str | None = None
    total_bytes = 0
    buf = bytearray()
    out_fh = None
    try:
        if output_file is not None:
            try:
                out_fh = output_file.open("wb")
            except OSError as exc:
                io_error = f"failed opening patch output file: {exc}"
                _kill_group_safe()
        assert proc.stdout is not None
        while io_error is None:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                exceeded = True
                _kill_group_safe()
                break
            if out_fh is not None:
                try:
                    out_fh.write(chunk)
                except OSError as exc:
                    io_error = f"failed writing patch output file: {exc}"
                    _kill_group_safe()
                    break
            else:
                buf.extend(chunk)
    except OSError as exc:
        with state_lock:
            was_timed_out = timed_out
        if not was_timed_out:
            io_error = io_error or f"git stream read failed: {exc}"
            _kill_group_safe()
    finally:
        if out_fh is not None:
            try:
                out_fh.close()
            except OSError as exc:
                if io_error is None:
                    io_error = f"failed closing patch output file: {exc}"
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            _kill_group_safe()
            try:
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        with state_lock:
            io_finished = True
            did_timeout = timed_out
        timer.cancel()
        stderr_thread.join(timeout=2.0)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    stderr_bytes = b"".join(stderr_chunks)
    if exceeded:
        if output_file is not None:
            try:
                output_file.unlink()
            except OSError:
                pass
        return ("too_large", proc.returncode if proc.returncode is not None else -1, b"", stderr_bytes, total_bytes)
    if io_error is not None:
        if output_file is not None:
            try:
                output_file.unlink()
            except OSError:
                pass
        return (
            "error",
            proc.returncode if proc.returncode is not None else -1,
            b"",
            io_error.encode("utf-8", errors="replace"),
            total_bytes,
        )
    if did_timeout:
        if output_file is not None:
            try:
                output_file.unlink()
            except OSError:
                pass
        return ("timeout", proc.returncode if proc.returncode is not None else -1, b"", stderr_bytes, total_bytes)

    rc = proc.returncode if proc.returncode is not None else -1
    if rc != 0:
        if output_file is not None:
            try:
                output_file.unlink()
            except OSError:
                pass
        return ("error", rc, bytes(buf), stderr_bytes, total_bytes)
    return ("ok", 0, bytes(buf), stderr_bytes, total_bytes)


def git_repo_root(cwd: Path) -> Path | None:
    res = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    if res is None or res.returncode != 0:
        return None
    out = res.stdout.strip()
    return Path(out).resolve() if out else None


def git_rev_parse_head(cwd: Path) -> str | None:
    res = _run_git(cwd, ["rev-parse", "HEAD"])
    if res is None or res.returncode != 0:
        return None
    out = res.stdout.strip()
    return out or None


def _sanitize_slug(text: str, fallback: str = "repo") -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")
    return slug[:48] or fallback


def _path_key(path: str | Path) -> str:
    p = Path(path).expanduser()
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    return os.path.normcase(str(resolved))


def list_git_worktrees(repo_root: Path) -> dict[str, dict[str, str]]:
    """Return `{normalized_path: entry_dict}` from `git worktree list --porcelain`."""
    res = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    if res is None or res.returncode != 0:
        return {}
    entries: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if current and current.get("path"):
                entries[_path_key(current["path"])] = current
            current = None
            continue
        if line.startswith("worktree "):
            if current and current.get("path"):
                entries[_path_key(current["path"])] = current
            current = {"path": line[len("worktree ") :].strip()}
        elif current is not None:
            if " " in line:
                k, v = line.split(" ", 1)
                current[k] = v.strip()
            else:
                current[line] = "true"
    if current and current.get("path"):
        entries[_path_key(current["path"])] = current
    return entries


def create_managed_worktree(
    cwd: Path,
    worktrees_root: Path,
    run_name: str,
) -> dict[str, Any]:
    """Create a detached Git worktree from current HEAD for isolated execution."""
    repo_root = git_repo_root(cwd)
    if repo_root is None:
        raise ValueError(f"--worktree requires --cwd to be inside a Git repository: {cwd}")

    base_head = git_rev_parse_head(repo_root)
    if not base_head:
        raise ValueError(
            f"--worktree requires a repository with at least one commit (HEAD could not be resolved): {repo_root}"
        )

    try:
        rel_subdir = cwd.resolve().relative_to(repo_root)
    except ValueError:
        rel_subdir = Path(".")

    repo_slug = _sanitize_slug(repo_root.name)
    wt_parent = worktrees_root.expanduser().resolve() / run_name
    wt_path = wt_parent / repo_slug
    if wt_path.exists():
        raise FileExistsError(f"Managed worktree path already exists: {wt_path}")
    wt_parent.mkdir(parents=True, exist_ok=True)

    res = _run_git(
        repo_root,
        ["worktree", "add", "--detach", str(wt_path), base_head],
        timeout=60,
    )
    if res is None:
        raise RuntimeError(f"Failed to execute git while creating worktree at {wt_path}.")
    if res.returncode != 0:
        try:
            if wt_parent.is_dir() and not any(wt_parent.iterdir()):
                wt_parent.rmdir()
        except OSError:
            pass
        err = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"Failed creating managed Git worktree at {wt_path}: {err}")

    effective_cwd = (wt_path / rel_subdir).resolve() if str(rel_subdir) != "." else wt_path.resolve()
    if not effective_cwd.is_dir():
        effective_cwd = wt_path.resolve()

    return {
        "repo_root": str(repo_root),
        "base_head": base_head,
        "worktree_path": str(wt_path.resolve()),
        "worktree_head": git_rev_parse_head(wt_path) or base_head,
        "effective_cwd": str(effective_cwd),
        "rel_subdir": str(rel_subdir),
    }


def remove_managed_worktree(
    repo_root: str | Path,
    worktree_path: str | Path,
    *,
    force: bool = False,
) -> bool:
    """Cleanly remove a managed Git worktree via `git worktree remove` + `prune`."""
    repo = Path(repo_root)
    wt = Path(worktree_path)
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(wt))
    res = _run_git(repo, args, timeout=30)
    ok = res is not None and res.returncode == 0
    _run_git(repo, ["worktree", "prune"], timeout=15)
    try:
        parent = wt.parent
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass
    return ok


def git_worktree_is_clean(cwd: Path, expected_head: str | None = None) -> bool:
    """Return True only if worktree has no tracked/untracked changes and HEAD has not moved."""
    if not cwd.is_dir():
        return True
    if expected_head:
        cur_head = git_rev_parse_head(cwd)
        if cur_head and cur_head != expected_head:
            return False
    res = _run_git(cwd, ["status", "--porcelain"])
    if res is None or res.returncode != 0:
        return False
    return not res.stdout.strip()


def summarize_git_diff(cwd: Path, pre_head: str | None = None) -> dict[str, Any]:
    """Collect a compact, read-only Git diff & untracked file summary after a run."""
    repo_root = git_repo_root(cwd)
    if repo_root is None:
        return {"is_git_repo": False}

    post_head = git_rev_parse_head(cwd)
    head_changed = bool(pre_head and post_head and pre_head != post_head)

    if head_changed and pre_head:
        stat_res = _run_git(cwd, ["diff", "--stat", pre_head])
        names_res = _run_git(cwd, ["diff", "--name-status", pre_head])
        diff_scope = f"{pre_head[:8]}..working-tree"
    else:
        stat_res = _run_git(cwd, ["diff", "--stat", "HEAD"])
        names_res = _run_git(cwd, ["diff", "--name-status", "HEAD"])
        if stat_res is None or stat_res.returncode != 0:
            stat_res = _run_git(cwd, ["diff", "--stat"])
            names_res = _run_git(cwd, ["diff", "--name-status"])
        diff_scope = "HEAD..working-tree"

    untracked_res = _run_git(cwd, ["ls-files", "--others", "--exclude-standard"])

    tracked_files: list[str] = []
    if names_res and names_res.returncode == 0:
        tracked_files = [line.strip() for line in names_res.stdout.splitlines() if line.strip()]

    untracked_files: list[str] = []
    if untracked_res and untracked_res.returncode == 0:
        untracked_files = [line.strip() for line in untracked_res.stdout.splitlines() if line.strip()]

    diff_stat = stat_res.stdout.strip() if (stat_res and stat_res.returncode == 0) else ""
    has_changes = bool(tracked_files or untracked_files or head_changed)

    return {
        "is_git_repo": True,
        "repo_root": str(repo_root),
        "pre_head": pre_head,
        "post_head": post_head,
        "head_changed": head_changed,
        "diff_scope": diff_scope,
        "has_changes": has_changes,
        "tracked_count": len(tracked_files),
        "tracked_files": tracked_files[:100],
        "untracked_count": len(untracked_files),
        "untracked_files": untracked_files[:100],
        "diff_stat": diff_stat,
    }


def format_git_diff_summary(summary: dict[str, Any]) -> str:
    """Format a compact `=== GIT DIFF SUMMARY ===` block for stdout."""
    if not summary.get("is_git_repo"):
        return ""
    lines = ["=== GIT DIFF SUMMARY ==="]
    lines.append(f"scope: {summary.get('diff_scope')}")
    if summary.get("head_changed"):
        pre_h = (summary.get("pre_head") or "?")[:12]
        post_h = (summary.get("post_head") or "?")[:12]
        lines.append(f"head_changed: {pre_h} -> {post_h}")
    if not summary.get("has_changes"):
        lines.append("changes: clean (no tracked or untracked modifications)")
        return "\n".join(lines)

    tracked = summary.get("tracked_files") or []
    untracked = summary.get("untracked_files") or []
    tracked_count = int(summary.get("tracked_count", len(tracked)))
    untracked_count = int(summary.get("untracked_count", len(untracked)))
    lines.append(f"tracked_changed: {tracked_count} | untracked_added: {untracked_count}")

    diff_stat = str(summary.get("diff_stat") or "").strip()
    if diff_stat:
        stat_lines = diff_stat.splitlines()
        if len(stat_lines) > 25:
            lines.extend(stat_lines[:22])
            lines.append(f"... ({len(stat_lines) - 23} more files) ...")
            lines.append(stat_lines[-1])
        else:
            lines.extend(stat_lines)

    if untracked:
        preview = untracked[:20]
        lines.append("untracked_files:")
        for f in preview:
            lines.append(f"  + {f}")
        if untracked_count > len(preview):
            lines.append(f"  ... (+{untracked_count - len(preview)} more)")
    return "\n".join(lines)


def _resolve_git_path(repo_root: Path, subpath: str, timeout: float = DEFAULT_NET_DELTA_TIMEOUT_SECONDS) -> Path | None:
    res = _run_git(repo_root, ["rev-parse", "--git-path", subpath], timeout=timeout)
    if res is None or res.returncode != 0:
        return None
    raw = res.stdout.strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = repo_root / p
    try:
        return p.resolve()
    except OSError:
        return p


def _quote_git_alt_entry(path_str: str) -> str:
    """Format a single directory for GIT_ALTERNATE_OBJECT_DIRECTORIES per Git C-quoting rules."""
    needs_quote = (
        path_str.startswith('"')
        or os.pathsep in path_str
        or '"' in path_str
        or "\n" in path_str
        or "\r" in path_str
    )
    if not needs_quote:
        return path_str
    escaped = (
        path_str.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _build_alternate_object_dirs(real_objects: Path, existing_env: str | None) -> str:
    parts = [_quote_git_alt_entry(str(real_objects))]
    if existing_env and existing_env.strip():
        parts.append(existing_env.strip())
    return os.pathsep.join(parts)


def _compute_rel_run_dir(repo_root: Path, run_dir: Path | None) -> tuple[str | None, bool]:
    """Return `(rel_posix_path_or_none, equals_repo_root)` when `run_dir` is inside `repo_root`."""
    if run_dir is None:
        return (None, False)
    try:
        rr = repo_root.resolve()
        rd = run_dir.expanduser().resolve()
    except OSError:
        return (None, False)
    if _path_key(rr) == _path_key(rd):
        return (None, True)
    try:
        rel = rd.relative_to(rr)
    except ValueError:
        return (None, False)
    rel_posix = rel.as_posix().strip("/")
    if not rel_posix or rel_posix == ".":
        return (None, True)
    return (rel_posix, False)


def _build_pathspec_args(rel_run_dir: str | None) -> list[str]:
    if rel_run_dir:
        return ["--", ".", f":(exclude,literal){rel_run_dir}"]
    return ["--", "."]


def _discover_filter_disable_args(
    repo_root: Path,
    timeout: float = DEFAULT_NET_DELTA_TIMEOUT_SECONDS,
) -> tuple[str, list[str], str | None]:
    """Enumerate configured `filter.<name>.(clean|process)` keys and build `-c` overrides to neutralize them.

    Prevents external clean/process filters (such as Git LFS or custom filters) from executing
    or mutating `.git/` during snapshotting.
    """
    outcome, rc, raw_out, raw_err, _ = _run_git_bounded_bytes(
        repo_root,
        ["config", "--null", "--get-regexp", r"^filter\..*\.(clean|process)$"],
        max_bytes=1024 * 1024,
        timeout=timeout,
    )
    if outcome == "timeout":
        return ("timeout", [], f"git config filter discovery timed out after {timeout:g}s")
    if outcome == "too_large":
        return ("unsupported", [], "git filter configuration output exceeded safety limit")
    # `git config --get-regexp` exits 1 when no keys match.
    if outcome == "error" and rc == 1:
        return ("ok", [], None)
    if outcome != "ok":
        err_txt = raw_err.decode("utf-8", errors="replace").strip() or f"git config exited with {rc}"
        return ("error", [], err_txt)

    filter_names: list[str] = []
    seen: set[str] = set()
    for entry in raw_out.split(b"\x00"):
        if not entry:
            continue
        if b"\n" in entry:
            key_b, val_b = entry.split(b"\n", 1)
        else:
            key_b, val_b = entry, b""
        if not val_b.strip():
            continue
        key_str = key_b.decode("utf-8", errors="surrogateescape")
        parts = key_str.split(".")
        if len(parts) < 3 or parts[0].lower() != "filter":
            continue
        fname = ".".join(parts[1:-1])
        if not fname:
            continue
        if any(ch in fname for ch in ("=", "\n", "\r", "\x00")) or any(0xDC80 <= ord(ch) <= 0xDCFF for ch in fname):
            return ("unsupported", [], "configured Git filter name cannot be safely overridden via -c")
        if fname not in seen:
            seen.add(fname)
            filter_names.append(fname)

    args: list[str] = []
    for fname in filter_names:
        args.extend(
            [
                "-c",
                f"filter.{fname}.clean=",
                "-c",
                f"filter.{fname}.process=",
                "-c",
                f"filter.{fname}.required=false",
            ]
        )
    return ("ok", args, None)


def _parse_porcelain_z(raw: bytes) -> list[tuple[str, bytes]]:
    """Parse `git status --porcelain=v1 -z` into `(xy_code, raw_path_bytes)` pairs."""
    if not raw:
        return []
    tokens = raw.split(b"\x00")
    entries: list[tuple[str, bytes]] = []
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        idx += 1
        if not tok:
            continue
        if len(tok) < 4 or tok[2:3] != b" ":
            continue
        xy = tok[:2].decode("ascii", errors="replace")
        raw_path = tok[3:]
        entries.append((xy, raw_path))
        # Rename/copy entries carry an extra NUL-terminated original path right after.
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if idx < n:
                idx += 1
    return entries


def _parse_name_status_z(raw: bytes) -> tuple[int, int, int, list[bytes]]:
    """Parse `git diff --name-status -z` into `(added, modified, deleted, raw_paths)`."""
    if not raw:
        return (0, 0, 0, [])
    tokens = raw.split(b"\x00")
    added = 0
    modified = 0
    deleted = 0
    paths: list[bytes] = []
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        idx += 1
        if not tok:
            continue
        code = tok.decode("ascii", errors="replace")
        kind = code[:1]
        if kind in ("R", "C"):
            if idx + 1 < n:
                # old_path = tokens[idx], new_path = tokens[idx + 1]
                paths.append(tokens[idx + 1])
                modified += 1
                idx += 2
            else:
                break
        else:
            if idx < n:
                paths.append(tokens[idx])
                if kind == "A":
                    added += 1
                elif kind == "D":
                    deleted += 1
                else:
                    modified += 1
                idx += 1
            else:
                break
    return (added, modified, deleted, paths)


def _count_binary_files_numstat_z(raw: bytes) -> int:
    """Count binary file changes from `git diff --numstat -z` output."""
    if not raw:
        return 0
    tokens = raw.split(b"\x00")
    count = 0
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        idx += 1
        if not tok:
            continue
        # Rename/copy in `--numstat -z` emits `ins\tdel\t\0old\0new\0`.
        if tok.startswith(b"-\t-\t"):
            count += 1
        if tok.endswith(b"\t"):
            idx += 2
    return count


def _detect_gitlink_paths_raw_z(raw: bytes) -> list[str]:
    """Detect submodule / nested-repo gitlink (mode 160000) paths from `git diff --raw -z`."""
    if not raw:
        return []
    tokens = raw.split(b"\x00")
    gitlinks: list[str] = []
    idx = 0
    n = len(tokens)
    while idx < n:
        meta_tok = tokens[idx]
        idx += 1
        if not meta_tok:
            continue
        if not meta_tok.startswith(b":"):
            continue
        meta_parts = meta_tok[1:].decode("ascii", errors="replace").split()
        is_gitlink = len(meta_parts) >= 2 and (meta_parts[0] == "160000" or meta_parts[1] == "160000")
        status_tok = meta_parts[4] if len(meta_parts) >= 5 else ""
        if status_tok[:1] in ("R", "C"):
            if idx + 1 < n:
                p = tokens[idx + 1].decode("utf-8", errors="replace")
                if is_gitlink:
                    gitlinks.append(p)
                idx += 2
            else:
                break
        else:
            if idx < n:
                p = tokens[idx].decode("utf-8", errors="replace")
                if is_gitlink:
                    gitlinks.append(p)
                idx += 1
            else:
                break
    return gitlinks


def _is_valid_git_oid(text: str) -> bool:
    s = text.strip()
    return len(s) in (40, 64) and all(c in "0123456789abcdefABCDEF" for c in s)


def _dedupe_warnings(warnings: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for w in warnings:
        clean = str(w).strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


class GitNetDeltaTracker:
    """Zero-pollution per-run net-delta `.patch` extractor using isolated Git index/objects.

    Captures working-tree state (tracked + non-ignored untracked files) before and after a
    delegated run inside a temporary `GIT_INDEX_FILE` + `GIT_OBJECT_DIRECTORY` backed by
    `GIT_ALTERNATE_OBJECT_DIRECTORIES`, ensuring zero writes to `.git/index` or `.git/objects`.
    All failures are fail-open and never abort or alter the provider's exit status.
    """

    def __init__(
        self,
        cwd: Path,
        *,
        run_dir: Path,
        pre_head: str | None = None,
        max_patch_bytes: int = DEFAULT_NET_DELTA_MAX_PATCH_BYTES,
        max_input_bytes: int = DEFAULT_NET_DELTA_MAX_INPUT_BYTES,
        max_input_paths: int = DEFAULT_NET_DELTA_MAX_INPUT_PATHS,
        max_status_bytes: int = DEFAULT_NET_DELTA_MAX_STATUS_BYTES,
        timeout: float = DEFAULT_NET_DELTA_TIMEOUT_SECONDS,
    ) -> None:
        self.cwd = Path(cwd)
        self.run_dir = Path(run_dir)
        self.pre_head = pre_head
        self.max_patch_bytes = max(1, int(max_patch_bytes))
        self.max_input_bytes = max(1, int(max_input_bytes))
        self.max_input_paths = max(1, int(max_input_paths))
        self.max_status_bytes = max(1024, int(max_status_bytes))
        self.timeout = max(0.5, float(timeout))

        self._repo_root: Path | None = None
        self._real_objects: Path | None = None
        self._real_index: Path | None = None
        self._rel_run_dir: str | None = None
        self._excluded_run_dir = False
        self._tmp_dir: Path | None = None
        self._tmp_objects: Path | None = None
        self._alt_object_dirs: str | None = None

        self._pre_tree: str | None = None
        self._pre_dirty = False
        self._snapshot_racy = False
        self._filter_disable_args: list[str] = []
        self._warnings: list[str] = []
        self._early_failure: tuple[str, str | None] | None = None
        self._finalized = False

    def cleanup(self) -> None:
        if self._tmp_dir is not None:
            tmp = self._tmp_dir
            self._tmp_dir = None

            def _on_rm_error(func: Any, path_str: str, _exc_info: Any) -> None:
                # Git creates read-only (0444) loose objects; clear read-only bit so Windows rmtree succeeds.
                try:
                    os.chmod(path_str, stat.S_IWRITE | stat.S_IREAD)
                    func(path_str)
                except OSError:
                    pass

            try:
                shutil.rmtree(tmp, onerror=_on_rm_error)
            except OSError:
                pass

    def _base_result(
        self,
        *,
        status: str,
        has_changes: bool = False,
        patch_path: str | None = None,
        patch_bytes: int = 0,
        post_head: str | None = None,
        changed_files: int = 0,
        tracked_changed: int = 0,
        untracked_added: int = 0,
        added: int = 0,
        modified: int = 0,
        deleted: int = 0,
        binary_files: int = 0,
        changed_paths: list[str] | None = None,
        diff_stat: str = "",
        error: str | None = None,
    ) -> dict[str, Any]:
        head_changed = bool(self.pre_head and post_head and self.pre_head != post_head)
        return {
            "attempted": True,
            "status": status,
            "has_changes": has_changes,
            "pre_dirty": self._pre_dirty,
            "patch_path": patch_path,
            "patch_bytes": patch_bytes,
            "max_patch_bytes": self.max_patch_bytes,
            "pre_head": self.pre_head,
            "post_head": post_head,
            "head_changed": head_changed,
            "changed_files": changed_files,
            "tracked_changed": tracked_changed,
            "untracked_added": untracked_added,
            "added": added,
            "modified": modified,
            "deleted": deleted,
            "binary_files": binary_files,
            "changed_paths": (changed_paths or [])[:DEFAULT_NET_DELTA_MAX_CHANGED_PATHS],
            "diff_stat": diff_stat,
            "excluded_run_dir": self._excluded_run_dir,
            "snapshot_racy": self._snapshot_racy,
            "warnings": _dedupe_warnings(self._warnings),
            "error": error,
        }

    def _snap_env(self, index_path: Path) -> dict[str, str]:
        assert self._tmp_objects is not None and self._alt_object_dirs is not None
        return {
            "GIT_INDEX_FILE": str(index_path),
            "GIT_OBJECT_DIRECTORY": str(self._tmp_objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": self._alt_object_dirs,
        }

    def _inspect_status(
        self,
        repo_root: Path,
        pathspec_args: list[str],
    ) -> tuple[str, str | None, bool, set[bytes], str | None]:
        """Run bounded `git status --porcelain=v1 -z --untracked-files=all` and enforce input budgets.

        Returns `(outcome, fingerprint_or_none, is_dirty, untracked_raw_paths, error_detail)`.
        """
        args = [
            *self._filter_disable_args,
            "-c",
            "core.quotepath=false",
            "-c",
            "core.fsmonitor=false",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            *pathspec_args,
        ]
        outcome, rc, raw_out, raw_err, total_bytes = _run_git_bounded_bytes(
            repo_root,
            args,
            max_bytes=self.max_status_bytes,
            timeout=self.timeout,
        )
        if outcome == "too_large":
            return (
                "too_large",
                None,
                True,
                set(),
                f"git status output exceeded {self.max_status_bytes} bytes ({total_bytes}+ bytes)",
            )
        if outcome == "timeout":
            return ("timeout", None, True, set(), f"git status timed out after {self.timeout:g}s")
        if outcome != "ok" or rc != 0:
            err_msg = raw_err.decode("utf-8", errors="replace").strip()
            if self._excluded_run_dir and ("pathspec" in err_msg.lower() or "exclude" in err_msg.lower()):
                return ("unsupported", None, True, set(), err_msg or "unsupported pathspec exclusion")
            return ("error", None, True, set(), err_msg or f"git status exited with {rc}")

        entries = _parse_porcelain_z(raw_out)
        if len(entries) > self.max_input_paths:
            return (
                "too_large",
                None,
                True,
                set(),
                f"dirty/untracked path count ({len(entries)}) exceeded limit ({self.max_input_paths})",
            )

        total_input_bytes = 0
        untracked_paths: set[bytes] = set()
        for xy, raw_rel_path in entries:
            clean_raw_rel = raw_rel_path.rstrip(b"/")
            display_rel = clean_raw_rel.decode("utf-8", errors="replace")
            if xy == "??":
                untracked_paths.add(clean_raw_rel)
            if raw_rel_path.endswith(b"/"):
                self._warnings.append(
                    f"nested repository or unexpanded directory cannot be fully represented in patch: {display_rel}"
                )
                continue
            # Deleted in working tree has nothing to hash.
            if xy[1] == "D":
                continue
            try:
                fs_path = repo_root / os.fsdecode(raw_rel_path)
                st = os.lstat(fs_path)
            except (OSError, ValueError):
                continue
            if stat.S_ISDIR(st.st_mode):
                if (fs_path / ".git").exists():
                    self._warnings.append(
                        f"dirty submodule or nested repository contents cannot be represented in parent patch: {display_rel}"
                    )
                continue
            if stat.S_ISREG(st.st_mode):
                total_input_bytes += int(st.st_size)
                if total_input_bytes > self.max_input_bytes:
                    return (
                        "too_large",
                        None,
                        True,
                        set(),
                        f"dirty/untracked file bytes exceeded {self.max_input_bytes} bytes limit",
                    )

        fp = hashlib.sha256(raw_out).hexdigest()
        return ("ok", fp, len(entries) > 0, untracked_paths, None)

    def _capture_tree(
        self,
        repo_root: Path,
        *,
        index_name: str,
        head_sha: str | None,
        is_dirty: bool,
        pathspec_args: list[str],
        force_head_tree: bool = False,
    ) -> tuple[str, str | None, str | None]:
        """Capture working-tree snapshot into isolated temp index/objects and return `(outcome, tree_oid, err)`."""
        assert self._tmp_dir is not None
        tmp_index = self._tmp_dir / index_name
        snap_env = self._snap_env(tmp_index)

        valid_head = head_sha.strip() if isinstance(head_sha, str) and _is_valid_git_oid(head_sha) else None
        if head_sha is not None and valid_head is None:
            return ("error", None, f"invalid commit OID for snapshot baseline: {head_sha!r}")

        # Direct commit-tree path: used either for an explicit historical `pre_head` or as a clean fast path
        # when no filters or in-repo `run_dir` exclusions apply. Always resolves `<head_sha>^{tree}`,
        # never the moving symbolic `HEAD`, and validates `GIT_ALTERNATE_OBJECT_DIRECTORIES`.
        if valid_head and force_head_tree:
            if not self._excluded_run_dir:
                st, rc, out, err = _run_git_checked(
                    repo_root,
                    ["rev-parse", "--verify", f"{valid_head}^{{tree}}"],
                    timeout=self.timeout,
                    env=snap_env,
                )
                if st == "timeout":
                    return (
                        "timeout",
                        None,
                        f"git rev-parse {valid_head[:12]}^{{tree}} timed out after {self.timeout:g}s",
                    )
                if st == "ok" and _is_valid_git_oid(out):
                    return ("ok", out.strip(), None)
                err_msg = (err or out).strip() or f"git rev-parse {valid_head[:12]}^{{tree}} failed ({rc})"
                return ("error", None, err_msg)

            # Historical pre_head with an in-repo excluded run_dir: build tree strictly from valid_head
            # (never from current working tree or current index) and strip rel_run_dir if tracked there.
            git_hist = [
                *self._filter_disable_args,
                "-c",
                "core.splitIndex=false",
                "-c",
                "core.fsmonitor=false",
            ]
            try:
                if tmp_index.exists():
                    tmp_index.unlink()
            except OSError:
                pass
            rt_st, rt_rc, rt_out, rt_err = _run_git_checked(
                repo_root,
                [*git_hist, "read-tree", valid_head],
                timeout=self.timeout,
                env=snap_env,
            )
            if rt_st == "timeout":
                return ("timeout", None, f"git read-tree timed out after {self.timeout:g}s")
            if rt_st != "ok":
                err_txt = (rt_err or rt_out).strip()
                return ("error", None, err_txt or f"git read-tree exited with {rt_rc}")
            if self._rel_run_dir:
                rm_st, rm_rc, rm_out, rm_err = _run_git_checked(
                    repo_root,
                    [
                        *git_hist,
                        "rm",
                        "--cached",
                        "-r",
                        "--ignore-unmatch",
                        "--quiet",
                        "--",
                        f":(literal){self._rel_run_dir}",
                    ],
                    timeout=self.timeout,
                    env=snap_env,
                )
                if rm_st == "timeout":
                    return ("timeout", None, f"git rm --cached timed out after {self.timeout:g}s")
                if rm_st != "ok":
                    err_txt = (rm_err or rm_out).strip()
                    if "pathspec" in err_txt.lower() or "literal" in err_txt.lower():
                        return ("unsupported", None, err_txt or "unsupported literal pathspec")
                    return ("error", None, err_txt or f"git rm --cached exited with {rm_rc}")
            wt_st, wt_rc, wt_out, wt_err = _run_git_checked(
                repo_root,
                [*git_hist, "write-tree"],
                timeout=self.timeout,
                env=snap_env,
            )
            if wt_st == "timeout":
                return ("timeout", None, f"git write-tree timed out after {self.timeout:g}s")
            if wt_st != "ok" or not _is_valid_git_oid(wt_out):
                err_txt = (wt_err or wt_out).strip()
                return ("error", None, err_txt or f"git write-tree exited with {wt_rc}")
            return ("ok", wt_out.strip(), None)

        if valid_head and not is_dirty and not self._excluded_run_dir and not self._filter_disable_args:
            st, rc, out, err = _run_git_checked(
                repo_root,
                ["rev-parse", "--verify", f"{valid_head}^{{tree}}"],
                timeout=self.timeout,
                env=snap_env,
            )
            if st == "timeout":
                return ("timeout", None, f"git rev-parse {valid_head[:12]}^{{tree}} timed out after {self.timeout:g}s")
            if st == "ok" and _is_valid_git_oid(out):
                return ("ok", out.strip(), None)
            # Do not fall back to real objects; fail cleanly if alternate object DB failed.
            err_msg = (err or out).strip() or f"git rev-parse {valid_head[:12]}^{{tree}} failed ({rc})"
            return ("error", None, err_msg)

        git_base = [
            *self._filter_disable_args,
            "-c",
            "core.splitIndex=false",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "advice.addEmbeddedRepo=false",
        ]

        def _add_and_write_tree() -> tuple[str, str | None, str | None]:
            if self._excluded_run_dir and self._rel_run_dir:
                rm_st, rm_rc, rm_out, rm_err = _run_git_checked(
                    repo_root,
                    [
                        *git_base,
                        "rm",
                        "--cached",
                        "-r",
                        "--ignore-unmatch",
                        "--quiet",
                        "--",
                        f":(literal){self._rel_run_dir}",
                    ],
                    timeout=self.timeout,
                    env=snap_env,
                )
                if rm_st == "timeout":
                    return ("timeout", None, f"git rm --cached timed out after {self.timeout:g}s")
                if rm_st != "ok":
                    err_txt = (rm_err or rm_out).strip()
                    if "pathspec" in err_txt.lower() or "literal" in err_txt.lower():
                        return ("unsupported", None, err_txt or "unsupported literal pathspec")
                    # Non-fatal if index does not exist yet (unborn HEAD)
                    if tmp_index.exists():
                        return ("error", None, err_txt or f"git rm --cached exited with {rm_rc}")

            add_st, add_rc, add_out, add_err = _run_git_checked(
                repo_root,
                [*git_base, "add", "-A", *pathspec_args],
                timeout=self.timeout,
                env=snap_env,
            )
            if add_st == "timeout":
                return ("timeout", None, f"git add -A timed out after {self.timeout:g}s")
            if add_st != "ok":
                err_txt = (add_err or add_out).strip()
                if self._excluded_run_dir and ("pathspec" in err_txt.lower() or "exclude" in err_txt.lower()):
                    return ("unsupported", None, err_txt or "unsupported pathspec exclusion")
                return ("error", None, err_txt or f"git add -A exited with {add_rc}")

            wt_st, wt_rc, wt_out, wt_err = _run_git_checked(
                repo_root,
                [*git_base, "write-tree"],
                timeout=self.timeout,
                env=snap_env,
            )
            if wt_st == "timeout":
                return ("timeout", None, f"git write-tree timed out after {self.timeout:g}s")
            if wt_st != "ok" or not _is_valid_git_oid(wt_out):
                err_txt = (wt_err or wt_out).strip()
                return ("error", None, err_txt or f"git write-tree exited with {wt_rc}")
            return ("ok", wt_out.strip(), None)

        # Primary fast path: copy real index to reuse stat-cache (O(dirty files) on large repos).
        copied_index = False
        if self._real_index is not None and self._real_index.is_file():
            try:
                if tmp_index.exists():
                    tmp_index.unlink()
                shutil.copyfile(self._real_index, tmp_index)
                copied_index = True
            except OSError:
                copied_index = False
                try:
                    if tmp_index.exists():
                        tmp_index.unlink()
                except OSError:
                    pass

        outcome, tree_oid, err = _add_and_write_tree()
        if outcome == "ok" and tree_oid:
            return ("ok", tree_oid, None)
        if outcome in ("timeout", "unsupported"):
            return (outcome, None, err)

        # Single fallback when copied index was missing/torn/unreadable: rebuild temp index via read-tree.
        if copied_index or valid_head:
            try:
                if tmp_index.exists():
                    tmp_index.unlink()
            except OSError:
                pass
            rt_args = [*git_base, "read-tree", valid_head] if valid_head else [*git_base, "read-tree", "--empty"]
            rt_st, rt_rc, rt_out, rt_err = _run_git_checked(
                repo_root,
                rt_args,
                timeout=self.timeout,
                env=snap_env,
            )
            if rt_st == "timeout":
                return ("timeout", None, f"git read-tree timed out after {self.timeout:g}s")
            if rt_st != "ok":
                err_txt = (rt_err or rt_out).strip()
                return ("error", None, err_txt or f"git read-tree exited with {rt_rc}")
            return _add_and_write_tree()

        return (outcome, None, err)

    def capture_pre(self) -> None:
        """Capture pre-run snapshot. Never raises; records fail-open error internally."""
        try:
            repo_root = git_repo_root(self.cwd)
            if repo_root is None:
                self._early_failure = ("not_git_repo", None)
                return
            self._repo_root = repo_root

            current_head = git_rev_parse_head(repo_root)
            if self.pre_head is None:
                self.pre_head = current_head
            historical_pre_head = bool(
                self.pre_head and current_head and self.pre_head.strip() != current_head.strip()
            )

            rel_run_dir, equals_root = _compute_rel_run_dir(repo_root, self.run_dir)
            if equals_root:
                self._early_failure = ("unsupported", "run_dir cannot equal the Git repository root")
                return
            self._rel_run_dir = rel_run_dir
            self._excluded_run_dir = rel_run_dir is not None

            flt_outcome, flt_args, flt_err = _discover_filter_disable_args(repo_root, timeout=self.timeout)
            if flt_outcome != "ok":
                self._early_failure = (flt_outcome, flt_err)
                return
            self._filter_disable_args = flt_args

            real_objects = _resolve_git_path(repo_root, "objects", timeout=self.timeout)
            if real_objects is None or not real_objects.is_dir():
                self._early_failure = ("error", "could not resolve Git objects directory")
                return
            self._real_objects = real_objects
            self._real_index = _resolve_git_path(repo_root, "index", timeout=self.timeout)

            tmp_dir = Path(tempfile.mkdtemp(prefix="cli-pair-delta-"))
            tmp_objects = tmp_dir / "objects"
            tmp_objects.mkdir(parents=True, exist_ok=True)
            self._tmp_dir = tmp_dir
            self._tmp_objects = tmp_objects
            self._alt_object_dirs = _build_alternate_object_dirs(
                real_objects,
                os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES"),
            )

            pathspec_args = _build_pathspec_args(self._rel_run_dir)
            st_outcome, pre_fp, is_dirty, _, st_err = self._inspect_status(repo_root, pathspec_args)
            if st_outcome != "ok":
                self._early_failure = (st_outcome, st_err)
                self.cleanup()
                return
            self._pre_dirty = is_dirty

            if historical_pre_head and is_dirty:
                self._early_failure = (
                    "unsupported",
                    "requested pre_head differs from current HEAD on a dirty working tree",
                )
                self.cleanup()
                return

            tr_outcome, pre_tree, tr_err = self._capture_tree(
                repo_root,
                index_name="index_pre",
                head_sha=self.pre_head,
                is_dirty=is_dirty,
                pathspec_args=pathspec_args,
                force_head_tree=historical_pre_head,
            )
            if tr_outcome != "ok" or not pre_tree:
                self._early_failure = (tr_outcome, tr_err)
                self.cleanup()
                return
            self._pre_tree = pre_tree

            # Check for concurrent modifications during dirty pre-snapshot capture.
            if is_dirty and pre_fp is not None:
                st2_outcome, pre_fp2, _, _, _ = self._inspect_status(repo_root, pathspec_args)
                if st2_outcome == "ok" and pre_fp2 is not None and pre_fp2 != pre_fp:
                    self._snapshot_racy = True
                    self._warnings.append("workspace changed while capturing pre-run snapshot")
        except Exception as exc:
            self._early_failure = ("error", str(exc))
            self.cleanup()

    def finalize(self) -> dict[str, Any]:
        """Capture post-run snapshot, emit `net-delta.patch` if non-empty, and always clean temp dir."""
        if self._finalized:
            return self._base_result(status="error", error="net-delta tracker already finalized")
        self._finalized = True
        try:
            if self._early_failure is not None:
                st, err = self._early_failure
                post_head = git_rev_parse_head(self._repo_root) if self._repo_root and self._repo_root.is_dir() else None
                return self._base_result(status=st, post_head=post_head, error=err)

            if self._repo_root is None or not self._repo_root.is_dir():
                return self._base_result(status="not_git_repo")
            if self._pre_tree is None or self._tmp_dir is None:
                return self._base_result(status="error", error="pre-run snapshot was not initialized")

            repo_root = self._repo_root
            post_head = git_rev_parse_head(repo_root)
            pathspec_args = _build_pathspec_args(self._rel_run_dir)

            # Re-discover filters in case the worker added a new clean/process filter during the run.
            flt_outcome, flt_args, flt_err = _discover_filter_disable_args(repo_root, timeout=self.timeout)
            if flt_outcome != "ok":
                return self._base_result(status=flt_outcome, post_head=post_head, error=flt_err)
            if flt_args:
                self._filter_disable_args = flt_args

            # Refresh real index path in case anything changed.
            self._real_index = _resolve_git_path(repo_root, "index", timeout=self.timeout)

            st_outcome, post_fp, post_dirty, post_untracked, st_err = self._inspect_status(repo_root, pathspec_args)
            if st_outcome != "ok":
                return self._base_result(status=st_outcome, post_head=post_head, error=st_err)

            # Clean-to-clean with identical HEAD fast path: zero work, zero temp objects.
            if (
                not self._pre_dirty
                and not post_dirty
                and not self._excluded_run_dir
                and not self._filter_disable_args
                and self.pre_head
                and post_head == self.pre_head
            ):
                return self._base_result(status="clean", has_changes=False, post_head=post_head)

            tr_outcome, post_tree, tr_err = self._capture_tree(
                repo_root,
                index_name="index_post",
                head_sha=post_head,
                is_dirty=post_dirty,
                pathspec_args=pathspec_args,
            )
            if tr_outcome != "ok" or not post_tree:
                return self._base_result(status=tr_outcome, post_head=post_head, error=tr_err)

            if post_dirty and post_fp is not None:
                st2_outcome, post_fp2, _, _, _ = self._inspect_status(repo_root, pathspec_args)
                if st2_outcome == "ok" and post_fp2 is not None and post_fp2 != post_fp:
                    self._snapshot_racy = True
                    self._warnings.append("workspace changed while capturing post-run snapshot")

            if post_tree == self._pre_tree:
                return self._base_result(status="clean", has_changes=False, post_head=post_head)

            diff_env = self._snap_env(self._tmp_dir / "index_post")
            diff_base = [
                "-c",
                "core.quotepath=false",
                "-c",
                "diff.noprefix=false",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--src-prefix=a/",
                "--dst-prefix=b/",
            ]

            ns_outcome, _, ns_bytes, ns_err, _ = _run_git_bounded_bytes(
                repo_root,
                [*diff_base, "--name-status", "-z", self._pre_tree, post_tree],
                max_bytes=self.max_status_bytes,
                timeout=self.timeout,
                env=diff_env,
            )
            if ns_outcome != "ok":
                err_txt = ns_err.decode("utf-8", errors="replace").strip() or f"git diff --name-status failed ({ns_outcome})"
                return self._base_result(status=ns_outcome, has_changes=True, post_head=post_head, error=err_txt)

            added, modified, deleted, raw_paths = _parse_name_status_z(ns_bytes)
            changed_files = len(raw_paths)
            untracked_added = sum(1 for p in raw_paths if p in post_untracked)
            tracked_changed = changed_files - untracked_added
            paths = [p.decode("utf-8", errors="replace") for p in raw_paths]

            num_outcome, _, num_bytes, _, _ = _run_git_bounded_bytes(
                repo_root,
                [*diff_base, "--numstat", "-z", self._pre_tree, post_tree],
                max_bytes=self.max_status_bytes,
                timeout=self.timeout,
                env=diff_env,
            )
            binary_files = _count_binary_files_numstat_z(num_bytes) if num_outcome == "ok" else 0

            raw_outcome, _, raw_bytes, _, _ = _run_git_bounded_bytes(
                repo_root,
                [*diff_base, "--raw", "-z", self._pre_tree, post_tree],
                max_bytes=self.max_status_bytes,
                timeout=self.timeout,
                env=diff_env,
            )
            if raw_outcome == "ok":
                for gl_path in _detect_gitlink_paths_raw_z(raw_bytes):
                    self._warnings.append(
                        f"submodule/nested-repo gitlink changed (not fully self-contained in patch): {gl_path}"
                    )

            stat_st, _, stat_out, _ = _run_git_checked(
                repo_root,
                [*diff_base, "--stat", self._pre_tree, post_tree],
                timeout=self.timeout,
                env=diff_env,
            )
            diff_stat = stat_out.strip() if stat_st == "ok" else ""

            self.run_dir.mkdir(parents=True, exist_ok=True)
            final_patch_path = self.run_dir / NET_DELTA_PATCH_FILENAME
            tmp_patch_path = self.run_dir / f".{NET_DELTA_PATCH_FILENAME}.tmp.{os.getpid()}"
            published = False
            try:
                try:
                    if tmp_patch_path.exists():
                        tmp_patch_path.unlink()
                except OSError:
                    pass

                p_outcome, _, _, p_err, p_bytes = _run_git_bounded_bytes(
                    repo_root,
                    [*diff_base, "--binary", "--full-index", self._pre_tree, post_tree],
                    max_bytes=self.max_patch_bytes,
                    timeout=self.timeout,
                    env=diff_env,
                    output_file=tmp_patch_path,
                )
                if p_outcome != "ok":
                    err_txt = (
                        f"patch exceeded {self.max_patch_bytes} bytes limit ({p_bytes}+ bytes)"
                        if p_outcome == "too_large"
                        else (
                            f"git diff timed out after {self.timeout:g}s"
                            if p_outcome == "timeout"
                            else (p_err.decode("utf-8", errors="replace").strip() or "git diff failed")
                        )
                    )
                    return self._base_result(
                        status=p_outcome,
                        has_changes=True,
                        patch_path=None,
                        patch_bytes=p_bytes if p_outcome == "too_large" else 0,
                        post_head=post_head,
                        changed_files=changed_files,
                        tracked_changed=tracked_changed,
                        untracked_added=untracked_added,
                        added=added,
                        modified=modified,
                        deleted=deleted,
                        binary_files=binary_files,
                        changed_paths=paths,
                        diff_stat=diff_stat,
                        error=err_txt,
                    )

                if p_bytes == 0:
                    return self._base_result(status="clean", has_changes=False, post_head=post_head)

                os.replace(tmp_patch_path, final_patch_path)
                published = True
                return self._base_result(
                    status="ok",
                    has_changes=True,
                    patch_path=str(final_patch_path.resolve()),
                    patch_bytes=p_bytes,
                    post_head=post_head,
                    changed_files=changed_files,
                    tracked_changed=tracked_changed,
                    untracked_added=untracked_added,
                    added=added,
                    modified=modified,
                    deleted=deleted,
                    binary_files=binary_files,
                    changed_paths=paths,
                    diff_stat=diff_stat,
                )
            finally:
                if not published:
                    try:
                        if tmp_patch_path.exists():
                            tmp_patch_path.unlink()
                    except OSError:
                        pass
        except Exception as exc:
            return self._base_result(status="error", error=str(exc))
        finally:
            self.cleanup()


def _format_stat_lines(diff_stat: str) -> list[str]:
    clean = str(diff_stat or "").strip()
    if not clean:
        return []
    stat_lines = clean.splitlines()
    if len(stat_lines) > 25:
        return [*stat_lines[:22], f"... ({len(stat_lines) - 23} more files) ...", stat_lines[-1]]
    return stat_lines


def format_net_delta_summary(
    net_delta: dict[str, Any] | None,
    fallback_diff_summary: dict[str, Any] | None = None,
) -> str:
    """Format `=== GIT DIFF SUMMARY ===` preferring per-run `net_delta` with legacy fallback."""
    if not isinstance(net_delta, dict) or not net_delta.get("attempted"):
        return format_git_diff_summary(fallback_diff_summary) if isinstance(fallback_diff_summary, dict) else ""

    status = str(net_delta.get("status") or "error")
    if status == "not_git_repo":
        return ""

    lines = ["=== GIT DIFF SUMMARY ==="]

    if status in ("ok", "clean"):
        lines.append("scope: pre-run..post-run")
        if net_delta.get("head_changed"):
            pre_h = (net_delta.get("pre_head") or "?")[:12]
            post_h = (net_delta.get("post_head") or "?")[:12]
            lines.append(f"head_changed: {pre_h} -> {post_h}")
        if net_delta.get("pre_dirty"):
            lines.append("workspace_note: pre-existing uncommitted changes excluded from run delta")
        if status == "clean" or not net_delta.get("has_changes"):
            lines.append("changes: clean (no net modifications in this run)")
        else:
            changed_files = int(net_delta.get("changed_files", 0))
            tracked_changed = int(net_delta.get("tracked_changed", 0))
            untracked_added = int(net_delta.get("untracked_added", 0))
            added = int(net_delta.get("added", 0))
            modified = int(net_delta.get("modified", 0))
            deleted = int(net_delta.get("deleted", 0))
            binary_files = int(net_delta.get("binary_files", 0))
            bin_part = f" | binary: {binary_files}" if binary_files else ""
            lines.append(f"tracked_changed: {tracked_changed} | untracked_added: {untracked_added}")
            lines.append(
                f"changed_files: {changed_files} (added: {added} | modified: {modified} | deleted: {deleted}{bin_part})"
            )
            lines.extend(_format_stat_lines(str(net_delta.get("diff_stat") or "")))
            patch_path = net_delta.get("patch_path")
            if isinstance(patch_path, str) and patch_path:
                patch_bytes = int(net_delta.get("patch_bytes", 0))
                lines.append(f"patch: {patch_path} ({patch_bytes} bytes)")
        if net_delta.get("snapshot_racy"):
            lines.append("snapshot_racy: True (workspace changed concurrently while snapshotting)")
        warnings = net_delta.get("warnings") or []
        for w in warnings[:5]:
            lines.append(f"warning: {w}")
        if len(warnings) > 5:
            lines.append(f"warning: ... (+{len(warnings) - 5} more)")
        return "\n".join(lines)

    # Degraded / unavailable net_delta: report reason, any captured net stats, plus legacy fallback.
    err_detail = str(net_delta.get("error") or "").strip()
    reason = f"{status}: {err_detail}" if err_detail else status
    lines.append(f"net_delta: unavailable ({reason})")
    if net_delta.get("head_changed"):
        pre_h = (net_delta.get("pre_head") or "?")[:12]
        post_h = (net_delta.get("post_head") or "?")[:12]
        lines.append(f"head_changed: {pre_h} -> {post_h}")
    if net_delta.get("changed_files"):
        changed_files = int(net_delta.get("changed_files", 0))
        added = int(net_delta.get("added", 0))
        modified = int(net_delta.get("modified", 0))
        deleted = int(net_delta.get("deleted", 0))
        lines.append(f"net_delta_counts: {changed_files} (added: {added} | modified: {modified} | deleted: {deleted})")
        lines.extend(_format_stat_lines(str(net_delta.get("diff_stat") or "")))
    elif isinstance(fallback_diff_summary, dict) and fallback_diff_summary.get("is_git_repo"):
        legacy_block = format_git_diff_summary(fallback_diff_summary)
        if legacy_block:
            legacy_lines = legacy_block.splitlines()
            for ln in legacy_lines[1:]:
                if ln.startswith("scope: "):
                    lines.append(f"legacy_{ln}")
                else:
                    lines.append(ln)
    return "\n".join(lines)


def should_print_net_delta_summary(
    net_delta: dict[str, Any] | None,
    fallback_diff_summary: dict[str, Any] | None = None,
    *,
    worktree: bool = False,
) -> bool:
    """Return True when stdout should render `=== GIT DIFF SUMMARY ===`."""
    if isinstance(net_delta, dict) and net_delta.get("attempted"):
        status = str(net_delta.get("status") or "error")
        if status == "not_git_repo":
            return False
        if worktree:
            return True
        if status != "clean":
            return True
        return bool(
            net_delta.get("head_changed")
            or net_delta.get("pre_dirty")
            or net_delta.get("warnings")
        )
    return bool(
        isinstance(fallback_diff_summary, dict)
        and fallback_diff_summary.get("is_git_repo")
        and (
            fallback_diff_summary.get("has_changes")
            or fallback_diff_summary.get("head_changed")
            or worktree
        )
    )


def inspect_tracked_worktrees(runs_root: Path) -> list[dict[str, Any]]:
    """Audit all wrapper-managed worktrees recorded under `runs_root`."""
    if not runs_root.is_dir():
        return []
    dirs = [p for p in runs_root.iterdir() if _is_run_dir(p)]
    dirs.sort(key=_run_sort_key, reverse=True)

    repo_wt_cache: dict[str, dict[str, dict[str, str]]] = {}
    results: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for run_dir in dirs:
        meta = _read_json_safe(run_dir / "meta.json")
        live = _read_json_safe(run_dir / "live.json") or {}
        wt_path_str = (meta or {}).get("worktree_path") or live.get("worktree_path")
        if not isinstance(wt_path_str, str) or not wt_path_str.strip():
            continue
        key = _path_key(wt_path_str)
        if key in seen_paths:
            continue
        seen_paths.add(key)

        repo_root_str = (meta or {}).get("worktree_repo_root") or live.get("worktree_repo_root")
        if not repo_root_str:
            orig_cwd = (meta or {}).get("cwd") or live.get("cwd")
            if isinstance(orig_cwd, str) and Path(orig_cwd).is_dir():
                rr = git_repo_root(Path(orig_cwd))
                if rr is not None:
                    repo_root_str = str(rr)

        registered = False
        if isinstance(repo_root_str, str) and Path(repo_root_str).is_dir():
            repo_key = _path_key(repo_root_str)
            if repo_key not in repo_wt_cache:
                repo_wt_cache[repo_key] = list_git_worktrees(Path(repo_root_str))
            registered = key in repo_wt_cache[repo_key]

        wt_path = Path(wt_path_str)
        exists = wt_path.is_dir()
        base_head = (meta or {}).get("worktree_head") or (meta or {}).get("base_head") or live.get("base_head")
        running = meta is None and _pid_alive(live.get("wrapper_pid"))

        dirty = False
        head_changed = False
        tracked_count = 0
        untracked_count = 0
        if exists:
            diff_summary = summarize_git_diff(wt_path, base_head)
            if diff_summary.get("is_git_repo"):
                dirty = bool(diff_summary.get("has_changes"))
                head_changed = bool(diff_summary.get("head_changed"))
                tracked_count = int(diff_summary.get("tracked_count", 0))
                untracked_count = int(diff_summary.get("untracked_count", 0))

        results.append(
            {
                "run_name": run_dir.name,
                "run_dir": str(run_dir),
                "worktree_path": wt_path_str,
                "repo_root": repo_root_str,
                "managed": bool((meta or {}).get("worktree_managed", live.get("worktree_managed", False))),
                "running": running,
                "status": (meta or {}).get("status") or ("running" if running else "orphaned"),
                "exists": exists,
                "registered": registered,
                "dirty": dirty,
                "head_changed": head_changed,
                "tracked_count": tracked_count,
                "untracked_count": untracked_count,
                "base_head": base_head,
            }
        )
    return results
