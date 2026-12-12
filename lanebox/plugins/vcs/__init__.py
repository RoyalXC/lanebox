"""VCS merge detection adapters for automated lane reclamation."""

from .merge_detectors import GitHubMergeDetector, GitLabMergeDetector, GitLocalMergeDetector

__all__ = ["GitHubMergeDetector", "GitLabMergeDetector", "GitLocalMergeDetector"]
