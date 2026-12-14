"""VCS merge detection adapters for automated lane reclamation."""

from .merge_detectors import GitHubMergeDetector, GitLabMergeDetector, GitLocalMergeDetector, GitSSHMergeDetector

__all__ = ["GitHubMergeDetector", "GitLabMergeDetector", "GitLocalMergeDetector", "GitSSHMergeDetector"]
