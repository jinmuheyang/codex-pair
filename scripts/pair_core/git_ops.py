"""Git repository inspection, diff summarization, and wrapper-managed detached worktree lifecycle."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .common import _is_run_dir, _pid_alive, _read_json_safe, _run_sort_key


def _run_git(cwd: Path, args: list[str], timeout: int = 15) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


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
