"""Generic shell build runner (`builder: custom_shell`) for Go, Python, Gradle, or custom stacks."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any, Callable


def find_custom_artifact(workspace_dir: Path) -> Path | None:
    """Locate the newest build output artifact across common output directories."""
    candidates: list[Path] = []
    for rel_dir in ("dist", "build/libs", "target", "out", "build"):
        sub = workspace_dir / rel_dir
        if not sub.is_dir():
            continue
        for p in sub.rglob("*"):
            if p.is_file() and not p.name.startswith("original-") and not p.name.endswith((".tmp", ".log")):
                candidates.append(p)
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.stat().st_size), reverse=True)
    return candidates[0]


class CustomShellBuildRunner:
    """Implements `BuildRunner` via a configured build command (`build_args`)."""

    name = "custom_shell"

    def __init__(
        self,
        *,
        command: str,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.command = str(command or "").strip()
        self._runner = runner

    def build(
        self,
        *,
        service: str,
        branch: str,
        workspace_dir: str,
        tag: str = "",
        force_clean: bool = False,
    ) -> dict[str, Any]:
        if not self.command:
            return {
                "ok": False,
                "builder": self.name,
                "service": service,
                "branch": branch,
                "error": "custom_shell requires build_args command",
                "artifact_path": "",
            }
        ws = Path(workspace_dir).resolve()
        env = dict(os.environ)
        env.update(
            {
                "LANEBOX_SERVICE": service,
                "LANEBOX_BRANCH": branch,
                "LANEBOX_TAG": tag,
                "LANEBOX_WORKSPACE": str(ws),
                "LANEBOX_FORCE_CLEAN": "1" if force_clean else "0",
            }
        )
        proc = self._runner(
            ["sh", "-c", self.command],
            cwd=str(ws),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        art = find_custom_artifact(ws) if proc.returncode == 0 else None
        return {
            "ok": proc.returncode == 0,
            "builder": self.name,
            "service": service,
            "branch": branch,
            "command": ["sh", "-c", self.command],
            "returncode": proc.returncode,
            "artifact_path": str(art) if art else "",
            "stdout_tail": (proc.stdout or "")[-2000:],
            "stderr_tail": (proc.stderr or "")[-2000:],
        }
