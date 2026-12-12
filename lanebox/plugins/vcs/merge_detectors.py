"""Local Git and remote GitLab/GitHub MR/PR merge status detectors."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping
import urllib.parse
import urllib.request

from ...core.git_inspector import is_commit_merged_into_base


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
