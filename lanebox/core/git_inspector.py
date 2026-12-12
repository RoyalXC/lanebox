"""Git branch tag normalization and SQL/migration file change detection."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import subprocess
from typing import Iterable


def normalize_tag(raw: str) -> str:
    """Convert a git branch or custom identifier into a DNS-safe lowercase lane tag (<= 55 chars)."""
    norm = re.sub(r"[^a-z0-9-]+", "-", raw.strip().lower())
    norm = re.sub(r"-{2,}", "-", norm).strip("-")
    if not norm:
        raise ValueError(f"Tag {raw!r} normalizes to an empty string")
    if len(norm) > 55:
        prefix = norm[:48].rstrip("-")
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:6]
        norm = f"{prefix}-{digest}" if prefix else digest
    return norm


def _run_git(repo_dir: Path, *args: str, timeout: int = 10) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def detect_sql_changes(
    repo_dir: Path,
    *,
    target_commit: str = "HEAD",
    base_branch: str = "main",
    patterns: Iterable[str] = ("\\.sql$", "/db/migration/", "liquibase", "flyway"),
    limit: int = 20,
) -> list[str]:
    """Return sorted paths of SQL/migration files changed vs base branch (plus dirty tree if HEAD)."""
    if not (repo_dir / ".git").exists() and _run_git(repo_dir, "rev-parse", "--is-inside-work-tree").returncode != 0:
        return []

    compiled = [re.compile(p, re.IGNORECASE) for p in patterns]

    def _matches(path_str: str) -> bool:
        return any(rx.search(path_str) for rx in compiled)

    base_ref = ""
    candidates = [
        f"refs/remotes/origin/{base_branch}",
        base_branch,
        "refs/remotes/origin/main",
        "main",
        "refs/remotes/origin/master",
        "master",
    ]
    for cand in candidates:
        if _run_git(repo_dir, "rev-parse", "--verify", "--quiet", cand).returncode == 0:
            base_ref = cand
            break

    hits: set[str] = set()
    if base_ref:
        diff_proc = _run_git(repo_dir, "diff", "--name-only", f"{base_ref}...{target_commit}")
    else:
        diff_proc = _run_git(repo_dir, "diff", "--name-only", f"{target_commit}~1", target_commit)
    if diff_proc.returncode == 0:
        for line in diff_proc.stdout.splitlines():
            p = line.strip()
            if p and _matches(p):
                hits.add(p)

    if target_commit == "HEAD":
        st_proc = _run_git(repo_dir, "status", "--porcelain")
        if st_proc.returncode == 0:
            for line in st_proc.stdout.splitlines():
                p = line[3:].strip() if len(line) > 3 else ""
                if " -> " in p:
                    p = p.split(" -> ", 1)[1].strip()
                if p and _matches(p):
                    hits.add(p)

    return sorted(hits)[:limit]


def _resolve_base_ref(repo_dir: Path, base_branch: str = "main") -> str:
    for cand in (
        f"refs/remotes/origin/{base_branch}",
        base_branch,
        "refs/remotes/origin/main",
        "main",
        "refs/remotes/origin/master",
        "master",
    ):
        if _run_git(repo_dir, "rev-parse", "--verify", "--quiet", cand).returncode == 0:
            return cand
    return ""


def count_commits_behind(repo_dir: Path, *, target_ref: str = "HEAD", base_branch: str = "main") -> int:
    """Return number of commits `target_ref` is behind `base_branch` (`0` if up to date or unavailable)."""
    base_ref = _resolve_base_ref(repo_dir, base_branch=base_branch)
    if not base_ref:
        return 0
    proc = _run_git(repo_dir, "rev-list", "--count", f"{target_ref}..{base_ref}")
    if proc.returncode != 0:
        return 0
    try:
        return max(0, int(proc.stdout.strip() or "0"))
    except ValueError:
        return 0


def is_commit_merged_into_base(repo_dir: Path, commit_sha: str, *, base_branch: str = "main") -> bool:
    """Return True if `commit_sha` is an ancestor of `base_branch` (`origin/main` or `main`)."""
    sha = str(commit_sha or "").strip()
    if not sha or not (repo_dir / ".git").exists():
        return False
    base_ref = _resolve_base_ref(repo_dir, base_branch=base_branch)
    if not base_ref:
        return False
    return _run_git(repo_dir, "merge-base", "--is-ancestor", sha, base_ref).returncode == 0
