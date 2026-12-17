"""Local Git and remote GitLab/GitHub MR/PR merge status detectors."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, Mapping
import urllib.parse
import urllib.request

from ...core.git_inspector import is_commit_merged_into_base

logger = logging.getLogger(__name__)


class GitSSHMergeDetector:
    """Verify a deployed commit against a fresh target branch fetched from a trusted SSH URL."""

    name = "git_ssh"

    def __init__(self, repositories: Mapping[str, str], *, target_branch: str = "master", timeout: int = 60) -> None:
        self.repositories = {str(k): str(v).strip() for k, v in repositories.items()}
        self.target_branch = str(target_branch or "master").strip()
        self.timeout = max(5, int(timeout))

    def is_merged(
        self,
        *,
        service: str,
        branch: str,
        commit_sha: str,
        base_branch: str = "master",
        worktree_dir: str = "",
    ) -> dict[str, Any]:
        _ = branch
        remote = self.repositories.get(service, "")
        sha = str(commit_sha or "").strip().lower()
        wt = Path(worktree_dir) if worktree_dir else None
        if not remote or not sha or not re.fullmatch(r"[0-9a-f]{40}", sha) or wt is None or not wt.is_dir():
            return {"merged": False, "merged_at": "", "source": self.name, "reason": "missing_or_invalid_identity"}
        # The configured mapping is the trust boundary. Never use a worktree's mutable origin URL.
        if not (remote.startswith("git@") or remote.startswith("ssh://")) or remote.startswith("-"):
            return {"merged": False, "merged_at": "", "source": self.name, "reason": "untrusted_remote_scheme"}
        target = self.target_branch or base_branch
        if not target or target.startswith("-") or any(ch.isspace() for ch in target):
            return {"merged": False, "merged_at": "", "source": self.name, "reason": "invalid_target_branch"}
        target_key = re.sub(r"[^A-Za-z0-9._-]", "_", target)
        ref = f"refs/lanebox/merge-target/{target_key}/{sha}"

        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "-C", str(wt), *args], capture_output=True, text=True,
                timeout=self.timeout, check=False, env={**os.environ, "LC_ALL": "C"},
            )

        try:
            shallow = run("rev-parse", "--is-shallow-repository")
            if shallow.returncode != 0 or shallow.stdout.strip().lower() != "false":
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "shallow_or_unverifiable_repository"}
            present = run("cat-file", "-e", f"{sha}^{{commit}}")
            if present.returncode != 0:
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "deployed_commit_missing"}
            # Keep this probe away from FETCH_HEAD: deploy sync consumes that pseudo-ref
            # between its fetch, diff, and reset steps in this same worktree.
            refspec = f"+refs/heads/{target}:{ref}"
            filter_probe = run(
                "fetch", "--dry-run", "--no-tags", "--no-write-fetch-head", "--filter=blob:none",
                remote, refspec,
            )
            if filter_probe.returncode != 0:
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "fetch_failed"}
            unsupported_filter_messages = (
                "filtering not recognized by server",
                "server does not support filter",
            )
            if any(message in filter_probe.stderr.lower() for message in unsupported_filter_messages):
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "blob_filter_unsupported"}
            fetched = run(
                "fetch", "--no-tags", "--no-write-fetch-head", "--filter=blob:none", "--force",
                remote, refspec,
            )
            if fetched.returncode != 0:
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "fetch_failed"}
            if any(message in fetched.stderr.lower() for message in unsupported_filter_messages):
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "blob_filter_unsupported"}
            shallow_after_fetch = run("rev-parse", "--is-shallow-repository")
            if shallow_after_fetch.returncode != 0 or shallow_after_fetch.stdout.strip().lower() != "false":
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "incomplete_target_history"}
            target_sha = run("rev-parse", "--verify", f"{ref}^{{commit}}")
            if target_sha.returncode != 0:
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "target_unavailable"}
            # A complete target ancestry must be locally available before declaring true.
            # Traverse commit objects only: blob:none promisor clones intentionally omit blobs.
            commit_history = run("rev-list", "--missing=print", target_sha.stdout.strip())
            if commit_history.returncode != 0 or any(line.startswith("?") for line in commit_history.stdout.splitlines()):
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "incomplete_target_history"}
            anc = run("merge-base", "--is-ancestor", sha, target_sha.stdout.strip())
            if anc.returncode not in (0, 1):
                return {"merged": False, "merged_at": "", "source": self.name, "reason": "ancestry_check_failed"}
            return {"merged": anc.returncode == 0, "merged_at": "", "source": self.name, "reason": "ancestor" if anc.returncode == 0 else "not_ancestor"}
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("git SSH merge check failed service=%s reason=%s", service, type(exc).__name__)
            return {"merged": False, "merged_at": "", "source": self.name, "reason": "git_command_error"}


class GitLocalMergeDetector:
    """Checks whether a commit is an ancestor of the local worktree's base branch."""

    name = "git_local"

    def is_merged(
        self,
        *,
        service: str,
        branch: str,
        commit_sha: str,
        base_branch: str = "main",
        worktree_dir: str = "",
    ) -> dict[str, Any]:
        _ = (service, branch)
        if not worktree_dir or not commit_sha:
            return {"merged": False, "merged_at": "", "source": self.name}
        wt = Path(worktree_dir)
        if not wt.is_dir():
            return {"merged": False, "merged_at": "", "source": self.name}
        merged = is_commit_merged_into_base(wt, commit_sha, base_branch=base_branch)
        return {"merged": merged, "merged_at": "", "source": self.name}


def _resolve_repo_slug(mapping_or_str: str | Mapping[str, str], service: str) -> str:
    if isinstance(mapping_or_str, Mapping):
        return str(mapping_or_str.get(service) or "").strip()
    return str(mapping_or_str or "").strip()


class GitLabMergeDetector:
    """Checks GitLab REST API v4 for merged merge requests matching `branch -> target_branch`."""

    name = "gitlab_mr"

    def __init__(
        self,
        api_url: str,
        project_path: str | Mapping[str, str],
        *,
        token_env: str = "GITLAB_TOKEN",
        target_branch: str = "main",
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.api_url = str(api_url or "").strip().rstrip("/")
        self.project_path = project_path
        self.token_env = token_env
        self.target_branch = target_branch
        self._opener = opener

    def is_merged(
        self,
        *,
        service: str,
        branch: str,
        commit_sha: str,
        base_branch: str = "main",
        worktree_dir: str = "",
    ) -> dict[str, Any]:
        _ = (commit_sha, worktree_dir)
        proj = _resolve_repo_slug(self.project_path, service)
        if not self.api_url or not proj or not branch:
            return {"merged": False, "merged_at": "", "source": self.name}
        target = self.target_branch or base_branch
        qs = urllib.parse.urlencode(
            {"source_branch": branch, "target_branch": target, "state": "merged", "per_page": 10}
        )
        encoded_proj = urllib.parse.quote(proj, safe="")
        url = f"{self.api_url}/projects/{encoded_proj}/merge_requests?{qs}"
        headers = {"Accept": "application/json"}
        tok = str(os.environ.get(self.token_env) or "").strip() if self.token_env else ""
        if tok:
            headers["PRIVATE-TOKEN"] = tok
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self._opener(req, timeout=5.0) as resp:
                rows = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            return {"merged": False, "merged_at": "", "source": self.name}
        if isinstance(rows, list):
            for mr in rows:
                if isinstance(mr, dict) and str(mr.get("source_branch") or branch) == branch:
                    return {
                        "merged": True,
                        "merged_at": str(mr.get("merged_at") or mr.get("updated_at") or ""),
                        "source": self.name,
                    }
        return {"merged": False, "merged_at": "", "source": self.name}


class GitHubMergeDetector:
    """Checks GitHub REST API v3 for closed & merged pull requests matching `branch -> target_branch`."""

    name = "github_pr"

    def __init__(
        self,
        repo_slug: str | Mapping[str, str],
        *,
        api_url: str = "https://api.github.com",
        token_env: str = "GITHUB_TOKEN",
        target_branch: str = "main",
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.api_url = str(api_url or "https://api.github.com").strip().rstrip("/")
        self.repo_slug = repo_slug
        self.token_env = token_env
        self.target_branch = target_branch
        self._opener = opener

    def is_merged(
        self,
        *,
        service: str,
        branch: str,
        commit_sha: str,
        base_branch: str = "main",
        worktree_dir: str = "",
    ) -> dict[str, Any]:
        _ = (commit_sha, worktree_dir)
        slug = _resolve_repo_slug(self.repo_slug, service)
        if not self.api_url or not slug or not branch or "/" not in slug:
            return {"merged": False, "merged_at": "", "source": self.name}
        target = self.target_branch or base_branch
        qs = urllib.parse.urlencode({"state": "closed", "base": target, "per_page": 30})
        url = f"{self.api_url}/repos/{slug}/pulls?{qs}"
        headers = {"Accept": "application/vnd.github+json"}
        tok = str(os.environ.get(self.token_env) or "").strip() if self.token_env else ""
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self._opener(req, timeout=5.0) as resp:
                rows = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            return {"merged": False, "merged_at": "", "source": self.name}
        if isinstance(rows, list):
            for pr in rows:
                if not isinstance(pr, dict):
                    continue
                head_ref = str((pr.get("head") or {}).get("ref") or "")
                merged_at = str(pr.get("merged_at") or "").strip()
                if head_ref == branch and merged_at:
                    return {"merged": True, "merged_at": merged_at, "source": self.name}
        return {"merged": False, "merged_at": "", "source": self.name}
